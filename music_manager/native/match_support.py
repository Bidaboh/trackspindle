"""Best Match evidence that requires comparing several complete hypotheses."""
from . import matching
from .decision_checks import recording_conflict
from .recording_competition import complete


def explicit_slot(o, proof, observed, selected, established):
    """Allow one unmeasured, uncoded namesake outside a pinned, retained release."""
    target = o['recording_id']
    details = proof.get('detail_status',{})
    missing = [rid for rid,v in details.items() if v=='missing_duration']
    slots = observed.get('acoustic_slots',{}).get(target,[])
    if (not established or len(missing)!=1 or not proof.get('cache_inputs')
            or proof.get('purpose')!='advisory' or proof.get('claim_scope')!='single'
            or set(details)!=set(proof.get('expected',())) or set(proof.get('rows',{}))!=set(details)-set(missing)
            or any(details[r]!='complete' for r in proof['rows'])
            or len(slots)!=1 or slots[0]['track']!=o['track_id'] or slots[0]['isrc']!='Exact'
            or observed.get('release_hits')!=[target] or o.get('isrc_set_match')
            or not o.get('joint_assignment') or o.get('assignment_tied') or o.get('mismatches')
            or o.get('title_relation')!='same' or selected.get('title_match')!='same'
            or o.get('source_track_total')!=o.get('track_count') or not o.get('track_count')
            or not {'title','artist','album','tracknumber'}<=set(o['matched_fields'])
            or not all(o['identifiers'].get(k)=='match' for k in ('isrc','barcode','label',
                        'musicbrainz_releasegroupid','musicbrainz_artistid','musicbrainz_albumartistid'))
            or o.get('release_track_delta_ms') is None or o['release_track_delta_ms']>250
            or type(selected.get('delta')) is not int or selected['delta']>750 or selected['delta']!=o.get('provider_recording_delta_ms')):
        return False
    other = proof.get('untimed_metadata',{}).get(missing[0],{})
    return (other.get('isrc')=='Missing' and other.get('artist_match') and other.get('title_match')=='same'
            and not proof.get('variants',{}).get(missing[0],{}).get('related')
            and proof.get('duration_lookup',{}).get(missing[0])=='missing')


def compatible_family(o, options, report, *, aligned=False):
    """Recognize an exact source count amid competing layouts of the same album."""
    if (not o.get('source_track_total') or o['source_track_total']!=o.get('track_count')
            or not o.get('joint_assignment') or report.get('tied') or report.get('tied_rows')
            or o.get('mismatches') or o.get('outside_tolerance') or not o.get('single_medium')
            or o.get('release_track_delta_ms') is None or o['release_track_delta_ms']>500
            or o.get('provider_recording_delta_ms') is None or o['provider_recording_delta_ms']>(250 if aligned else 100)
            or report.get('focus')!=o['track_id'] or report.get('margin',0)<=0
            or not {'title','artist','album','albumartist','date','tracknumber'}<=set(o['matched_fields'])):
        return ''
    # assignment_tied can denote competing editions. Reject ties within
    # the release above, then require agreement between editions here.
    same = [v for v in options if v.get('release_group')==o['release_group']
            and v.get('disc')==o['disc'] and v.get('position')==o['position']
            and not v.get('mismatches') and v.get('title_relation')=='same'
            and not v.get('outside_tolerance') and not v.get('review_only_tracklist')]
    if any(v.get('recording_id')!=o['recording_id'] for v in same):
        return ''
    if len({v['release_id'] for v in same if v.get('totals_conflict')})>=2:
        return 'compatible_total'
    if len({v['release_id'] for v in same if v.get('track_count')==o['track_count']})>=2:
        return 'same_position'
    return ''


def rival_separated(position, other_position, track_delta, recording_delta, artist_match):
    return (position!=other_position and type(track_delta) is int and track_delta>=1500
            and type(recording_delta) is int and recording_delta>=1200 and artist_match is False)


