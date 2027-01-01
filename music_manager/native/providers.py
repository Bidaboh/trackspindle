"""Shared PostgreSQL cache and request pacing; evidence only."""
from concurrent.futures import Future
from copy import deepcopy
import hashlib
import random
import re
from threading import Lock
import json
import time
from datetime import timedelta, timezone as dt_timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import math
from urllib.parse import urlencode
from urllib.request import Request
from . import search_metrics, provider_outage
from urllib.error import HTTPError
from django.db import transaction,connections
from django.utils import timezone
from .models import MaintenanceEvent, ProviderCache, ProviderLimit, Statistics
from . import release_pages, space, provider_slots, musicbrainz_policy as mb

# All background workers run in the single supervisor. Separate web processes
# still coordinate pacing, cache and cooldowns through PostgreSQL.
_flights = {}
_flight_lock = Lock()

NAMES={'musicbrainz':'MusicBrainz','coverartarchive':'Cover Art Archive','acoustid':'AcoustID','creditsfm':'Credits.fm','discogs':'Discogs'}
TRANSIENT=(500,502,503,504)
RECOVERY_PROVIDERS = ('musicbrainz', 'acoustid')
MB_SCOPE = ('MUSICBRAINZ_SERVER_URL', 'MUSICBRAINZ_SERVER_BACKUP_URL', 'MUSICBRAINZ_USER_AGENT')
OUTAGES = ('unavailable', 'rate limited', 'service delay', 'error')


def lookup_context(provider, config, *, revision=None):
    """Only ordinary network lookups receive a recovery-eligible reservation."""
    scope = tuple(config[key] for key in MB_SCOPE) if provider == 'musicbrainz' else revision
    return {'provider': provider, 'scope': scope, 'timeout':config.get('PROVIDER_REQUEST_TIMEOUT_SECONDS',30)}


def _current_lookup(provider, lookup):
    if not lookup or lookup['provider'] != provider:
        return False
    if provider == 'acoustid':
        from .provider_keys import acoustic_revision
        return lookup['scope'] == acoustic_revision()
    from .configuration import effective
    return lookup['scope'] == lookup_context(provider, effective())['scope']


def _pending(health):
    if 'outage_after' in health:
        return health['outage_after']
    # Preserve an unresolved outage across the upgrade, before the first
    # new reservation increments the serial.
    if health.get('status') in OUTAGES or health.get('cooldown_until'):
        return health.get('requests', 0)
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def cache_expiry(seconds):
    # A long request can outlive the calendar date when settings were read.
    from .configuration import provider_lifetime
    now = timezone.now()
    return now + timedelta(seconds=min(seconds, provider_lifetime(now.date())))


def cache_probe(provider, hit):
    """One sample per initial lookup. Never count polling or store request data."""
    if mb.batch_cache_probe(provider, hit):
        return

    @transaction.atomic
    def record():
        if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
            return
        row, _ = Statistics.objects.select_for_update().get_or_create(key='cache_lookup_' + provider)
        row.data.setdefault('since', timezone.now().isoformat())
        key = 'hits' if hit else 'misses'
        row.data[key] = row.data.get(key, 0) + 1
        row.save(update_fields=['data', 'refreshed_at'])

    transaction.on_commit(record, robust=True)


class ProviderWait(OSError):
    """A response requested a pause, or another worker already recorded one."""
    def __init__(self,provider,until,requested=False):
        super().__init__(NAMES[provider]+' requested a delay. See provider status on System.')
        self.until=until
        self.requested=requested
        self.provider=provider

    def details(self):
        return dict(provider=self.provider, until=self.until.isoformat(), requested=self.requested)


def retry_seconds(header,now):
    # Accept both delay-seconds and HTTP dates. Avoid timedelta overflow
    # and pathological scheduling dates from malformed responses.
    value=(header or '').strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds=int(value)
        else:
            deadline=parsedate_to_datetime(value)
            if deadline.tzinfo is None:deadline=deadline.replace(tzinfo=dt_timezone.utc)
            seconds=math.ceil((deadline-now).total_seconds())
        return max(1,min(seconds,86400*365))
    except (TypeError,ValueError,OverflowError,IndexError):
        return 60


