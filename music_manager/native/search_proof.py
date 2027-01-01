"""Album-bound search evidence. No function here grants placement or changes tags."""
from . import acoustid, identifiers, matching, witness_history


def observe(option, release, rows, report, data, config, code_conflict):
    """Prove an album-wide ordinal against the unmodified full release and solve."""
    layout=option.get('layout_evidence') or {}
    if (config.get('IDENTIFY_PROFILE')!='best_match' or config.get('IDENTIFY_MUSICBRAINZ')!='standard'
            or not layout.get('source_position_matches') or layout.get('contradictory_positions')
            or not rows or not report or code_conflict or not option.get('joint_assignment')
            or not option.get('unique_acoustic') or option.get('outside_tolerance')
            or option.get('release_track_delta_ms') is None or option['release_track_delta_ms']>1000
            or not {'title','artist','album','albumartist','date'}<=set(option['matched_fields'])
            or set(option['mismatches'])-{'tracknumber','discnumber'}
            or any(report.get(k) for k in ('tied','tied_rows','collisions','order_breaks','incomplete'))
            or report.get('focus')!=option['track_id'] or report.get('margin',0)<=0
            or rows[0].get('opposition_claims') or data.get('disc_evidence',{}).get('claims')):
        return
    # The observation alone does not establish that these peers were assigned
    # independently. Rejoin them to real solver positions and current histories.
    slots={t['id']:(i,d,t) for i,(d,t) in enumerate(sorted(
        ((d['position'],t) for d in release['media'] for t in d['tracks']),
        key=lambda pair:(pair[0],pair[1]['position'])),1)}
    if len(slots)!=option['album_track_count']:
        return
    positions={p['job']:p for p in report['positions']}
    roots=set(rows[0].get('roots') or [])
    peers={}
    discs={option['disc']}
    for row in rows[1:]:
        if (row.get('tag_album')!=matching.discovery_text(release['title'])
                or row.get('tag_release') and row['tag_release']!=release['id']):
            continue
        slot=positions.get(row['job'])
        if not slot or slot.get('advisory_local') or slot.get('evidence_scope')!='unique_acoustic':
            continue
        ordinal,disc,track=slots[slot['track_id']]
        rid=track['recording']['id']
        if (row.get('tag_disc')!='1' or row.get('disc_total')!='1'
                or row.get('tag_position')!=str(ordinal) or row.get('tag_total')!=str(len(slots))):
            return
        raw=row.get('vote_history')=='raw' and row.get('independent_raw') is True
        if (not (raw or witness_history.permits_vote(row)) or not row.get('roots')
                or roots.intersection(row['roots']) or rid in peers or rid==option['recording_id']
                or row.get('conflicting_totals') or row.get('tag_conflict') or row.get('ambiguous')
                or row.get('acoustic_ids')!=[rid] or not row.get('acoustic_complete')
                or identifiers.peer_conflicts(row,release,track)
                or matching.title_relation(row.get('tag_title'),track.get('title') or track['recording']['title'])!='same'
                or matching.discovery_text(row.get('tag_albumartist'))!=matching.discovery_text(option['text']['albumartist'])
                or not row.get('duration') or not track.get('length')
                or abs(row['duration']-track['length'])>min(config.get('IDENTIFY_DURATION_MS',2000),1000)):
            continue
        peers[rid]=row['job']
        roots.update(row['roots'])
        discs.add(disc)
    if len(peers)>=2 and len(discs)==len(release['media']):
        option['flattened_peers']=peers


def candidate(option):
    """Only Best match consumes this copy. Keep the raw disagreement for review."""
    # A saved successful proposal may be compared again in preview.
    # Re-evaluate its evidence instead of trusting an old disposition.
    if option.get('flattened'):
        option=dict(option,flattened=False,code_conflict=True,totals_conflict=True)
    if (option.get('total_scope')=='disc_conflict' and option.get('totals_conflict')
            and not option.get('identifier_disagreement',True) and option.get('unique_acoustic')
            and (option.get('layout_evidence') or {}).get('source_position_matches')
            and len(option.get('flattened_peers',{}))>=2):
        result=dict(option,flattened=True,code_conflict=False,totals_conflict=False)
        if result.get('excluded_by')==['track or disc total']:
            result.pop('excluded_by')
        return result
    return option


def resolved(options, reports, summary, data, config, release_ids, manifests):
    """End broad membership discovery only for a fully compared album scope.

    A unique recording alone does not authorize its placement. The ordinary
    selection, certificates, album fence and catalog checks all still run.
    """
    if (config.get('IDENTIFY_PROFILE')!='best_match' or config.get('IDENTIFY_MUSICBRAINZ')!='standard'
            or not options or set(manifests)!=set(release_ids)
            or any(summary.get(k) for k in ('search_gaps','incomplete','conflicts','context_limited',
                                           'invalid_recording_rows','discovery_changed','temporary_provider'))
            or any(r.get('incomplete') or not r.get('best_match_inputs') for r in reports)):
        return False
    index={r['release']:r for r in reports}
    if set(index)!=set(manifests):
        return False
    related=[candidate(o) for o in options if {'title','artist','album'}<=set(o['matched_fields'])
             and not o.get('outside_tolerance') and o.get('release_track_delta_ms') is not None]
    if not related:
        return False
    recordings={o['recording_id'] for o in related}
    positions={(o['disc'],o['position']) for o in related}
    facts=dict(matching_editions=len({o['release_id'] for o in related}),recordings=len(recordings),
               positions=len(positions),flattened_candidates=sum(bool(o.get('layout_evidence')) for o in related),
               decisive=False)
    summary['album_search']=facts
    hits=acoustid.competition(data.get('acoustid'),config)['hits']
    if (len(recordings)!=1 or len(hits)!=1 or set(hits)!=recordings or max(hits.values())<.95
            or (data.get('acoustid') or {}).get('status')!='complete'):
        return False
    facts['unique_recording']=True
    if (len(positions)!=1 or config.get('IDENTIFY_SEARCH_EFFORT')=='exhaustive'
            or len({o['release_group'] for o in related})!=1
            or len(related)!=len(options) or len(related)!=len(reports)):
        return False
    # Require one eligible scope anchor per edition. A matched release-group
    # ID binds the complete group browse. Otherwise demand a fully measured
    # album from independent recordings covering every remaining position.
    layouts=set()
    for o in related:
        report=index[o['release_id']]
        observed=report['best_match_inputs']
        layouts.add(observed.get('layout'))
        if (not o.get('joint_assignment') or report.get('focus')!=o['track_id']
                or not report.get('margin') or o['release_track_delta_ms']>1000
                or o.get('title_relation')!='same'
                or any(report.get(k) for k in ('tied','collisions','order_breaks','tied_rows'))
                or any(o.get(k) for k in ('context_only','code_conflict','id_conflict','version_conflict',
                                          'conflicting_tags','invalid_identifiers','calendar_conflicts',
                                          'review_only_tracklist'))
                or config.get('IDENTIFY_FILENAME_REVIEW') and o.get('filename_conflicts')
                or set(o['mismatches'])-({'tracknumber','discnumber'} if o.get('flattened') else set())
                or not {'albumartist','date'}<=set(o['matched_fields'])):
            return False
        peers=o.get('flattened_peers') or observed.get('peers',{})
        bound=(o['identifiers'].get('musicbrainz_releasegroupid')=='match'
               and 'Release group' in summary.get('search_stages',()))
        if not bound and (len(peers)<2 or len(peers)!=o['album_track_count']-1 or report.get('gaps')!=0):
            return False
    if len(layouts)!=1 or not all(layouts):
        return False
    facts['decisive']=True
    return True
