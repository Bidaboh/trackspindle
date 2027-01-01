"""Bounded automatic front discovery. Borrowing never creates a release mapping."""
import hashlib
import json
import re
from urllib.error import HTTPError

from django.utils import timezone

from . import providers
from .models import Edition, Location, ProviderCache


def audit(edition, trace, outcome):
    trace.update(outcome=outcome, at=timezone.now().isoformat())
    Edition.objects.filter(pk=edition.pk, album_id=edition.album_id,
        roster_revision=edition.roster_revision).update(artwork_search=trace)


def group_index(group, config):
    from . import artwork as art, identity
    key = hashlib.sha256(('front-group-v1:'+group).encode()).hexdigest()
    hit = ProviderCache.objects.filter(pk=key,provider='coverartarchive',
                                       expires_at__gt=timezone.now()).first()
    if hit and isinstance(hit.response,dict):
        mid = hit.response.get('release')
        return identity.valid_id(mid) if mid else None
    try:
        data,_ = art.paced('https://coverartarchive.org/release-group/'+group,
                           art.MAX_INDEX,'application/json',config)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        mid = None
    else:
        index = json.loads(data)
        mid = identity.valid_id(index['release'].split('/')[-1])
        if not art.fronts(index,mid):
            mid = None
        providers.observe('coverartarchive','ok')
    ttl = min(86400,config['PROVIDER_CACHE_TTL_SECONDS'])
    ProviderCache.objects.update_or_create(pk=key,defaults=dict(provider='coverartarchive',
        response={'release':mid},expires_at=providers.cache_expiry(ttl)))
    return mid


def sequence(body):
    return [(disc['position'],track['position'],track['recording']['id'])
            for disc in body['media'] for track in disc['tracks']]


def artwork_source(edition, mid, config, trace):
    from . import artwork as art, identity, enrichment
    try:
        group = enrichment.unique_id('album',edition.album_id)
    except ValueError:
        trace['group']='mapping_conflict'
        return
    base = identity.release_detail(config,mid)
    if not base or base['release-group']['id'] != group:
        trace['group']='mapping_conflict'
        return
    def performers(body):
        ids=[item.get('artist',{}).get('id') for item in body.get('artist-credit') or []]
        return ids if all(ids) else []
    def compatible(body):
        return (body and body['release-group']['id']==group and body.get('status')=='Official'
                and body['title'].casefold()==base['title'].casefold()
                and performers(base) and performers(body)==performers(base)
                and not re.search(r'\b(deluxe|limited|bonus|anniversary|alternate|special edition|expanded)\b',
                                  body['title']+' '+(body.get('disambiguation') or ''),re.I))
    try:
        preferred = group_index(group,config)
    except (ValueError,TypeError,KeyError,AttributeError,IndexError):
        trace['rejected']=True
        preferred=None
    trace['group']='absent' if not preferred else 'unusable'
    def check(rid, origin):
        if rid==mid:
            return
        probe={'release':rid,'origin':origin,'result':'unavailable'}
        trace.setdefault('probes',[]).append(probe)
        other=identity.release_detail(config,rid)
        trace['compared']=trace.get('compared',0)+1
        if not compatible(other) or (origin=='sibling' and sequence(other)!=sequence(base)):
            probe['result']='incompatible'
            trace['incompatible']=trace.get('incompatible',0)+1
            return
        choices=art.cached_index(rid,config)['choices']
        probe['result']='selected' if len(choices)==1 else 'conflict' if choices else 'no_front'
        if len(choices)==1:
            trace.update(origin=origin, borrowed=True, release=rid)
            return choices[0]
        if choices:
            trace['conflicting']=True
    if preferred:
        choice=check(preferred,'group')
        if choice:
            trace['group']='selected'
            return choice
    page=providers.get(config,'release',{'release-group':group,'limit':25,'offset':0})
    trace['sibling_page']=len(page['releases'])
    trace['sibling_more']=page['release-count']>len(page['releases'])
    siblings=[r for r in page['releases'] if r.get('id') not in (preferred,mid)
              and r.get('status')=='Official' and r.get('title')==base['title']
              and (r.get('cover-art-archive') or {}).get('front') is not False]
    for row in sorted(siblings,key=lambda r:(bool(r.get('disambiguation')),
                        r.get('country')!=base.get('country'),r.get('date') or '9999',r['id']))[:3]:
        choice=check(identity.valid_id(row['id']),'sibling')
        if choice:
            return choice


def embedded(edition,config,trace):
    from .artwork import local_front
    rows=Location.objects.filter(track__edition=edition,role='jellyfin',managed=True,
        root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'],present=True,asset__isnull=False
        ).order_by('track_id','pk').distinct('track_id')[:6]
    counts={}
    winner=None
    best=0
    for loc in rows:
        try:
            picture=local_front(edition,config,dict(location=loc.pk,asset=loc.asset_id,placement=loc.track_id))
        except (OSError,ValueError,RuntimeError,KeyError,TypeError):
            continue
        digest=hashlib.sha256(picture['data']).digest()
        counts[digest]=counts.get(digest,0)+1
        if counts[digest]>best:
            winner,best=picture,counts[digest]
    trace.update(embedded_votes=best,embedded_variants=len(counts))
    if winner and best*2>sum(counts.values()):
        trace.update(origin='embedded',borrowed=False)
        winner['art_origin']={'origin':'embedded','borrowed':False}
        return winner
    if counts:
        trace['conflicting']=True