def reserve(provider='musicbrainz',interval=mb.PUBLIC_INTERVAL,*,lookup=None):
    delay = _reserve(provider, interval, lookup)
    if isinstance(delay, ProviderWait):
        raise delay
    return delay


@transaction.atomic
def _reserve(provider, interval, lookup):
    row,_=ProviderLimit.objects.select_for_update().get_or_create(provider=provider,
        defaults={'next_request':timezone.now()})
    now=timezone.now()
    if row.next_request>now:
        if row.health.get('cooldown_until') or row.health.get('retry_after_seconds'):
            if lookup and provider in RECOVERY_PROVIDERS:
                search_metrics.count(provider+'_suppressed')
            raise ProviderWait(provider,row.next_request)
        return (row.next_request-now).total_seconds()
    if provider == 'musicbrainz':
        # The previous reservation might have used a faster mirror rate.
        last = row.health.get('mb_last_slot')
        if last is not None:
            remaining = interval - (now.timestamp() - last)
            if remaining > 0:
                return remaining
    if provider in RECOVERY_PROVIDERS and lookup:
        deadline = provider_outage.admit(row,lookup,now)
        if deadline:
            return ProviderWait(provider,deadline)
    if provider == 'musicbrainz':
        row.health['mb_last_slot'] = now.timestamp()
    row.next_request=now+timedelta(seconds=interval)
    if provider in RECOVERY_PROVIDERS:
        row.health['outage_after'] = _pending(row.health)
    row.health['requests'] = row.health.get('requests', 0) + 1
    if lookup is not None:
        lookup['reservation'] = row.health['requests']
    fields=['next_request','health']
    if 'cooldown_until' in row.health or 'retry_after_seconds' in row.health:
        row.health={k:v for k,v in row.health.items() if k not in ('cooldown_until','retry_after_seconds')}
    row.save(update_fields=fields)
    return 0


def outcome(previous,status,endpoint,code,stamp):
    data={k:previous[k] for k in ('last_success','last_error_at','last_error','last_error_code')
          if k in previous}
    if status=='ok':data['last_success']=stamp
    elif status!='no result':data.update(last_error_at=stamp,last_error=status,last_error_code=code)
    return {**data,'status':status,'endpoint':endpoint,'http_status':code,'checked_at':stamp}


