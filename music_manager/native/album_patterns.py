"""Release-relative interpretation. Preserve original rows and tag claims."""
from collections import Counter
from datetime import timedelta
from django.utils import timezone
from .identification_evidence import digest
from .models import ProviderCache
from . import matching


def compare(rows,slots,tolerance):
    by_slot={(d,t['position']):i for i,(d,t) in enumerate(slots)}
    durations=[t.get('length') or t['recording'].get('length') for _,t in slots]
    schemes={}
    for scheme in ('disc','continuous','hundreds','thousands','side'):
        mapping={}
        deltas=[]
        for i,row in enumerate(rows):
            number=row.get('tag_position') or row['position'] or row.get('packed','')
            disc=row.get('tag_disc') or row['disc'] or '1'
            if scheme=='side':
                key=row.get('side','').upper()
                candidates=[j for j,(d,t) in enumerate(slots) if key and str(t.get('number','')).upper()==key]
                if len(candidates)!=1:
                    continue
                j=candidates[0]
                medium,track=slots[j]
                if (row.get('ambiguous') or row.get('tag_conflict')
                        or row.get('disc') and str(medium)!=row['disc']
                        or number and number.upper() not in (key,str(track['position']))):
                    continue
            else:
                if not (number.isdecimal() and disc.isdecimal() and max(len(number),len(disc))<8):
                    continue
                n=int(number)
                if scheme=='continuous':
                    j=n-1
                elif scheme=='disc':
                    j=by_slot.get((int(disc),n),-1)
                else:
                    j=by_slot.get(divmod(n,100 if scheme=='hundreds' else 1000),-1)
            if not 0<=j<len(slots) or not durations[j] or not row.get('duration'):
                continue
            d,t=slots[j]
            if row.get('tag_disc') and str(d)!=row['tag_disc']:
                continue
            delta=row['duration']-durations[j]
            if abs(delta)>tolerance:
                continue
            if row.get('track') and row['track']!=t['id']:
                continue
            if row.get('tag_title') and matching.title_relation(row['tag_title'],t.get('title') or t['recording']['title'])!='same':
                continue
            mapping[i]=j
            deltas.append(delta)
        if len(mapping)>=3 and len(set(mapping.values()))==len(mapping):
            schemes.setdefault(tuple(mapping.items()),(scheme,mapping,deltas))
    if not schemes:
        return rows,{}
    winners=sorted(schemes.values(),key=lambda v:-len(v[1]))
    name,chosen,deltas=winners[0]
    if len(winners)>1 and len(winners[1][1])==len(chosen):
        return rows,dict(scheme='Competing numbering patterns')
    summary=dict(scheme=name,aligned=len(chosen),total_delta=sum(deltas),
                 spread=max(deltas)-min(deltas),missing=len(slots)-len(chosen))
    revised=list(rows)
    for i,j in chosen.items():
        d,t=slots[j]
        # Alternate interpretations only guide assignment. Embedded claims
        # still face the independent placement and conflict checks.
        if name=='side':
            # Only fill a missing numerical position. Preserve embedded
            # track and disc claims for the independent assignment checks.
            if not rows[i].get('tag_position') and not rows[i].get('position'):
                revised[i]=dict(rows[i],disc=str(d),position=str(t['position']))
        elif name!='disc' and not rows[i].get('tag_disc'):
            revised[i]=dict(rows[i],disc=str(d),position=str(t['position']))
    return revised,summary


def matrix(rows,release,slots,tolerance,edge):
    if len(rows)<3:
        return [[edge(row,release,s,tolerance) for s in slots] for row in rows]
    # Same album, different worker focus. Reuse only identical evidence
    # snapshots. Restore focus order before solving or comparing margins.
    keys=[digest(row) for row in rows]
    # Sort object keys recursively, including JSONB round trips. Only the
    # worker focus may move. Track order and evidence arrays are meaningful.
    key=digest(['album-edges-v6',sorted(keys),release,tolerance,
                [(disc,track['id']) for disc,track in slots]])
    cached=ProviderCache.objects.filter(pk=key,provider='album-local',
        expires_at__gt=timezone.now()).values_list('response',flat=True).first()
    if (isinstance(cached,dict) and set(cached)==set(keys)
            and all(isinstance(cached[k],list) and len(cached[k])==len(slots)
                    and all(type(v) is int and v>=0 for v in cached[k]) for k in keys)):
        return [cached[k] for k in keys]
    weights=[[edge(row,release,s,tolerance) for s in slots] for row in rows]
    if len(rows)*len(slots)<=50000:
        ProviderCache.objects.update_or_create(pk=key,defaults=dict(provider='album-local',
            response=dict(zip(keys,weights)),expires_at=timezone.now()+timedelta(minutes=15)))
    return weights


def issues(rows):
    problems=[]
    for key,label in [('tag_position','Repeated track number'),('tag_title','Repeated title'),
                      ('tag_recording','Repeated recording identifier'),('tag_artist','Repeated compilation credit')]:
        counts=Counter(row.get(key) for row in rows if row.get(key))
        if len(rows)>=3 and counts and max(counts.values())>=max(3,len(rows)*.8):
            if key!='tag_artist' or any(r.get('compilation') for r in rows):
                problems.append(label)
    by_position={}
    for row in rows:
        key=(row.get('tag_disc') or '1',row.get('tag_position',''))
        if not key[1].isdecimal() or len(key[1])>8:
            continue
        by_position.setdefault((key[0],int(key[1])),[]).append(row)
    for shift in (-1,1):
        shifted=0
        for (disc,pos),entries in by_position.items():
            neighbors=by_position.get((disc,pos+shift),[])
            if len(entries)==len(neighbors)==1 and entries[0].get('path_title') and (
                    matching.title_relation(entries[0]['path_title'],neighbors[0].get('tag_title'))=='same'
                    and matching.title_relation(entries[0]['path_title'],entries[0].get('tag_title'))!='same'):
                shifted+=1
        if shifted>=3:
            problems.append('Titles appear shifted by one position')
    return problems

