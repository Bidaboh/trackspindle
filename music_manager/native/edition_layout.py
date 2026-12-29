"""Observe possible flattened album numbering without altering source claims.

A matching global count and ordinal are structural evidence, not proof of
recording identity or authority to relabel the provider's disc positions.
"""
from . import matching as m


def profile(tags,release,rows,config):
    def single(key):
        values=tags.get(key) or []
        return m.number_key(values[0]) if len(values)==1 else ''
    if len(release['media'])<=1 or single('disctotal')!='1' or single('discnumber')!='1':
        return {}
    media=sorted(release['media'],key=lambda d:d['position'])
    slots=[(d['position'],t) for d in media for t in sorted(d['tracks'],key=lambda t:t['position'])]
    if single('tracktotal')!=str(len(slots)):
        return {}
    if ({d['position'] for d in media}!=set(range(1,len(media)+1))
            or any({t['position'] for t in d['tracks']}!=set(range(1,len(d['tracks'])+1)) for d in media)):
        return {}
    # Count distinct independent source observations whose exact tagged global
    # ordinal and unique acoustic recording agree with this full tracklist.
    # They remain diagnostic, not placement witnesses.
    matched=set()
    contradictory=set()
    timed=set()
    roots=set(rows[0].get('roots') or []) if rows else set()
    duplicates=0
    for peer in rows[1:]:
        pos=peer.get('tag_position','')
        if (peer.get('disc_total')!='1' or peer.get('tag_disc')!='1'
                or peer.get('tag_total')!=str(len(slots)) or not isinstance(pos,str)
                or not pos.isascii() or not pos.isdecimal() or len(pos)>9
                or peer.get('tag_conflict') or peer.get('ambiguous') or peer.get('conflicting_totals')
                or (peer.get('codes') or {}).get('invalid') or (peer.get('codes') or {}).get('multiple')
                or peer.get('tag_release') not in ('',None,release['id'])
                or peer.get('tag_album')!=m.discovery_text(release['title'])
                or not peer.get('acoustic_complete') or len(peer.get('acoustic_ids') or [])!=1):
            continue
        own=set(peer.get('roots') or [])
        if not own or roots & own:
            duplicates+=1
            continue
        roots.update(own)
        i=int(pos)
        if not 1<=i<=len(slots):
            contradictory.add(i)
            continue
        _,candidate=slots[i-1]
        if (peer['acoustic_ids'][0]==candidate['recording']['id']
                and m.title_relation(peer.get('tag_title'),candidate.get('title') or candidate['recording']['title'])=='same'):
            if str(i)==single('tracknumber'):
                continue
            matched.add(i)
            duration=peer.get('duration')
            lengths=(candidate.get('length'),candidate['recording'].get('length'))
            if type(duration) is int and duration>0 and all(type(v) is int and v>0 and
                    abs(v-duration)<=config.get('IDENTIFY_DURATION_MS',2000) for v in lengths):
                timed.add(i)
        else:
            contradictory.add(i)
    return dict(ordinals={t['id']:i for i,(_,t) in enumerate(slots,1)},source_position=single('tracknumber'),
                provider_discs=len(media),provider_tracks=len(slots),
                independent_positions=len(matched-contradictory),contradictory_positions=len(contradictory),timed_positions=len(timed-contradictory),duplicate_peers=duplicates)

def observe(context,medium,track):
    ordinal=context.get('ordinals',{}).get(track['id'])
    if ordinal is None:
        return {}
    return dict(kind='flattened_candidate',ordinal=ordinal,source_position_matches=context['source_position']==str(ordinal),
                provider_disc=medium['position'],provider_position=track['position'],
                **{k:context[k] for k in ('provider_discs','provider_tracks','independent_positions','contradictory_positions','timed_positions','duplicate_peers')})