@transaction.atomic
def observe(provider,status,*,endpoint='',code=None,delay=None,throttled=False,lookup=None):
    row=ProviderLimit.objects.select_for_update().get(pk=provider)
    now=timezone.now()
    stamp=now.isoformat()
    search_metrics.provider_result(provider,status,code,lookup)
    health=outcome(row.health,status,endpoint,code,stamp)
    health['requests'] = row.health.get('requests', 0)
    if provider == 'musicbrainz':
        if 'mb_last_slot' in row.health:
            health['mb_last_slot'] = row.health['mb_last_slot']
        streak = row.health.get('mb_streak', 0)
        if throttled:
            # Serialize streak changes and extend, never shorten, a concurrent pause.
            streak = min(streak + 1, 7)
            backoff = min(3600, 60 * 2 ** (streak - 1))
            delay = max(delay or 0, backoff) + random.randint(1, 15)
        elif status in ('ok', 'no result') and not (
                row.health.get('cooldown_until') and row.next_request > now):
            streak = 0
        health['mb_streak'] = streak
        if 'mb_cooldown_seconds' in row.health or throttled:
            total = row.health.get('mb_cooldown_seconds', 0)
            if throttled:
                overlap = max(0, (row.next_request - now).total_seconds()) if row.health.get('cooldown_until') else 0
                total += max(0, delay - overlap)
            health['mb_cooldown_seconds'] = total
    counters = dict(row.health.get('analytics') or {})
    counters.setdefault('since', stamp)
    category = {'ok': 'ok', 'no result': 'empty', 'rate limited': 'limited',
                'service delay': 'delayed'}.get(status, 'failed')
    counters[category] = counters.get(category, 0) + 1
    if delay is not None:
        counters['cooldowns'] = counters.get('cooldowns', 0) + 1
    health['analytics'] = counters
    endpoints=row.health.get('endpoints',{})
    if endpoint:
        endpoints[endpoint]=outcome(endpoints.get(endpoint,{}),status,endpoint,code,stamp)
        if endpoint=='backup' and status=='ok':health['last_failover']=stamp
    health['endpoints']=endpoints
    if 'last_failover' not in health and row.health.get('last_failover'):
        health['last_failover']=row.health['last_failover']
    if delay is not None:
        row.next_request=max(row.next_request,now+timedelta(seconds=delay))
        health['cooldown_until']=row.next_request.isoformat()
    elif row.next_request>now and row.health.get('cooldown_until'):
        # A response already in flight must not cancel another worker's pause.
        health['cooldown_until']=row.health['cooldown_until']
    if provider in RECOVERY_PROVIDERS:
        current = _current_lookup(provider, lookup)
        provider_outage.record(row,health,lookup,status,code,now,current)
        pending = _pending(row.health)
        recovery=row.health.get('recovery_revision')
        # Freeze out *all* in-flight reservations on failure. A later slot
        # can only be issued once any shared provider pause has elapsed.
        # Credential checks participate in pacing but never prove recovery.
        if delay is not None or (status in OUTAGES and current):
            pending = health['requests']
            recovery=None
        elif (pending is not None and status == 'ok' and not health.get('cooldown_until')
                and lookup and lookup.get('reservation', 0) > pending and current and not health.get('circuit',{}).get('open_until')):
            from .identity_progress import signal, fingerprint
            key='provider/'+provider
            recovery=lookup['reservation']
            if provider=='acoustid':
                from .acoustid import revision_id
                scope=revision_id(lookup['scope'])
            else:
                scope=fingerprint(lookup['scope'])
            signal([key],'Provider recovered',scoped=[key],
                   fact=dict(provider=provider,revision=recovery,scope=scope))
            pending = None
        health['outage_after'] = pending
        if recovery is not None:
            health['recovery_revision']=recovery
    row.health=health
    row.save(update_fields=['next_request','health'])
    return row.next_request


def http_failure(provider,exc,endpoint='',*,lookup=None):
    header=exc.headers.get('Retry-After') if exc.headers else None
    return http_status(provider,exc.code,header,endpoint,lookup=lookup)


def http_status(provider,code,header,endpoint='',*,lookup=None):
    if provider == 'musicbrainz' and code in (429, 503):
        until = observe(provider, 'rate limited' if code == 429 else 'service delay',
                        endpoint=endpoint, code=code, delay=retry_seconds(header, timezone.now()),
                        throttled=True,lookup=lookup)
        raise ProviderWait(provider, until, requested=True) from None
    if code==429 or (code==503 and header is not None):
        delay=retry_seconds(header,timezone.now())
        until=observe(provider,'rate limited' if code==429 else 'service delay',
                      endpoint=endpoint,code=code,delay=delay,lookup=lookup)
        raise ProviderWait(provider,until,requested=True) from None
    observe(provider,'no result' if code==404 else 'error',endpoint=endpoint,code=code,lookup=lookup)


class InvalidResponse(ValueError):
    """MusicBrainz response is not valid evidence for the requested entity."""


class InvalidRecordingRows(InvalidResponse):
    """A structurally valid search page containing unusable recording summaries."""
    def __init__(self, leads, rejected):
        super().__init__('MusicBrainz recording search returned incomplete titles or artist credits.')
        self.leads = leads
        self.rejected = rejected


