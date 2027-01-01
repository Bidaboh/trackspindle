"""Optional AcoustID recording evidence; credentials never stored in cache or events."""
from concurrent.futures import Future
from threading import Lock
import hashlib
import os
import stat
from . import search_metrics, measurement_cache, provider_slots, space, worker_runtime
import json
import re
import subprocess
import time
import uuid
from urllib.parse import urlencode
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from http.client import HTTPException
from django.utils import timezone
from django.db import connections
from .identification_evidence import digest
from .models import ProviderCache
from django.views.decorators.debug import sensitive_variables
from . import providers

# Environment credentials have no database update marker. A fresh supervisor
# therefore starts a new nonsecret epoch shared by all of its worker threads.
_ENVIRONMENT_EPOCH = uuid.uuid4().hex

# The supervisor's workers share only a completion signal and safe failure
# details per lookup key. Results and expiry always come from PostgreSQL.
_flights = {}
_flight_lock = Lock()


def revision_id(revision):
    from .provider_keys import name
    fallback=not revision.get(name('acoustid')) and bool(os.environ.get('ACOUSTID_CLIENT_KEY'))
    epoch = _ENVIRONMENT_EPOCH if fallback else None
    return digest([revision,epoch])


def current_revision(*,lock=False):
    from .provider_keys import acoustic_revision, lock_acoustic_revision
    if lock:
        lock_acoustic_revision()
    return revision_id(acoustic_revision())


def current_bindings(bindings, *, lock=False):
    """Validate the compact cache proof for an entire bounded album window."""
    current = current_revision(lock=lock)
    wanted = {job:b for job,b in bindings.items() if isinstance(b,dict)
              and b.get('revision')==current and type(b.get('duration_ms')) is int
              and b['duration_ms']>=30000 and isinstance(b.get('expires'),str)
              and all(isinstance(b.get(k),str) and re.fullmatch('[0-9a-f]{64}',b[k])
                      for k in ('source','key','matches_digest'))}
    if not wanted:
        return set()
    # Only project the stamped content digest, expiry and request duration.
    rows=ProviderCache.objects.filter(provider='acoustid',pk__in={b['key'] for b in wanted.values()},
        expires_at__gt=timezone.now(),response__revision=current,response__status='complete').order_by('pk')
    if lock:
        rows=rows.select_for_update(skip_locked=True)
    known={key:(expires.isoformat(),duration,stamp) for key,expires,duration,stamp in
           rows.values_list('pk','expires_at','response__duration_ms','response__matches_digest')}
    return {job for job,b in wanted.items() if known.get(b['key'])==(
            b['expires'],b['duration_ms'],b['matches_digest'])}


def current(data, *, lock=False):
    """Relate the saved request and reply to these source bytes and this attempt."""
    result=data.get('acoustid')
    if not isinstance(result,dict):
        return False
    binding=result.get('binding')
    if (not isinstance(binding,dict) or binding.get('source')!=data.get('sha256')
            or binding.get('duration_ms')!=(data.get('technical') or {}).get('duration_ms')):
        return False
    if result.get('status')!='complete':
        return (result.get('status') in ('not_configured','too_short','cooldown','unavailable')
                and result.get('matches')==[] and binding.get('revision')==current_revision(lock=lock))
    try:
        if not isinstance(result.get('matches'),list) or digest(result['matches'])!=binding.get('matches_digest'):
            return False
    except (TypeError,ValueError):
        return False
    return bool(current_bindings({'focus':binding},lock=lock))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def cached_matches(key, binding):
    """Only reuse the same sanitized recording pairs accepted from a live lookup."""
    row=ProviderCache.objects.filter(pk=key,provider='acoustid',expires_at__gt=timezone.now()).first()
    if not row:return None
    body=row.response
    if (not isinstance(body,dict) or body.get('status')!='complete'
            or body.get('revision')!=binding['revision'] or body.get('duration_ms')!=binding['duration_ms']
            or not isinstance(body.get('matches'),list)):
        return None
    pairs={}
    for item in body['matches']:
        if not isinstance(item,dict):return None
        score=item.get('score')
        if type(score) not in (int,float) or not 0<=score<=1:return None
        try:
            pair=(str(uuid.UUID(item['recording_id'])),str(uuid.UUID(item['acoustid'])))
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            return None
        pairs[pair]=max(score,pairs.get(pair,0))
    result=normalized_matches(pairs)
    stamp=digest(result['matches'])
    if stamp!=body.get('matches_digest'):
        return None
    search_metrics.count('acoustid_cache_hits')
    return {**result,'source':'cache','binding':dict(binding,key=key,expires=row.expires_at.isoformat(),
                                                     matches_digest=stamp)}


