"""Independent release evidence for Best Match. Never synthesize acoustic votes."""
from . import identifiers, matching, provider_outage


def ancillary_only(claims):
    invalid = set(claims.get('invalid', ()))
    return (bool(invalid) and invalid <= {'label','catalognumber','barcode'}
            and not claims.get('multiple') and not any(identifiers.claimed(claims,k) for k in invalid))


def observe(report, rows, release, tracks):
    """Keep independently tagged positions separate from fingerprinted peers."""
    if (len(tracks)<4 or rows[0].get('acoustic_complete') or report.get('incomplete')
            or report.get('focus') not in tracks):
        return
    sources = {row['job']:row for row in rows}
    focus = rows[0]
    peers, roots = {}, set(focus.get('roots',()))
    disputed = report['best_match_inputs']['repeated']
    for slot in report['positions']:
        row = sources[slot['job']]
        track = tracks[slot['track_id']]
        rec = track['recording']
        codes = row.get('codes',{})
        if (row is focus or row.get('vote_history') not in ('fresh','confirmed','raw')
                or row.get('ambiguous') or row.get('tag_conflict') or row.get('conflicting_totals')
                or row.get('dependent_placement') or slot.get('advisory_local')
                or not row.get('roots') or roots.intersection(row['roots'])
                or [slot['disc'],slot['track']] in disputed
                or rec['id'] in peers or rec['id']==tracks[report['focus']]['recording']['id']
                or not row.get('duration') or not track.get('length') or not rec.get('length')
                or row.get('tag_release')!=release['id'] or row.get('track')!=track['id']
                or (row.get('tag_recording') or '').lower()!=rec['id']
                or row.get('acoustic_ids') and row['acoustic_ids']!=[rec['id']]
                or row.get('tag_position')!=str(slot['track']) or row.get('tag_disc')!=str(slot['disc'])
                or row.get('tag_album')!=matching.discovery_text(release.get('title'))
                or row.get('version_tags') or not row.get('tag_artist')
                or not matching.credit_matches(track.get('artist-credit'),row['tag_artist'])
                or not row.get('tag_title') or any(matching.title_relation(row['tag_title'],v)!='same'
                    for v in (track.get('title'),rec.get('title')))
                or identifiers.peer_conflicts(row,release,track)
                or codes.get('multiple') or codes.get('invalid') and not ancillary_only(codes)
                or not codes.get('isrc') or any(v!='match' for v in identifiers.compare(codes,release,rec).values())):
            continue
        error = max(abs(row['duration']-v) for v in (track['length'],rec['length']))
        if error<=1000:
            peers[rec['id']] = error
            roots.update(row['roots'])
    if peers:
        report['best_match_inputs']['tagged_offsets'] = sorted(peers.values())


def supported(o, data, report, policy, claims):
    """Check the same proof when selecting and under the registration fence."""
    acoustic = data.get('acoustid') or {}
    short = acoustic.get('status')=='too_short'
    duration = (data.get('technical') or {}).get('duration_ms')
    tags = data['tags']
    limit = min(policy.get('IDENTIFY_DURATION_MS',2000),500 if short else 1000)
    if (not (short or provider_outage.acoustic_gap(data)) or acoustic.get('matches')!=[]
            or type(duration) is not int or duration<=0 or short!=(duration<30000)
            or not o.get('eligible') or not o.get('joint_assignment') or o.get('assignment_tied')
            or not o.get('track_id') or o['track_id']!=report.get('focus') or report.get('margin',0)<=0
            or any(report.get(k) for k in ('order_breaks','tied','tied_rows','incomplete','excluded_by'))
            or o.get('mismatches') or o.get('filename_conflicts') or o.get('outside_tolerance')
            or o.get('title_relation')!='same' or tags.get('edition_version') or o.get('unique_acoustic')
            or not {'title','album','artist','albumartist','discnumber','tracknumber'}<=set(o.get('matched_fields',()))
            or not o.get('source_track_total') or o['source_track_total']!=o.get('track_count')
            or o.get('source_disc_total') and o['source_disc_total']!=o.get('disc_count')
            or claims.get('multiple') or not claims.get('isrc')
            or o.get('identifiers',{}).get('isrc')!='match'
            or any(v!='match' for v in o['identifiers'].values())
            or not all(type(o.get(k)) is int and 0<=o[k]<=limit for k in
                       ('release_track_delta_ms','provider_recording_delta_ms','duration_delta_ms'))):
        return ''
    obs = report.get('best_match_inputs') or {}
    slot = [o['disc'],o['position']]
    if (not obs or slot in obs.get('repeated',[]) or slot in obs.get('occupied',[])
            or o.get('slot_check') in ('contested','incompatible')
            or report.get('collisions') and not report.get('isolated')):
        return ''
    peers = sum(delta<=limit for delta in obs.get('tagged_offsets',[]))
    ids = {'musicbrainz_recordingid':'recording_id','musicbrainz_albumid':'release_id',
           'musicbrainz_releasetrackid':'track_id'}
    if (all(o.get(k) for k in ('recording_match','edition_match','placement_match'))
            and all(len(tags.get(k,[]))==1 and tags[k][0].lower()==o.get(v) for k,v in ids.items())):
        if 'date' not in o['matched_fields']:
            return ''
        if claims.get('invalid') and (not ancillary_only(claims)
                or not all(o['identifiers'].get(k)=='match' for k in
                ('musicbrainz_artistid','musicbrainz_albumartistid','musicbrainz_releasegroupid'))
                or peers<3 and (report.get('matched',0)<4 or report.get('coverage',0)<75)):
            return ''
        return 'tagged_slot' if not short or peers>=3 else ''
    if (not claims.get('invalid') and (not tags.get('date') or 'date' in o['matched_fields'])
            and policy['IDENTIFY_MUSICBRAINZ']=='standard'
            and not any(report.get(k) for k in ('collisions','competing','competitors','gaps','unmatched'))
            and report.get('coverage')==100 and peers>=3 and peers+1==obs.get('tracks')==o.get('album_track_count')
            and report.get('matched')==obs['tracks']):
        return 'tagged_sequence'
    return ''