def recording_summary(row):
    """Check every field consumed by the recording-search filters before formatting."""
    title = row.get('title')
    credit = row.get('artist-credit')
    if not isinstance(title,str) or not title.strip() or not isinstance(credit,list) or not credit:
        return False
    named = False
    for member in credit:
        if isinstance(member,str):
            # Older search responses can contain literal join phrases.
            continue
        if not isinstance(member,dict) or not isinstance(member.get('joinphrase',''),str):
            return False
        artist = member.get('artist',{})
        if not isinstance(artist,dict):
            return False
        if any(k in entry and not isinstance(entry[k],str) for entry,k in (
                (member,'name'),(artist,'name'),(artist,'id'))):
            return False
        if not (member.get('name') or artist.get('name','')).strip():
            return False
        named = True
    return named


def recording_detail(body,includes):
    """Only requested channels can establish usable detail or provider recovery."""
    from .identity import valid_external_id
    title=body.get('title')
    length=body.get('length')
    if (not isinstance(title,str) or not title.strip()
            or length is not None and (type(length) is not int or not 0<=length<2**31)):
        return False
    if 'artist-credits' in includes:
        if not recording_summary(body):
            return False
        for member in body['artist-credit']:
            if (not isinstance(member,dict) or not isinstance(member.get('name'),str)
                    or not member['name'].strip() or not isinstance(member.get('artist'),dict)
                    or not valid_external_id(member['artist'].get('id'))):
                return False
    if 'isrcs' in includes:
        codes=body.get('isrcs')
        if not isinstance(codes,list) or any(not isinstance(code,str) or not code.strip() for code in codes):
            return False
    for channel,field in (('releases','releases'),('artist-rels','relations'),('recording-rels','relations')):
        if channel in includes:
            values=body.get(field)
            if not isinstance(values,list) or any(not isinstance(item,dict) for item in values):
                return False
            if field=='releases' and any(not valid_external_id(item.get('id')) for item in values):
                return False
            if field=='relations' and any(not isinstance(item.get('target-type'),str)
                    or not isinstance(item.get('type'),str) for item in values):
                return False
    return True


def valid_response(body,resource,params,*,explain=False):
    if not isinstance(body,dict) or 'error' in body:return False
    kind,_,mid=resource.partition('/')
    if mid:
        if body.get('id')!=mid:
            return False
        if kind=='recording':
            return recording_detail(body,params.get('inc','').replace('+',' ').split())
        if kind=='release' and 'recordings' in params.get('inc','') and 'release-groups' in params.get('inc',''):
            from .identity import validate_release, ReleaseEvidenceError
            try:
                validate_release(body,mid)
            except ReleaseEvidenceError:
                if explain:
                    raise
                return False
        return body.get('id')==mid and (kind!='release' or
            (isinstance(body.get('media'),list) and bool(body['media'])))
    if kind in ('recording','release','artist'):
        search='query' in params
        count='count' if search else kind+'-count'
        if type(body.get(count)) is not int:return False
        try:
            # Validate this page before caching. The caller still enforces
            # its overall discovery budget and cross-page consistency.
            release_pages.validate_page(body,item_key=kind+'s',count_key=count,
                offset_key='offset' if search else kind+'-offset',offset=params.get('offset',0),
                page_size=params.get('limit',25),max_results=body[count],allow_missing_offset=search)
        except release_pages.DiscoveryError:return False
        if search and kind=='recording':
            rows=body['recordings']
            leads=[row for row in rows if recording_summary(row)]
            if len(leads)!=len(rows):
                if explain:
                    raise InvalidRecordingRows(leads,len(rows)-len(leads))
                return False
    return True


def source(sources,resource,via,origin='',*,expires_at=None):
    entry={'entity':resource.partition('/')[0],'via':via,'origin':origin}
    if expires_at is not None:
        entry['expires_at']=expires_at.isoformat()
    release_pages.observe_source(entry)
    if sources is not None:
        sources.append(entry)


