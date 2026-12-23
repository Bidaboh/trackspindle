"""Bounded cross-recording release discovery and independent placement support."""
from . import providers, release_pages, matching, identification_routes
from .models import AlbumObservation


def remember(row,choice):
    # Called under the identity commit lock. Never turn an inference from this
    # group, a manual approval or a suggestion into a vote for the next file.
    if choice.get('route') not in ('Embedded IDs','Complete metadata','Release ID and position',
                                   'Disc and position','Recording and edition','Recording and metadata'):
        return
    observation=AlbumObservation.objects.select_for_update().filter(job=row).first()
    if not observation:
        return
    observation.evidence['confirmed']=[choice['release_id'],choice['recording_id'],choice['track_id']]
    observation.save(update_fields=['evidence'])


def witnesses(rows):
    focus=rows[0]
    if not focus.get('tag_album'):
        return []
    result=[]
    seen=set(focus['recordings'])
    for peer in rows[1:]:
        if (peer['ambiguous'] or peer.get('tag_album')!=focus['tag_album']
                or not peer.get('tag_position') or not peer.get('duration')
                or peer.get('tag_conflict') or peer['codes']['invalid'] or peer['codes']['multiple']
                or (focus['artist'] and peer['artist'] and focus['artist']!=peer['artist'])):
            continue
        recording=peer.get('seed')
        if peer.get('confirmed'):
            recording=peer['confirmed'][1]
        if not recording or recording in seen:
            continue
        seen.add(recording)
        result.append((recording,peer))
    return result


def discover(config,rows,summary,budget):
    peers=witnesses(rows)
    if len(peers)<2:
        return set()
    # Deterministic sample for discovery. Every recorded witness is checked
    # against the validated tracklist before any consensus can be used.
    memberships=[]
    for recording,peer in sorted(peers,key=lambda p:p[0])[:4]:
        if peer.get('confirmed'):
            memberships.append({peer['confirmed'][0]})
            continue
        releases=release_pages.complete(
            lambda offset,limit:providers.get(config,'release',
                {'recording':recording,'limit':limit,'offset':offset}),
            item_key='releases',count_key='release-count',offset_key='release-offset',page_budget=budget)
        memberships.append({r['id'] for r in releases
                            if matching.discovery_text(r.get('title'))==rows[0]['tag_album']})
    common=set.intersection(*memberships)
    summary.update(browsed_peers=len(memberships),common_count=len(common))
    return common


def support(rows,release,report,config):
    if report.get('incomplete') or report.get('unmatched') or report.get('collisions') or (
            report.get('tied') or report.get('order_breaks') or not report.get('focus')):
        return []
    slots={(m['position'],t['position']):t for m in release['media'] for t in m['tracks']}
    positions={p['job']:(p['disc'],p['track']) for p in report['positions']}
    focus=slots[positions[rows[0]['job']]]['recording']['id']
    proof=[]
    for recording,peer in witnesses(rows):
        position=positions.get(peer['job'])
        if not position or recording==focus:
            return []
        disc,number=position
        track=slots[position]
        known=track.get('length') or track['recording'].get('length')
        if (peer.get('tag_total') and peer['tag_total']!=str(sum(d==disc for d,p in slots))
                or peer.get('disc_total') and peer['disc_total']!=str(len(release['media']))
                or track['recording']['id']!=recording or str(number)!=peer['tag_position']
                or (peer['tag_disc'] or ('1' if len(release['media'])==1 else ''))!=str(disc)
                or not known or abs(known-peer['duration'])>min(2000,config.get('IDENTIFY_DURATION_MS',2000))
                or peer.get('confirmed') and peer['confirmed']!=[release['id'],recording,track['id']]
                or peer.get('tag_title') and matching.title_relation(
                    peer['tag_title'],track.get('title') or track['recording']['title'])!='same'):
            return []
        proof.append(peer['job'])
    return proof


def select(options,summary,common,rows):
    if (summary.get('context_limited') or len(common)!=1 or summary['incomplete'] or summary['conflicts'] or
            rows[0].get('tag_conflict') or rows[0]['codes']['invalid']):
        return None
    top=summary['editions'][0] if summary.get('editions') else {}
    if (top.get('release') not in common or top.get('competing') or not top.get('margin')
            or len(top.get('witnesses',[]))<2):
        return None
    matches=[]
    for option in options:
        if option['release_id']!=top['release'] or not identification_routes.compatible(option):
            continue
        fields=set(option['matched_fields'])
        audio,_,_=identification_routes.corroboration(option)
        neighbors={p['track'] for p in top['positions'] if p['job'] in top['witnesses']
                   and p['disc']==option['disc']}
        bracketed=({option['position']-1,option['position']+1}<=neighbors)
        if ('tracknumber' not in fields and bracketed and audio and
                {'album','title','artist'}<=fields and not option.get('filename_conflicts')
                and sum(o['recording_id']==option['recording_id'] and o['release_id']==top['release']
                        for o in options)==1):
            matches.append(option)
        elif ('album' in fields and 'tracknumber' in fields and ('discnumber' in fields or option['single_medium'])
                and (audio or {'artist','title'}<=fields) and not option.get('filename_conflicts')):
            matches.append(option)
    if len(matches)!=1 or matches[0]['track_id']!=top['focus']:
        return None
    winner=matches[0]
    winner.update(route='Album consensus',eligible=True,consensus_jobs=top['witnesses'])
    return winner


def fence(choice,rows,location_id):
    """Recheck the source generations and exact witness snapshots at commit."""
    from django.db.models import F
    from .models import Location
    expected={r['job']:r for r in rows if r['job'] in choice['consensus_jobs']}
    observed=AlbumObservation.objects.filter(job_id__in=expected,job__location__present=True,
        job__generation=F('job__location__generation'),job__signature=F('job__location__signature')
    ).exclude(job__state__in=('failed','cancelled','superseded'))
    locations=list(observed.values_list('job__location_id',flat=True))
    list(Location.objects.filter(pk__in=locations+[location_id])
         .order_by('pk').select_for_update().values_list('pk',flat=True))
    locked=observed.order_by('job_id').select_for_update(of=('self',)).values_list(
        'job_id','evidence','job__location__asset__sha256')
    current={str(pk):e for pk,e,sha in locked if e['file']==sha}
    if current!=expected or len(current)<2:
        raise ValueError('Album evidence changed before placement. Retry identification.')