def normalized_matches(pairs):
    return {'status':'complete','matches':[
        {'recording_id':rec,'acoustid':aid,'score':score}
        for (rec,aid),score in sorted(pairs.items(),key=lambda item:(-item[1],item[0]))]}


_FPCALC_OPTIONS = ('-json', '-length', '120')


@worker_runtime.decorate('Calculate AcoustID fingerprint')
def _calculate_fingerprint(path):
    raw=subprocess.run(['fpcalc', *_FPCALC_OPTIONS, str(path)],capture_output=True,text=True,timeout=180,check=True)
    fp=json.loads(raw.stdout)['fingerprint']
    if not isinstance(fp,str) or not re.fullmatch(r'[A-Za-z0-9_+/=-]+',fp):
        raise ValueError('Invalid fingerprint')
    return fp


def _fingerprint(path, source, duration_ms, size, family, reuse, check_source):
    """Share only the encoded fpcalc result, never a provider response or credentials."""
    key = (measurement_cache.source_key(path, source, size, family, 'fpcalc')
           if reuse and check_source is not None else None)
    if not key:
        return _calculate_fingerprint(path)
    cache_key = ('fpcalc-default-v1', _FPCALC_OPTIONS, key, duration_ms)
    cached = measurement_cache.read(cache_key)
    # A missing optional fingerprint can leave a track open for comparison.
    # Failure to verify the source must instead stop the whole attempt.
    calculating = False
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            before = os.fstat(stream.fileno())
            check_source(before)
            if not stat.S_ISREG(before.st_mode) or before.st_size != size:
                raise RuntimeError('Source changed before AcoustID fingerprinting')
            calculating = True
            fp = cached if cached is not None else _calculate_fingerprint(path)
            calculating = False
            with worker_runtime.timing('Verify file contents'):
                actual = hashlib.file_digest(stream, 'sha256').hexdigest()
            after = os.fstat(stream.fileno())
            check_source(after)
            if actual != source or before.st_ctime_ns != after.st_ctime_ns:
                raise RuntimeError('Source changed during AcoustID fingerprinting')
    except (OSError, ValueError) as exc:
        if calculating:
            raise
        raise RuntimeError('Could not verify source for AcoustID fingerprinting') from exc
    if key != measurement_cache.source_key(path, source, size, family, 'fpcalc'):
        raise RuntimeError('AcoustID fingerprint tool changed during analysis')
    if cached is None and len(fp) <= 16384:
        measurement_cache.remember(cache_key, fp)
    return fp


@sensitive_variables()
def _joined_lookup(flight, key, binding, timeout):
    connections.close_all()
    with space.activity('Waiting for identical AcoustID lookup'):
        try:
            failure = flight.result(timeout=timeout)
        except TimeoutError:
            # A follower cannot interpret its own deadline as missing evidence.
            # Check for a just-committed reply, otherwise stop this attempt.
            failure = None
    cached = cached_matches(key, binding)
    if cached is not None:
        return cached
    if failure is None:
        # A slow or interrupted leader can still return contradictory evidence.
        # RuntimeError escapes collect's optional-provider failure handling.
        raise RuntimeError('Shared AcoustID result could not be verified')
    if failure['status'] == 'cooldown':
        # Only the leader may have spent a request on this cooldown.
        shared = providers.ProviderWait('acoustid', failure['until'], requested=False)
        return {**{k:v for k,v in failure.items() if k!='until'},'transient':True,
                'matches':[], 'binding':binding, 'provider_wait':shared.details()}
    if failure.get('transient'):
        # The leader spent the request. Preserve ordinary retry backoff without
        # charging followers or creating a new provider-wide cooldown.
        shared = providers.ProviderWait('acoustid', timezone.now(), requested=False)
        failure = dict(failure, provider_wait=shared.details())
    return {**failure, 'matches': [], 'binding': binding}