def canonical_params(resource,params):
    # Normalize equivalent include sets. Preserve literal searches, pagination,
    # provider scopes and the historical full-manifest key used by certificates.
    inc = params.get('inc')
    if isinstance(inc,str) and inc and '/' in resource:
        items = set(inc.replace('+',' ').split())
        if items and all(token.replace('-','').isalnum() for token in items):
            full = 'artist-credits+recordings+release-groups+media+labels+isrcs+discids'
            canonical = full if items==set(full.split('+')) else '+'.join(sorted(items))
            params = dict(params,inc=canonical)
    # Reordered AND clauses generated by discovery may safely share one flight.
    # Keep complex expressions and quoted values (including embedded AND) intact.
    expression = params.get('query')
    if isinstance(expression,str) and resource in ('release','recording') and ' AND ' in expression:
        parts = expression.split(' AND ')
        if len(parts)<=5 and all(re.fullmatch(r'(?:release|recording|artist|date|label|barcode):"[^"\\]*"',v)
                                 for v in parts):
            order = ('recording','release','artist','date','label','barcode')
            params = dict(params,query=' AND '.join(sorted(parts,key=lambda v:order.index(v.partition(':')[0]))))
    return params


def request_key(config,resource,params):
    params=canonical_params(resource,params)
    query=urlencode(sorted({**params,'fmt':'json'}.items()))
    urls=[config['MUSICBRAINZ_SERVER_URL'],config['MUSICBRAINZ_SERVER_BACKUP_URL']]
    key=hashlib.sha256(('musicbrainz:'+urls[0]+':'+urls[1]+':'+resource+'?'+query).encode()).hexdigest()
    return query,urls,key


def cached_response(key,resource,params,sources):
    cached=ProviderCache.objects.only('response','expires_at').filter(pk=key,provider='musicbrainz',expires_at__gt=timezone.now()).first()
    if not cached:return None
    body=cached.response
    origin=''
    if isinstance(body,dict) and body.get('music_manager_cache')==1:
        origin=body.get('origin')
        body=body.get('body')
    if resource in ('recording','release','artist') and origin not in ('primary','backup'):
        return None
    try:
        valid=valid_response(body,resource,params,explain=True)
    except InvalidResponse:
        ProviderCache.objects.filter(pk=key,provider='musicbrainz',expires_at=cached.expires_at,
                                     response=cached.response).delete()
        raise
    if not valid:
        ProviderCache.objects.filter(pk=key,provider='musicbrainz',expires_at=cached.expires_at,
                                     response=cached.response).delete()
        return None
    search_metrics.count('musicbrainz_cache_hits')
    search_metrics.count(search_metrics.strategy(resource,params)+'_cached')
    source(sources,resource,'cache',origin if origin in ('primary','backup') else 'unknown',
           expires_at=cached.expires_at)
    return body


from . import worker_runtime


@worker_runtime.decorate('MusicBrainz request or cache lookup', lambda v: 'Response ready' if v is not None else 'No response')
def get(config,resource,params,*,sources=None):
    if not config['MUSICBRAINZ_SERVER_URL']:
        raise ValueError('Correct the primary MusicBrainz URL in Settings before requesting evidence.')
    first = provider_slots.take_first()
    query,urls,key=request_key(config,resource,params)
    # Join a known leader directly. Keep its future even if it finishes
    # before the second lock. A join still receives its own evidence copy.
    with _flight_lock:
        pending=_flights.get(key)
    cached=None if pending is not None else cached_response(key,resource,params,sources)
    cache_probe('musicbrainz', cached is not None)
    if cached is not None:
        mb.count('hits')
        return cached

    if pending is None and first and provider_slots.congested(config):
        with _flight_lock:
            shared = key in _flights
        if not shared and provider_slots.capacity_available(config):
            # A leader may have appeared while probing the queue.
            with _flight_lock:
                if key not in _flights:
                    raise provider_slots.YieldSlot()

    with _flight_lock:
        flight = pending or _flights.get(key)
        leader = flight is None
        if leader:
            flight = _flights[key] = Future()
    if not leader:
        connections.close_all()
        started = time.monotonic()
        try:
            with space.activity('Waiting for identical MusicBrainz lookup'), search_metrics.measure('joined_ms'):
                limit = config['PROVIDER_REQUEST_TIMEOUT_SECONDS']
                if first and limit > 2:
                    from concurrent.futures import wait
                    if (wait([flight], timeout=2).not_done
                            and provider_slots.capacity_available(config) and not flight.done()):
                        raise provider_slots.YieldSlot()
                body, trace = flight.result(timeout=max(0, limit - (time.monotonic() - started)))
        except ProviderWait as exc:
            raise ProviderWait('musicbrainz', exc.until) from None
        except TimeoutError:
            # A joiner's deadline must not cancel the shared request or start a duplicate.
            raise TimeoutError('Timed out waiting for the shared MusicBrainz lookup.') from None
        finally:
            mb.count('join_seconds', time.monotonic() - started)
        search_metrics.count('musicbrainz_joined')
        search_metrics.count(search_metrics.strategy(resource,params)+'_joined')
        mb.count('joined')
        for entry in trace:
            release_pages.observe_source(entry)
        if sources is not None:
            sources.extend(deepcopy(trace))
        return deepcopy(body)

    trace = []
    try:
        # A prior leader may have finished between our cache read and registration.
        body = cached_response(key, resource, params, trace)
        if body is None:
            body = _fetch(config, resource, params, trace, query, urls, key)
        else:
            mb.count('hits')
    except BaseException as exc:
        flight.set_exception(exc)
        raise
    else:
        flight.set_result((body, trace))
        if sources is not None:
            sources.extend(trace)
        return body
    finally:
        with _flight_lock:
            del _flights[key]


