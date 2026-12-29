"""Optional AcoustID recording evidence; credentials never stored in cache or events."""
import hashlib
from . import space
import json
import re
import subprocess
import time
import uuid
from datetime import timedelta
from urllib.parse import urlencode
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError
from http.client import HTTPException
from django.utils import timezone
from django.db import connections
from .models import ProviderCache
from django.views.decorators.debug import sensitive_variables
from . import providers

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def cached_matches(key):
    """Only reuse the same sanitized recording pairs accepted from a live lookup."""
    row=ProviderCache.objects.filter(pk=key,provider='acoustid',expires_at__gt=timezone.now()).first()
    if not row:return None
    body=row.response
    if not isinstance(body,dict) or body.get('status')!='complete' or not isinstance(body.get('matches'),list):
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
    return {**normalized_matches(pairs),'source':'cache'}


def normalized_matches(pairs):
    return {'status':'complete','matches':[
        {'recording_id':rec,'acoustid':aid,'score':score}
        for (rec,aid),score in sorted(pairs.items(),key=lambda item:(-item[1],item[0]))]}


@sensitive_variables()
def collect(config,path,duration_ms):
    from .provider_keys import acoustic_pair
    client, user_key = acoustic_pair()
    connections.close_all()
    if not client:
        return {'status':'not_configured','matches':[]}
    if not isinstance(duration_ms,(int,float)) or duration_ms<30000:
        return {'status':'too_short','matches':[]}
    live=False
    try:
        raw=subprocess.run(['fpcalc','-json','-length','120',str(path)],capture_output=True,text=True,timeout=180,check=True)
        fp=json.loads(raw.stdout)['fingerprint']
        if not isinstance(fp,str) or not re.fullmatch(r'[A-Za-z0-9_+/=-]+',fp):
            raise ValueError('Invalid fingerprint')
        duration=round(duration_ms/1000)
        key=hashlib.sha256(('acoustid:'+str(duration)+':'+fp).encode()).hexdigest()
        cached=cached_matches(key)
        providers.cache_probe('acoustid', cached is not None)
        if cached is not None:return cached
        while (delay:=providers.reserve('acoustid',1))>0:
            connections.close_all()
            with space.activity('Waiting for AcoustID pacing'):
                time.sleep(min(5,delay))
            cached=cached_matches(key)
            if cached is not None:return cached
        connections.close_all()
        req=Request('https://api.acoustid.org/v2/lookup',data=urlencode({'meta':'recordings','format':'json','duration':duration,'fingerprint':fp}).encode(),
            headers={'Acoustid-App-Key':client, **({'Acoustid-User-Key':user_key} if user_key else {}), 'User-Agent':config['MUSICBRAINZ_USER_AGENT'],'Accept':'application/json'})
        live=True
        try:
            with build_opener(NoRedirect()).open(req,timeout=config['PROVIDER_REQUEST_TIMEOUT_SECONDS']) as response:
                body=response.read(2*1024*1024+1)
        except HTTPError as exc:
            live=False
            exc.close()
            providers.http_failure('acoustid',exc)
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
        providers.observe('acoustid','ok')
        ProviderCache.objects.update_or_create(pk=key,defaults={'provider':'acoustid','response':result,'expires_at':timezone.now()+timedelta(seconds=config['PROVIDER_CACHE_TTL_SECONDS'])})
        return {**result,'source':'live'}
    except providers.ProviderWait:
        return {'status':'cooldown','matches':[],'transient':True}
    except (OSError,HTTPException,ValueError,KeyError,TypeError,AttributeError,OverflowError,subprocess.SubprocessError) as exc:
        if live:providers.observe('acoustid','unavailable' if isinstance(exc,(OSError,HTTPException)) else 'invalid response')
        return {'status':'unavailable','error_type':type(exc).__name__,'matches':[],
                'transient':bool((live and isinstance(exc,(OSError,HTTPException))) or
                                 isinstance(exc,HTTPError) and exc.code in providers.TRANSIENT)}


def competition(data, policy):
    """Count recording UUIDs, never fingerprint rows. A lead only describes rank."""
    enabled = policy.get('IDENTIFY_ACOUSTID', True)
    minimum = policy.get('IDENTIFY_ACOUSTID_MIN', 80) / 100
    scores = evidence(data)['scores']
    hits = {mid: score for mid, score in scores.items() if enabled and score >= minimum}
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
            'scores':dict(sorted(scores.items(),key=lambda item:(-item[1],item[0]))),
            'strong':sum(v>=.8 for v in scores.values())}