OUTAGE_CATEGORIES = ('authentication','user_key_required','connectivity','timeout','rate_limit',
                     'server','malformed_response','rejected','http_error')
ERROR_CATEGORIES = (*OUTAGE_CATEGORIES,'fingerprint','invalid_duration','shared_cooldown')


def rejection_category(body):
    """Only fixed labels may leave this boundary, never provider text or key details."""
    error = body.get('error') if isinstance(body,dict) else None
    if isinstance(error,dict):
        if error.get('code') in (21,'21') or error.get('name')=='user_key_required':
            return 'user_key_required'
        if error.get('code') in (14,'14'):
            return 'rate_limit'
        if error.get('code') in (4,'4'):
            return 'authentication'
    return 'rejected'


@sensitive_variables()
def _http_category(exc):
    if exc.code==429:
        return 'rate_limit'
    if exc.code in (408,504):
        return 'timeout'
    if 500<=exc.code<=599:
        return 'server'
    if 400<=exc.code<=499:
        try:
            body=exc.read(65537)
            if len(body)<=65536:
                category=rejection_category(json.loads(body))
                if category!='rejected':
                    return category
        except (OSError,HTTPException,ValueError,RecursionError,TypeError):
            pass
        return 'authentication' if exc.code in (401,403) else 'rejected'
    return 'http_error'


def _request_failure(exc):
    reason=exc.reason if isinstance(exc,URLError) else exc
    if isinstance(reason,TimeoutError):
        return 'timeout'
    if isinstance(exc,(OSError,HTTPException)):
        return 'connectivity'
    return 'malformed_response'