def read_json(response, deadline):
    """Limit bytes before decoding and bound a slow stream across successive reads."""
    if getattr(response,'status',200)!=200 or response.headers.get('Content-Range') is not None:
        raise InvalidResponse('MusicBrainz returned a partial or unexpected response.')
    length = response.headers.get('Content-Length')
    if length is not None:
        if not length.isascii() or not length.isdecimal() or int(length)>MAX_RESPONSE_BYTES:
            raise InvalidResponse('MusicBrainz response has an invalid or excessive size.')
        length = int(length)
    data = bytearray()
    # urllib exposes HTTPResponse.read1 for one buffered read at a time.
    # Shrink the socket timeout too when the stream is approaching the deadline.
    sock = getattr(getattr(getattr(response,'fp',None),'raw',None),'_sock',None)
    while True:
        remaining = deadline-time.monotonic()
        if remaining<=0:
            raise TimeoutError('MusicBrainz response timed out.')
        if sock is not None and sock.fileno()>=0:
            sock.settimeout(remaining)
        block = response.read1(min(65536,MAX_RESPONSE_BYTES+1-len(data)))
        if time.monotonic()>=deadline:
            raise TimeoutError('MusicBrainz response timed out.')
        if not block:
            break
        data.extend(block)
        if len(data)>MAX_RESPONSE_BYTES:
            raise InvalidResponse('MusicBrainz response exceeded the size limit.')
    if length is not None and len(data)!=length:
        raise InvalidResponse('MusicBrainz returned an incomplete response.')
    def finite_number(source):
        number = float(source)
        if not math.isfinite(number):
            raise InvalidResponse('MusicBrainz response contains a non-finite number.')
        return number
    value = json.loads(data,parse_constant=finite_number,parse_float=finite_number)
    if time.monotonic()>=deadline:
        raise TimeoutError('MusicBrainz response timed out.')
    return value