def remaster_audio(o, hits, proof, observed):
    target = o['recording_id']
    if hits.get(target,0)<.98 or hits[target]!=max(hits.values()):
        return False
    if len(hits)==1:
        return o.get('unique_acoustic')
    if (proof.get('purpose')!='advisory' or not proof.get('competition_version') or not complete(proof)
            or proof.get('target') not in (None,target)
            or set(proof.get('expected',()))!=set(hits) or proof.get('catalog_conflict')
            or proof.get('exact_catalog')=='conflicts' or proof.get('claim_scope')!='none'):
        return False
    selected = proof['rows'][target]
    if (type(selected.get('delta')) is not int or not selected.get('artist_match') or selected.get('delta')!=o.get('provider_recording_delta_ms')
            or matching.title_relation(o['text']['title'],selected.get('title'))!='same'):
        return False
    for rid in hits.keys()-{target}:
        rival = proof['rows'][rid]
        if (rival.get('title') in (None,'','Withheld') or rival.get('isrc')!='Missing' or rival['delta']<1200
                or proof.get('variants',{}).get(rid,{}).get('related')
                or rival.get('title_match') not in ('different','version difference')):
            return False
        for slot in observed['acoustic_slots'].get(rid,[]):
            if not rival_separated(o['position'],slot.get('position'),slot.get('delta'),
                                   rival['delta'],rival.get('artist_match')):
                return False
    return True


def score_sequence(o, observed, hits, selected, peers):
    """The numbered, measured score can resolve a lower-ranked uncoded rival."""
    target = o['recording_id']
    slots = observed.get('acoustic_slots',{}).get(target,[])
    return bool(len(peers)>=6 and o.get('source_track_total') and o['source_track_total']==o.get('track_count')
            and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=125
            and len(slots)==1 and slots[0]['track']==o['track_id']
            and slots[0]['isrc'] in ('Exact','Overlapping')
            and type(selected.get('delta')) is int and selected['delta']<=2500
            and selected['delta']==o.get('provider_recording_delta_ms')
            and all(hits[target]-score>=.08 for rid,score in hits.items() if rid!=target))


def shared_slot(o,proof,hits,observed,trace):
    """One strong release-specific hypothesis. Keep every competing recording distinct."""
    target = o['recording_id']
    slots = observed.get('acoustic_slots',{}).get(target,[])
    single = (o.get('confirmed_single') and o.get('track_count')==1 and
              o.get('provider_recording_delta_ms')==0 and o.get('release_track_delta_ms') in range(6))
    if (not trace or not (single or trace.get('compatible_total') or trace.get('same_position'))
            or o.get('mismatches') or not o.get('joint_assignment') or not o.get('single_medium')
            or not {'title','artist','album','albumartist','date','tracknumber'}<=set(o['matched_fields'])
            or o.get('source_track_total')!=o['track_count'] or o.get('title_relation')!='same'
            or (o.get('assignment_tied') and not trace.get('same_position'))
            or o.get('context_only') or o.get('identifiers')
            or not trace.get('assigned') or trace.get('occupied') or trace.get('disputed')
            or proof.get('target') not in (None,target)
            or proof.get('claim_scope')!='none' or proof.get('purpose')!='advisory'
            or not proof.get('competition_version') or not proof.get('cache_inputs') or recording_conflict(proof)
            or any(proof.get(k) for k in ('cache_unbound','delayed','over_budget','catalog_conflict'))
            or proof.get('exact_catalog')=='conflicts' or set(proof.get('expected',[]))!=set(hits)
            or len(hits)<2 or hits.get(target,0)<max(.95,max(hits.values()))
            or observed.get('release_hits')!=[target] or len(slots)!=1 or slots[0]['track']!=o['track_id']):
        return False
    selected = proof.get('rows',{}).get(target,{})
    if (type(selected.get('delta')) is not int or not selected.get('artist_match') or selected.get('title_match')!='same'
            or selected.get('delta')!=o.get('provider_recording_delta_ms')
            or selected.get('isrc') not in ('Missing','Unclaimed')):
        return False
    if trace.get('aligned_roster') and not complete(proof):
        return False
    if not complete(proof):
        if not trace.get('compatible_total') or len(hits)!=2 or selected['delta']>10:
            return False
        other = next(iter(hits.keys()-{target}))
        row = proof.get('untimed_metadata',{}).get(other,{})
        return (proof.get('detail_status')=={target:'complete',other:'missing_duration'}
                and row.get('title_match')=='same' and row.get('artist_match') and row.get('isrc')=='Missing'
                and proof.get('duration_lookup',{}).get(other)=='missing'
                and not proof.get('variants',{}).get(other,{}).get('related'))
    for rid in hits.keys()-{target}:
        row = proof['rows'][rid]
        if row.get('title') in (None,'','Withheld') or row.get('isrc') not in ('Missing','Unclaimed'):
            return False
        if row.get('title_match')=='same' and row.get('artist_match'):
            if (row['delta']<selected['delta']+(750 if single or trace.get('aligned_roster') else 250)
                    or proof.get('variants',{}).get(rid,{}).get('related')):
                return False
        elif row.get('title_match') not in ('different','version difference') or row['delta']<1000:
            return False
    return True