@sensitive_variables()
def collect(config,path,duration_ms,source,*,size=None,family=None,reuse=False,check_source=None):
    from .provider_keys import acoustic_pair, name
    client, user_key, revision = acoustic_pair(with_revision=True)
    connections.close_all()
    binding=dict(source=source,duration_ms=duration_ms,revision=revision_id(revision))
    if not client and not revision.get(name('acoustid')):
        return {'status':'not_configured','matches':[],'binding':binding}
    if type(duration_ms) is not int or duration_ms<=0:
        return {'status':'unavailable','error_category':'invalid_duration','matches':[],'binding':binding}
    if duration_ms<30000:
        return {'status':'too_short','matches':[],'binding':binding}
    if (not client or (not user_key and revision.get(name('acoustid_user')))
            or any(key and not re.fullmatch(r'[A-Za-z0-9._~+/=-]{1,512}',key) for key in (client,user_key))):
        return {'status':'unavailable','error_category':'authentication','matches':[],'binding':binding}
    live=False
    category='fingerprint'
    http_status=None
    leader=False
    failure=None
    try:
        fp=_fingerprint(path,source,duration_ms,size,family,reuse,check_source)
        category=None
        duration=round(duration_ms/1000)
        key=digest(['acoustid/v2/recordings',binding['revision'],duration_ms,duration,fp])
        cached=cached_matches(key,binding)
        providers.cache_probe('acoustid', cached is not None)
        if cached is not None:return cached
        with _flight_lock:
            flight = _flights.get(key)
            if flight is None:
                flight = _flights[key] = Future()
                leader = True
        if not leader:
            return _joined_lookup(flight, key, binding, config['PROVIDER_REQUEST_TIMEOUT_SECONDS'])
        # A previous leader could have finished after our initial cache read.
        cached = cached_matches(key, binding)
        if cached is not None:
            return cached
        lookup = providers.lookup_context('acoustid', config, revision=revision)
        lookup['source']=source
        with provider_slots.turn('acoustid') as waited:
            while True:
                if waited:
                    cached=cached_matches(key,binding)
                    if cached is not None:return cached
                delay = providers.reserve('acoustid',1,lookup=lookup)
                if delay <= 0:
                    break
                connections.close_all()
                with space.activity('Waiting for AcoustID pacing'):
                    with search_metrics.measure('pacing_ms'):
                        time.sleep(min(5,delay))
                waited = True
        connections.close_all()
        req=Request('https://api.acoustid.org/v2/lookup',data=urlencode({'meta':'recordings','format':'json','duration':duration,'fingerprint':fp}).encode(),
            headers={'Acoustid-App-Key':client, **({'Acoustid-User-Key':user_key} if user_key else {}), 'User-Agent':config['MUSICBRAINZ_USER_AGENT'],'Accept':'application/json'})
        live=True
        try:
            with space.activity('Contacting AcoustID'):
                search_metrics.count('acoustid_requests')
                with search_metrics.measure('network_ms'), build_opener(NoRedirect()).open(req,timeout=config['PROVIDER_REQUEST_TIMEOUT_SECONDS']) as response:
                    http_status=int(getattr(response,'status',200))
                    if http_status!=200:
                        category='http_error'
                        raise ValueError('Unexpected lookup status')
                    body=response.read(2*1024*1024+1)
        except HTTPError as exc:
            live=False
            http_status=int(exc.code)
            try:
                category=lookup['error_category']=_http_category(exc)
            finally:
                exc.close()
            providers.http_failure('acoustid',exc,lookup=lookup)
            raise
        if len(body)>2*1024*1024:
            raise ValueError('Response too large')
        result=json.loads(body)
        if not isinstance(result,dict) or result.get('status')!='ok' or result.get('error'):
            if isinstance(result,dict) and (result.get('status')=='error' or result.get('error')):
                category=rejection_category(result)
            raise ValueError('Invalid lookup response')
        matches={}
        if not isinstance(result.get('results'),list):raise ValueError('Missing results')
        for row in result['results']:
            if type(row['score']) not in (float,int):raise ValueError('Invalid score')
            aid=str(uuid.UUID(row['id']))
            score=float(row['score'])
            if not 0<=score<=1:
                raise ValueError('Invalid score')
            if not isinstance(row.get('recordings',[]),list):raise ValueError('Invalid recordings')
            for recording in row.get('recordings',[]):
                pair=(str(uuid.UUID(recording['id'])),aid)
                matches[pair]=max(score,matches.get(pair,0))
        result=normalized_matches(matches)
        live=False
        providers.observe('acoustid','ok',code=http_status,lookup=lookup)
        expires=providers.cache_expiry(config['PROVIDER_CACHE_TTL_SECONDS'])
        cache=dict(result,revision=binding['revision'],duration_ms=duration_ms,
                   matches_digest=digest(result['matches']))
        ProviderCache.objects.update_or_create(pk=key,defaults={'provider':'acoustid','response':cache,'expires_at':expires})
        return {**result,'source':'live','binding':dict(binding,key=key,expires=expires.isoformat(),
                                                        matches_digest=cache['matches_digest'])}
    except providers.ProviderWait as exc:
        failure = dict(status='cooldown', until=exc.until, error_category=category or 'shared_cooldown')
        if http_status is not None:
            failure['http_status']=http_status
        return {'matches':[],'binding':binding,'transient':True,
                'provider_wait':exc.details(), **{k:v for k,v in failure.items() if k!='until'}}
    except (OSError,HTTPException,ValueError,KeyError,TypeError,AttributeError,OverflowError,
            RecursionError,subprocess.SubprocessError) as exc:
        if live:
            category=lookup['error_category']=category or _request_failure(exc)
            providers.observe('acoustid','unavailable',code=http_status,lookup=lookup)
        if not category:
            # Pacing, persistence or another local invariant failed. This is
            # not provider evidence and must not permit fallback acceptance.
            raise
        failure = dict(status='unavailable', error_category=category,
                       transient=category in ('connectivity','timeout','rate_limit','server','malformed_response'))
        if http_status is not None:
            failure['http_status']=http_status
        return {**failure, 'matches': [], 'binding': binding}
    finally:
        if leader:
            flight.set_result(failure)
            with _flight_lock:
                del _flights[key]


