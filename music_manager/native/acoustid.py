"""Optional AcoustID recording evidence; credentials never stored in cache or events."""
from concurrent.futures import Future
from threading import Lock
import hashlib
import os
import stat
from . import measurement_cache, provider_slots, space, worker_runtime
import json
import re
import subprocess
import time
import uuid
from urllib.parse import urlencode
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError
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
        raise providers.ProviderWait('acoustid', failure['until'], requested=False)
    if failure.get('transient'):
        # The leader spent the request. Preserve ordinary retry backoff without
        # charging followers or creating a new provider-wide cooldown.
        shared = providers.ProviderWait('acoustid', timezone.now(), requested=False)
        failure = dict(failure, provider_wait=shared.details())
    return {**failure, 'matches': [], 'binding': binding}


@sensitive_variables()
def collect(config,path,duration_ms,source,*,size=None,family=None,reuse=False,check_source=None):
    from .provider_keys import acoustic_pair
    client, user_key, revision = acoustic_pair(with_revision=True)
    connections.close_all()
    binding=dict(source=source,duration_ms=duration_ms,revision=revision_id(revision))
    if not client:
        return {'status':'not_configured','matches':[],'binding':binding}
    if type(duration_ms) is not int or duration_ms<=0:
        return {'status':'unavailable','matches':[],'binding':binding}
    if duration_ms<30000:
        return {'status':'too_short','matches':[],'binding':binding}
    live=False
    leader=False
    failure=None
    try:
        fp=_fingerprint(path,source,duration_ms,size,family,reuse,check_source)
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
                    time.sleep(min(5,delay))
                waited = True
        connections.close_all()
        req=Request('https://api.acoustid.org/v2/lookup',data=urlencode({'meta':'recordings','format':'json','duration':duration,'fingerprint':fp}).encode(),
            headers={'Acoustid-App-Key':client, **({'Acoustid-User-Key':user_key} if user_key else {}), 'User-Agent':config['MUSICBRAINZ_USER_AGENT'],'Accept':'application/json'})
        live=True
        try:
            with space.activity('Contacting AcoustID'):
                with build_opener(NoRedirect()).open(req,timeout=config['PROVIDER_REQUEST_TIMEOUT_SECONDS']) as response:
                    body=response.read(2*1024*1024+1)
        except HTTPError as exc:
            live=False
            exc.close()
            providers.http_failure('acoustid',exc,lookup=lookup)
            raise
        if len(body)>2*1024*1024:
            raise ValueError('Response too large')
        result=json.loads(body)
        if not isinstance(result,dict) or result.get('status')!='ok':
            raise ValueError('Provider refused lookup')
        matches={}
        if not isinstance(result.get('results'),list):raise ValueError('Missing results')
        for row in result['results']:
            if type(row['score']) not in (float,int):raise ValueError('Invalid score')
            score=float(row['score'])
            if not 0<=score<=1:
                raise ValueError('Invalid score')
            if not isinstance(row.get('recordings',[]),list):raise ValueError('Invalid recordings')
            for recording in row.get('recordings',[]):
                pair=(str(uuid.UUID(recording['id'])),str(uuid.UUID(row['id'])))
                matches[pair]=max(score,matches.get(pair,0))
        result=normalized_matches(matches)
        providers.observe('acoustid','ok',lookup=lookup)
        expires=providers.cache_expiry(config['PROVIDER_CACHE_TTL_SECONDS'])
        cache=dict(result,revision=binding['revision'],duration_ms=duration_ms,
                   matches_digest=digest(result['matches']))
        ProviderCache.objects.update_or_create(pk=key,defaults={'provider':'acoustid','response':cache,'expires_at':expires})
        return {**result,'source':'live','binding':dict(binding,key=key,expires=expires.isoformat(),
                                                        matches_digest=cache['matches_digest'])}
    except providers.ProviderWait as exc:
        failure = dict(status='cooldown', until=exc.until)
        return {'status':'cooldown','matches':[],'binding':binding,'transient':True,'provider_wait':exc.details()}
    except (OSError,HTTPException,ValueError,KeyError,TypeError,AttributeError,OverflowError,subprocess.SubprocessError) as exc:
        if live:providers.observe('acoustid','unavailable' if isinstance(exc,(OSError,HTTPException)) else 'invalid response',lookup=lookup)
        failure = dict(status='unavailable', error_type=type(exc).__name__,
                       transient=bool((live and isinstance(exc,(OSError,HTTPException))) or
                                      isinstance(exc,HTTPError) and exc.code in providers.TRANSIENT))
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
