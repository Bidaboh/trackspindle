"""Shared PostgreSQL cache and request pacing; evidence only."""
from concurrent.futures import Future
from copy import deepcopy
import hashlib
import random
from threading import Lock
import json
import time
from datetime import timedelta, timezone as dt_timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import math
from urllib.parse import urlencode
from urllib.request import Request
from urllib.error import HTTPError
from django.db import transaction,connections
from django.utils import timezone
from .models import MaintenanceEvent, ProviderCache, ProviderLimit, Statistics
from . import release_pages, space, musicbrainz_policy as mb

# All background workers run in the single supervisor. Separate web processes
# still coordinate pacing, cache and cooldowns through PostgreSQL.
_flights = {}
_flight_lock = Lock()

NAMES={'musicbrainz':'MusicBrainz','coverartarchive':'Cover Art Archive','acoustid':'AcoustID','creditsfm':'Credits.fm','discogs':'Discogs'}
TRANSIENT=(500,502,503,504)


def cache_probe(provider, hit):
    """One sample per initial lookup. Never count polling or store request data."""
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


@transaction.atomic
def reserve(provider='musicbrainz',interval=mb.PUBLIC_INTERVAL):
    row,_=ProviderLimit.objects.select_for_update().get_or_create(provider=provider,
        defaults={'next_request':timezone.now()})
    now=timezone.now()
    if row.next_request>now:
        if row.health.get('cooldown_until') or row.health.get('retry_after_seconds'):
            raise ProviderWait(provider,row.next_request)
        return (row.next_request-now).total_seconds()
    if provider == 'musicbrainz':
        # The previous reservation might have used a faster mirror rate.
        last = row.health.get('mb_last_slot')
        if last is not None:
            remaining = interval - (now.timestamp() - last)
            if remaining > 0:
                return remaining
        row.health['mb_last_slot'] = now.timestamp()
    row.next_request=now+timedelta(seconds=interval)
    row.health['requests'] = row.health.get('requests', 0) + 1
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
def observe(provider,status,*,endpoint='',code=None,delay=None,throttled=False):
    row=ProviderLimit.objects.select_for_update().get(pk=provider)
    now=timezone.now()
    stamp=now.isoformat()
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
    if provider in ('musicbrainz','acoustid') and status=='ok' and row.health.get('status') in (
            'unavailable','rate limited','service delay','error'):
        from .identity_progress import signal
        signal(['provider/'+provider],'Provider recovered')
    row.health=health
    row.save(update_fields=['next_request','health'])
    return row.next_request


def http_failure(provider,exc,endpoint=''):
    header=exc.headers.get('Retry-After') if exc.headers else None
    return http_status(provider,exc.code,header,endpoint)


def http_status(provider,code,header,endpoint=''):
    if provider == 'musicbrainz' and code in (429, 503):
        until = observe(provider, 'rate limited' if code == 429 else 'service delay',
                        endpoint=endpoint, code=code, delay=retry_seconds(header, timezone.now()),
                        throttled=True)
        raise ProviderWait(provider, until, requested=True) from None
    if code==429 or (code==503 and header is not None):
        delay=retry_seconds(header,timezone.now())
        until=observe(provider,'rate limited' if code==429 else 'service delay',
                      endpoint=endpoint,code=code,delay=delay)
        raise ProviderWait(provider,until,requested=True) from None
    observe(provider,'no result' if code==404 else 'error',endpoint=endpoint,code=code)


class InvalidResponse(ValueError):
    """MusicBrainz response is not valid evidence for the requested entity."""


def valid_response(body,resource,params):
    if not isinstance(body,dict) or 'error' in body:return False
    kind,_,mid=resource.partition('/')
    if mid:
        if kind=='release' and 'recordings' in params.get('inc','') and 'release-groups' in params.get('inc',''):
            from .identity import validate_release, ReleaseEvidenceError
            try:
                validate_release(body,mid)
            except ReleaseEvidenceError:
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
    return True


def source(sources,resource,via,origin=''):
    if sources is not None:
        sources.append({'entity':resource.partition('/')[0],'via':via,'origin':origin})