def competition(data, policy):
    """Count recording UUIDs, never fingerprint rows. A lead only describes rank."""
    enabled = policy.get('IDENTIFY_ACOUSTID', True)
    minimum = policy.get('IDENTIFY_ACOUSTID_MIN', 80) / 100
    return _competition(evidence(data)['scores'], enabled, minimum)


def _competition(scores, enabled, minimum):
    hits = {mid: score for mid, score in scores.items() if enabled and minimum is not None and score >= minimum}
    best = max(hits.values(), default=0)
    top = [mid for mid, score in hits.items() if score == best]
    kind = 'Unavailable'
    if hits:
        kind = 'Unique'
        if len(hits) > 1:
            kind = 'Dominant' if best >= .95 and best >= list(hits.values())[1] + .10 else 'Shared'
    return dict(enabled=enabled, minimum=minimum, hits=hits, top=top, kind=kind, best=best)


def classification(result, mid):
    if not mid or not result['hits']:
        return 'Unavailable'
    if mid not in result['hits']:
        return 'Conflicting'
    return result['kind'] if mid in result['top'] else 'Shared'


def evidence(data):
    # A recording can have several fingerprints and appear on many editions.
    # Only display validated IDs and scores, never lookup inputs or payloads.
    data=data if isinstance(data,dict) else {}
    status={'not_configured':'Client key not configured','too_short':'Audio shorter than 30 seconds',
            'cooldown':'Provider requested a delay. No recording evidence available.',
            'unavailable':'Lookup unavailable','complete':'Lookup completed'}.get(data.get('status'),'No lookup recorded')
    scores={}
    for item in data.get('matches') or []:
        try:
            mid=str(uuid.UUID(item['recording_id']))
            score=float(item['score'])
            if 0<=score<=1:scores[mid]=max(scores.get(mid,0),score)
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):continue
    return {'status':status,'source':{'cache':'cached response','live':'live response'}.get(data.get('source'),''),
            'scores':dict(sorted(scores.items(),key=lambda item:(-item[1],item[0])))}


def saved_summary(analysis, saved_policy):
    """Show the saved attempt, without substituting current installation settings."""
    from .identification_policy import RANGES
    group = analysis.get('album_context')
    group = group if isinstance(group, dict) else {}
    replay = group.get('replay_policy')
    replay = replay if isinstance(replay, dict) else {}
    saved = saved_policy if isinstance(saved_policy, dict) else {}

    def setting(field, key):
        return group.get(field, replay.get(key, saved.get(key)))

    enabled = setting('acoustic_enabled', 'IDENTIFY_ACOUSTID')
    if type(enabled) is not bool:
        enabled = False if group.get('acoustic_status') == 'disabled' else None
    percent = setting('acoustic_minimum', 'IDENTIFY_ACOUSTID_MIN')
    low, high = RANGES['IDENTIFY_ACOUSTID_MIN']
    minimum = percent / 100 if type(percent) is int and low <= percent <= high else None
    summary = evidence(analysis.get('acoustid'))
    result = _competition(summary['scores'], enabled, minimum)
    known = enabled is not None and minimum is not None
    result.update(policy_known=known, threshold_known=minimum is not None)
    summary.update(enabled=enabled, minimum=minimum, policy_known=known,
                   qualifying=len(result['hits']) if known or enabled is False else None)
    return summary, result
