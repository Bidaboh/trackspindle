"""Recording variant evidence and conditional album assignments."""
from . import matching, providers

RELATIONS=('remix','edit','version','remaster','instrumental','karaoke')
TIMING=('missing','both within tolerance','release only','recording only','both outside')


def variant(config,report,mid,item,tags):
    """Fetch a distinct recording representation. Never infer an alias from a name."""
    from .recording_competition import lookup
    from .identity import valid_external_id
    facts=report.setdefault('variants',{}).setdefault(mid,dict(status='unavailable'))
    try:
        detail=lookup(config,report,'recording/'+mid,
                      {'inc':'artist-credits+isrcs+recording-rels+artist-rels'})
    except providers.ProviderWait:
        facts['status']='delayed'
        raise
    except (OSError,ValueError,providers.InvalidResponse):
        return None
    if not isinstance(detail,dict):
        return None
    codes=detail.get('isrcs',[])
    if (detail.get('id')!=mid or detail.get('title')!=item.get('title')
            or detail.get('artist-credit')!=item.get('artist-credit')
            or not isinstance(codes,list) or not all(isinstance(x,str) for x in codes)
            or sorted(codes)!=sorted(item.get('isrcs',[]))):
        facts['status']='conflict'
        return None
    links=detail.get('relations')
    if not isinstance(links,list) or any(not isinstance(v,dict) for v in links):
        return None
    related=set()
    artists=set()
    for link in links:
        kind=link.get('type')
        if link.get('target-type')=='recording' and kind in RELATIONS:
            target=link.get('recording')
            rid=target.get('id') if isinstance(target,dict) else None
            if valid_external_id(rid) and rid in report['expected'] and rid!=mid:
                related.add((rid,kind))
        elif link.get('target-type')=='artist' and kind=='remixer':
            artist=link.get('artist')
            if (not isinstance(artist,dict) or not valid_external_id(artist.get('id'))
                    or not isinstance(artist.get('name'),str) or not artist['name'].strip()):
                return None
            artists.add((artist['id'],artist['name']))
    credits=tags.get('remixer') or []
    facts.update(status='observed',related=[dict(recording=r,kind=k) for r,k in sorted(related)],
                 remixer_count=len(artists))
    if len(artists)==len(credits)==1 and isinstance(credits[0],str):
        facts['credit_matches']=matching.mix_credit_key(credits[0])==matching.mix_credit_key(next(iter(artists))[1])
    value=detail.get('length')
    if type(value) is not int or not 0<value<2**31:
        return None
    facts['recording_ms']=value
    return value


def timing(observation,config):
    values=[observation.get(k) for k in ('source_ms','recording_ms','release_track_ms')]
    if any(type(v) is not int or v<=0 for v in values):
        return dict(result='missing')
    source,recording,track=values
    limit=min(1000,config.get('IDENTIFY_DURATION_MS',2000))
    a,b=abs(source-recording)<=limit,abs(source-track)<=limit
    return dict(result=TIMING[1 if a and b else 2 if b else 3 if a else 4],
                track_minus_recording_ms=track-recording,
                source_minus_track_ms=source-track,source_minus_recording_ms=source-recording,
                recording_confirmed=observation.get('verification')=='consistent')


def conditional_assignment(rows,release,config,proof,budget,bases):
    """Re-solve the same edition assuming the focus slot for inspection only."""
    from . import track_assignment
    independent=proof.get('independent_assignments') or {}
    if (proof.get('resolved') or len(independent)<2 or not proof.get('track')
            or proof.get('release')!=release['id'] or not track_assignment.shape_valid(release)):
        return
    sources={p['job']:p for p in rows}
    roots=set()
    for job in [rows[0]['job'],*independent]:
        own=set(sources.get(job,{}).get('roots') or [])
        if not own or roots & own:
            proof['conditional_assignment']=dict(status='dependent')
            return
        roots.update(own)
    count=1+sum(not p['release'] or p['release']==release['id'] for p in rows[1:])
    cost=2*count*count*(count+sum(len(d['tracks']) for d in release['media']))
    if cost>budget[0]:
        proof['conditional_assignment']=dict(status='budget')
        return
    from copy import deepcopy
    rows=deepcopy(rows)
    trial=[dict(rows[0],shared_slot=proof['track'])]
    for peer in rows[1:]:
        anchor=(proof.get('anchors') or {}).get(peer['job'])
        trial.append(dict(peer,retained_slot=anchor['track']) if anchor else dict(peer))
    result=track_assignment.assess(trial,release,config,budget,bases=bases,inspect_track=proof['track'])
    positions={p['job']:p for p in result.get('positions',[])}
    matched=0
    for job,item in independent.items():
        p=positions.get(job,{})
        if (p.get('track_id')==item['track_id'] and p.get('recording_id')==item['recording_id']
                and str(p.get('disc'))==item['disc']==rows[0].get('tag_disc')
                and str(p.get('track'))==item['position'] and p.get('evidence_scope')==item['basis']):
            matched+=1
    fits=(matched==len(independent) and result.get('slot_check')=='unopposed'
          and result.get('focus')==proof['track'] and result.get('margin',0)>0
          and not any(result.get(k) for k in ('tied','collisions','order_breaks','incomplete')))
    proof['conditional_assignment']=dict(status='consistent' if fits else 'unresolved',
        independent=len(independent),matched=matched,margin=result.get('margin'),
        collisions=result.get('collisions'),order_breaks=result.get('order_breaks'))