def request_key(config,resource,params):
    query=urlencode(sorted({**params,'fmt':'json'}.items()))
    urls=[config['MUSICBRAINZ_SERVER_URL'],config['MUSICBRAINZ_SERVER_BACKUP_URL']]
    key=hashlib.sha256(('musicbrainz:'+urls[0]+':'+urls[1]+':'+resource+'?'+query).encode()).hexdigest()
    return query,urls,key


def cached_response(key,resource,params,sources):
    cached=ProviderCache.objects.filter(pk=key,provider='musicbrainz',expires_at__gt=timezone.now()).first()
    if not cached:return None
    body=cached.response
    origin=''
    if isinstance(body,dict) and body.get('music_manager_cache')==1:
        origin=body.get('origin')
        body=body.get('body')
    if not valid_response(body,resource,params):return None
    source(sources,resource,'cache',origin if origin in ('primary','backup') else 'unknown')
    return body


from . import worker_runtime


@worker_runtime.decorate('MusicBrainz request or cache lookup', lambda v: 'Response ready' if v is not None else 'No response')
def get(config,resource,params,*,sources=None):
    query,urls,key=request_key(config,resource,params)
    cached=cached_response(key,resource,params,sources)
    cache_probe('musicbrainz', cached is not None)
    if cached is not None:
        mb.count('hits')
        return cached

    with _flight_lock:
        flight = _flights.get(key)
        leader = flight is None
        if leader:
            flight = _flights[key] = Future()
    if not leader:
        connections.close_all()
        started = time.monotonic()
        try:
            with space.activity('Waiting for identical MusicBrainz lookup'):
                body, trace = flight.result()
        except ProviderWait as exc:
            raise ProviderWait('musicbrainz', exc.until) from None
        finally:
            mb.count('join_seconds', time.monotonic() - started)
        mb.count('joined')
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


def _fetch(config, resource, params, sources, query, urls, key):
    backup=bool(urls[1] and urls[1].rstrip('/')!=urls[0].rstrip('/'))
    for index,base in enumerate(urls):
        if index and not backup:break
        endpoint='backup' if index else 'primary'
        with space.activity('Waiting for MusicBrainz pacing'):
            interval = mb.interval(config, base)
            while (delay := reserve(interval=interval)) > 0:
                connections.close_all()
                started = time.monotonic()
                time.sleep(min(delay,5))
                mb.count('pace_seconds', time.monotonic() - started)
                cached=cached_response(key,resource,params,sources)
                if cached is not None:
                    mb.count('hits')
                    return cached
        connections.close_all()
        try:
            request=Request(base.rstrip('/')+'/ws/2/'+resource+'?'+query,
                headers={'User-Agent':config['MUSICBRAINZ_USER_AGENT'],'Accept':'application/json'})
            with space.activity('Contacting MusicBrainz '+endpoint):
                mb.count('requests')
                mb.count('slot_seconds', interval)
                with mb.open_request(request,timeout=config['PROVIDER_REQUEST_TIMEOUT_SECONDS']) as response:
                    body=json.load(response)
                if not valid_response(body,resource,params):raise ValueError()
        except HTTPError as exc:
            exc.close()
            http_failure('musicbrainz',exc,endpoint)
            if not index and backup and exc.code in (500,502,504):continue
            # Callers use 400 for reduced includes and 404 for missing entities.
            raise HTTPError('',exc.code,'MusicBrainz request failed',{},None) from None
        except (ValueError,RecursionError):
            observe('musicbrainz','invalid response',endpoint=endpoint)
            raise InvalidResponse('MusicBrainz returned invalid or mismatched evidence.') from None
        except (OSError,HTTPException):
            observe('musicbrainz','unavailable',endpoint=endpoint)
            if not index and backup:continue
            raise OSError('MusicBrainz '+endpoint+' unavailable.') from None
        observe('musicbrainz','ok',endpoint=endpoint)
        source(sources,resource,endpoint)
        envelope={'music_manager_cache':1,'origin':endpoint,'body':body}
        if resource.startswith(('release/','recording/')) or resource=='recording' and 'release' in params or resource=='release' and 'recording' in params:
            from .identity import manifest_key
            envelope['manifest_digest']=manifest_key(body)
        ProviderCache.objects.update_or_create(pk=key,defaults={'provider':'musicbrainz',
            'response':envelope,
            'expires_at':timezone.now()+timedelta(seconds=config['PROVIDER_CACHE_TTL_SECONDS'])})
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