def _fetch(config, resource, params, sources, query, urls, key):
    backup=bool(urls[1] and urls[1].rstrip('/')!=urls[0].rstrip('/'))
    for index,base in enumerate(urls):
        if index and not backup:break
        endpoint='backup' if index else 'primary'
        interval = mb.interval(config, base)
        lookup = lookup_context('musicbrainz', config)
        lookup.update(source=key,fallback=not index and backup)
        strategy=search_metrics.strategy(resource,params)
        with provider_slots.turn('musicbrainz',broad=strategy in ('membership','artist_browse','release_group')) as waited:
            while True:
                if waited:
                    cached=cached_response(key,resource,params,sources)
                    if cached is not None:
                        search_metrics.count('slot_cache_recovery')
                        mb.count('hits')
                        return cached
                delay = reserve(interval=interval, lookup=lookup)
                if delay <= 0:
                    break
                connections.close_all()
                with space.activity('Waiting for MusicBrainz pacing'):
                    started = time.monotonic()
                    with search_metrics.measure('pacing_ms'), search_metrics.measure('slot_sleep_ms'):
                        time.sleep(min(delay,5))
                    mb.count('pace_seconds', time.monotonic() - started)
                waited = True
        connections.close_all()
        try:
            request=Request(base.rstrip('/')+'/ws/2/'+resource+'?'+query,
                headers={'User-Agent':config['MUSICBRAINZ_USER_AGENT'],'Accept':'application/json'})
            with space.activity('Contacting MusicBrainz '+endpoint):
                search_metrics.count('musicbrainz_requests')
                search_metrics.count(search_metrics.strategy(resource,params)+'_requests')
                mb.count('requests')
                mb.count('slot_seconds', interval)
                timeout = config['PROVIDER_REQUEST_TIMEOUT_SECONDS']
                deadline = time.monotonic()+timeout
                with search_metrics.measure('network_ms'), mb.open_request(request,timeout=timeout) as response:
                    body=read_json(response,deadline)
                if not valid_response(body,resource,params,explain=True):raise ValueError()
        except HTTPError as exc:
            exc.close()
            http_failure('musicbrainz',exc,endpoint,lookup=lookup)
            if not index and backup and exc.code in (500,502,504):continue
            # Callers use 400 for reduced includes and 404 for missing entities.
            raise HTTPError('',exc.code,'MusicBrainz request failed',{},None) from None
        except InvalidResponse as exc:
            from .identity import ReleaseEvidenceError
            if isinstance(exc,ReleaseEvidenceError) and resource.startswith('release/') and lookup.get('fallback'):
                lookup['error_category']='malformed_response'
                lookup['manifest_backup']=True
            observe('musicbrainz','invalid response',endpoint=endpoint,lookup=lookup)
            # An invalid full manifest is a provider failure. Obtain a whole
            # alternative under normal admission, never combine two responses.
            if not index and backup and isinstance(exc,ReleaseEvidenceError) and resource.startswith('release/'):
                search_metrics.count('manifest_failovers')
                continue
            if index and isinstance(exc,ReleaseEvidenceError):
                exc.backup_attempted = True
            raise
        except (ValueError,RecursionError):
            observe('musicbrainz','invalid response',endpoint=endpoint,lookup=lookup)
            raise InvalidResponse('MusicBrainz returned invalid or mismatched evidence.') from None
        except (OSError,HTTPException) as exc:
            if isinstance(getattr(exc,'reason',exc),TimeoutError):
                lookup['error_category']='timeout'
            observe('musicbrainz','unavailable',endpoint=endpoint,lookup=lookup)
            if not index and backup:continue
            raise OSError('MusicBrainz '+endpoint+' unavailable.') from None
        search_metrics.response(resource,body,params)
        observe('musicbrainz','ok',code=200,endpoint=endpoint,lookup=lookup)
        expires=cache_expiry(config['PROVIDER_CACHE_TTL_SECONDS'])
        from .identity import manifest_key
        envelope={'music_manager_cache':1,'origin':endpoint,'body':body,'manifest_digest':manifest_key(body)}
        ProviderCache.objects.update_or_create(pk=key,defaults={'provider':'musicbrainz',
            'response':envelope,
            'expires_at':expires})
        source(sources,resource,endpoint,expires_at=expires)
        return body
    raise RuntimeError('MusicBrainz unavailable')


def recording_candidates(config, tags):
    title = (tags.get('title') or [''])[0]
    artist = (tags.get('artist') or [''])[0]
    if not title or not artist:
        return {}
    def quoted(value):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return get(config, 'recording', {'query': 'recording:' + quoted(title) + ' AND artist:' + quoted(artist), 'limit': 25})
