"""Opt-in selection from completed comparisons, shared with the read-only preview.

Only the live caller can certify releases and register a placement. Scores order
the review UI and are deliberately absent from this decision.
"""
import re
from collections import defaultdict
from django.db.models import Count, Q

from . import outage_match, provider_outage, match_support, album_support, search_proof, acoustid, edition_date, identifiers, matching, track_assignment
from .decision_checks import recording_conflict
from .identification_evidence import digest
from .models import ExternalIdentity, Location, MetadataFact


def _title_key(value):
    # Only presentation changes. Keep mix, performance and edit descriptors.
    value = re.sub(r'\s*[\[(]bonus track[\])]\s*$', '', value or '', flags=re.I)
    value = re.sub(r'\s+(?:&|/|\+)\s+', ' and ', value)
    return matching.normalize(value)


def _same_title(source, target):
    return bool(source and target and _title_key(source) and _title_key(source)==_title_key(target)
                and matching.title_relation(source,target)!='version difference')


COPY_CHECKS=('unassigned','missing_source','protected','audio','slot','tags','credit','duration',
             'relative_timing','historical_slot','identifiers','version','assignment')


def _copy_diagnostics(jobs,sources,slot,tracks,release,focus):
    if not slot:
        return [dict(job=j,check='unassigned') for j in sorted(jobs)]
    track=tracks[slot['track_id']]
    rec=track['recording']
    result=[]
    for job in sorted(jobs):
        row=sources.get(job) or {}
        duration=row.get('duration')
        delta=abs(duration-track['length']) if duration and track.get('length') else None
        relative=abs(duration-focus['duration']) if duration and focus.get('duration') else None
        if not row or row.get('opposition_only'):
            check='missing_source'
        elif row.get('vote_history')=='protected' or row.get('dependent_placement') and not row.get('independent_raw'):
            check='protected'
        elif not row.get('acoustic_complete') or row.get('acoustic_ids')!=[rec['id']]:
            check='audio'
        elif row.get('tag_position')!=str(slot['track']) or (row.get('disc') or '1')!=str(slot['disc']):
            check='slot'
        elif row.get('vote_history')=='committed' and row.get('committed_slot')!=[release['id'],rec['id'],track['id']]:
            check='historical_slot'
        elif delta is None or delta>1000:
            check='duration'
        elif delta>500 and relative is not None and relative>250:
            check='relative_timing'
        elif row.get('ambiguous') or row.get('tag_conflict') or row.get('conflicting_totals') or not _same_title(row.get('tag_title'),track.get('title')) or row.get('tag_album')!=matching.discovery_text(release.get('title')):
            check='tags'
        elif not matching.credit_matches(track.get('artist-credit'),row.get('tag_artist')):
            check='credit'
        elif identifiers.peer_conflicts(row,release,track) or any(v!='match' for v in identifiers.compare(
                row['codes'],release,rec).values()):
            check='identifiers'
        elif matching.version_conflict({'edition_version':row.get('version_tags',[])},track.get('title') or '',rec['title']):
            check='version'
        else:
            check='assignment'
        result.append(dict(job=job,check=check,delta_ms=delta,relative_ms=relative))
    return result


def observe(report, rows, release):
    """Capture independent positions before display truncation and ranking."""
    if not rows or report.get('incomplete'):
        return
    sources = {row['job']:row for row in rows}
    focus = rows[0]
    tracks = {t['id']:t for d in release['media'] for t in d['tracks']}
    claims = track_assignment.slot_claims(rows,release)
    peers, offsets, shifted = {}, {}, set()
    run = report.get('numbering_run') or {}
    hits = set(focus.get('acoustic_ids',[]))
    for slot in report['positions']:
        row = sources[slot['job']]
        length = tracks[slot['track_id']].get('length')
        if (not length or not row.get('duration') or row.get('ambiguous')
                or abs(length-row['duration'])>2000):
            continue
        if row is not focus:
            shifted_slot = bool(run and run['disc']==slot['disc'] and run['start']<=slot['track']<=run['end']
                and row.get('tag_position')==str(slot['track']+run['first']-run['start']))
            if (row.get('vote_history') not in ('fresh','confirmed','raw')
                    or row.get('acoustic_complete') is not True
                    or row.get('acoustic_ids') != [slot['recording_id']]
                    or 'title' not in slot['reasons'] and not _same_title(
                        row.get('tag_title'),tracks[slot['track_id']].get('title'))
                    or not ('position' in slot['reasons'] or shifted_slot)
                    or slot.get('advisory_local')):
                continue
            # One recording and one assigned slot each contribute at most once.
            if slot['recording_id'] in peers:
                continue
            peers[slot['recording_id']] = row['job']
            if shifted_slot:
                shifted.add(row['job'])
        offsets[row['job']] = abs(length-row['duration'])
    occupied, repeated, copies = [], [], []
    assigned = {(str(v['disc']),str(v['track'])):v for v in report['positions']}
    # Include a solver occupant even without a source number. A separate
    # numbered claimant cannot silently displace it.
    for key, slot in assigned.items():
        claims[key].add(slot['job'])
    copy_counts = {}
    committed_copies = []
    collisions = []
    disputed = set()
    sizes = {str(d['position']):str(len(d['tracks'])) for d in release['media']}
    for (disc,number),jobs in claims.items():
        if not all(isinstance(v,str) and len(v)<=9 and v.isascii() and v.isdecimal() and int(v)>0
                   for v in (disc,number)):
            # An unlocatable claim cannot clear a contested position.
            report['incomplete'] = True
            return
        others = jobs - {focus['job']} - shifted
        if not others:
            continue
        # Repeated encodings may share a numbered position only when every
        # claimant independently points to the same audio and position.
        slot = assigned.get((disc,number))
        owner = sources.get(slot['job']) if slot else None
        # Only explain the focus collision. A saved decision cannot supply
        # a missing vote or clear a dispute elsewhere on the release.
        replay = bool(owner and focus['job'] in jobs and len(jobs)>1
            and any(sources.get(j,{}).get('vote_history')=='committed'
                    and not sources[j].get('tag_release') for j in jobs)
            and _committed_copy([sources.get(j) for j in jobs],release,tracks[slot['track_id']],tracks))
        same = (len(jobs)>1 and owner and owner['job'] in jobs and
                owner.get('acoustic_ids')==[slot['recording_id']] and
                all(_copy(owner,sources.get(j),disc,number,focus,replay=replay) and
                    sources[j].get('tag_total','') in ('',sizes[disc]) and
                    sources[j].get('disc_total','') in ('',str(len(sizes))) and
                    all(status=='match' for status in identifiers.compare(
                        sources[j]['codes'],release,tracks[slot['track_id']]['recording']).values()) and
                    not identifiers.peer_conflicts(sources[j],release,tracks[slot['track_id']])
                    and not matching.version_conflict({'edition_version':sources[j].get('version_tags',[])},
                        tracks[slot['track_id']].get('title') or '',tracks[slot['track_id']]['recording']['title'])
                    for j in jobs))
        if len(jobs)>1:
            collisions.append(dict(disc=int(disc), position=int(number), jobs=sorted(jobs),
                kind='copies' if same else 'disputed',
                claimants=[] if same else _copy_diagnostics(jobs,sources,slot,tracks,release,focus)))
        if same and focus['job'] in jobs:
            if replay:
                committed_copies.append(slot['track_id'])
            copies.append(slot['track_id'])
            copy_counts[slot['track_id']] = len(jobs)
        else:
            occupied.append([int(disc),int(number)])
            if len(jobs)>1 and not same:
                repeated.append([int(disc),int(number)])
                disputed.update(jobs)
    if disputed:
        peers = {rid:job for rid,job in peers.items() if job not in disputed}
        shifted.difference_update(disputed)
        for job in disputed:
            offsets.pop(job,None)
    # The ordinary edition comparison omits releases without a focus
    # assignment. A duplicate can lose the solve to another copy.
    layout = sorted((d['position'], t['position'], t.get('number'), t['recording']['id'])
                    for d in release['media'] for t in d['tracks'])
    acoustic_slots = defaultdict(list)
    wanted = identifiers.claimed(focus.get('codes') or {},'isrc')
    for medium in release['media']:
        for track in medium['tracks']:
            rid = track['recording']['id']
            if rid in hits:
                length = track.get('length')
                acoustic_slots[rid].append(dict(disc=medium['position'],position=track['position'],
                    isrc=identifiers.recording_codes(wanted,track['recording'].get('isrcs',[])),
                    recording_ms=track['recording'].get('length'),
                    track=track['id'], delta=abs(length-focus['duration']) if length and focus.get('duration') else None))
    # Retain measured, independently numbered positions for bonus-edition
    # comparisons. The album fence revalidates these same witnesses.
    numbered = [s['track'] for s in report['positions']
                if peers.get(s['recording_id'])==s['job'] and s['disc']==1
                and sources[s['job']].get('tag_position')==str(s['track'])
                and not sources[s['job']].get('conflicting_totals')]
    report['best_match_inputs'] = dict(numbered=sorted(set(numbered)),acoustic_slots=dict(acoustic_slots),
        layout=digest(layout) if all(item[2] for item in layout) else '',
        # For expanded releases the ordinary comparison can lack a reference
        # because both editions disagree with the tagged total. Bind the full
        # ordered roster separately from the printed track labels.
        ordinal_roster=digest([release.get('title'),release.get('artist-credit'),
            sorted((d['position'],t['position'],t['recording']['id'],t.get('title'),
                    t.get('artist-credit'),t.get('length')) for d in release['media'] for t in d['tracks'])])
            if all(item[2] for item in layout) else '',
        collision_evidence=sorted(collisions,key=lambda x:(x['disc'],x['position'])),
        committed_copies=committed_copies, copy_counts=copy_counts, peers=peers, occupied=sorted(occupied),
        offsets=sum(offsets.values()), measured=len(offsets), tracks=len(tracks), repeated=sorted(repeated),
        shifted=sorted(shifted), copies=sorted(copies), release_hits=sorted(hits & {t['recording']['id'] for t in tracks.values()}))

    # A track label may vary on a pressing with identical recorded music.
    # Keep version wording and ordinal positions even when printed numbers differ.
    if (len(release['media'])==1 and focus.get('tag_total')==str(len(tracks))
            and all(t.get('title') and t.get('number') for t in tracks.values())):
        report['best_match_inputs']['sequence_versions']=digest(sorted(
            (t['position'],t['recording']['id'],matching.versions(t['title'])) for t in tracks.values()))
    outage_match.observe(report,rows,release,tracks)
    album_support.observe(report,rows,release)
    album_support.remaster(report,rows,release)


def _committed_copy(rows, release, track, tracks):
    rec=track['recording']
    if (not track.get('length') or not track.get('title') or not release.get('title')
            or sum(t['recording']['id']==rec['id'] for t in tracks.values())!=1):
        return False
    durations=[row.get('duration') for row in rows if row]
    if len(durations)!=len(rows) or not durations or not all(type(t) is int and t>0 for t in durations):
        return False
    # Encoders can agree closely with each other while the release lists
    # rounded seconds. Only an independently committed, exact slot can anchor
    # the wider window. Compare the whole set to prevent cumulative drift.
    expected=[release['id'],rec['id'],track['id']]
    anchored=any(row.get('vote_history')=='committed' and row.get('committed_slot')==expected for row in rows)
    close=max(durations)-min(durations)<=250
    limit=1000 if anchored and close else 500
    for row in rows:
        if (not row or not row.get('acoustic_binding') or row.get('opposition_only')
                or row.get('vote_history')=='protected' or row.get('dependent_placement')
                or abs(row['duration']-track['length'])>limit
                or row.get('confirmed') and row['confirmed']!=expected
                or row.get('tag_album')!=matching.discovery_text(release['title'])
                or not _same_title(row.get('tag_title'),track['title'])
                or not row.get('tag_artist') or not matching.credit_matches(track.get('artist-credit'),row['tag_artist'])
                or row.get('vote_history')=='committed' and row.get('committed_slot')!=expected):
            return False
    return True


def _copy(focus, other, disc, number, current, *, replay=False):
    if not other or other.get('ambiguous') or other.get('tag_conflict') or other.get('conflicting_totals'):
        return False
    if (other is not current and other.get('vote_history') not in ('fresh','confirmed','raw')
            and not (replay and other.get('vote_history')=='committed')):
        # A committed claimant can explain its own collision, never supply a
        # peer vote. observe() also checks all claims against this exact slot.
        code = current.get('codes',{}).get('isrc')
        if (other.get('vote_history')!='committed' or other.get('dependent_placement')
                or not other.get('track') or not other.get('tag_release')
                or other['tag_release']!=other.get('release')
                or not code or other.get('codes',{}).get('isrc')!=code
                or not current.get('duration') or not other.get('duration')
                or abs(current['duration']-other['duration'])>500):
            return False
    return bool(focus.get('acoustic_complete') and other.get('acoustic_complete')
        and len(focus.get('acoustic_ids',[]))==1 and focus['acoustic_ids']==other.get('acoustic_ids')
        and focus.get('tag_position')==other.get('tag_position')==number
        and other.get('tag_album') and other.get('tag_album')==focus.get('tag_album')
        and (not other.get('tag_recording') or
             other['tag_recording'].lower()==other['acoustic_ids'][0])
        and not any(strength>=3 and rid!=other['acoustic_ids'][0]
                    for rid,strength in other.get('recordings',{}).items())
        and other.get('tag_artist') and matching.compare_tag('artist',focus.get('tag_artist'),other['tag_artist']) is True
        and (not other.get('codes',{}).get('invalid') or
            _bad_number_only(other['codes']) and other.get('tag_release') and other.get('track')
            and other.get('tag_recording') and other['codes'].get('isrc')
            and other['codes']['isrc']==focus.get('codes',{}).get('isrc'))
        and not any(identifiers.claimed(focus['codes'],key) and identifiers.claimed(other['codes'],key)
                    and identifiers.claimed(focus['codes'],key)!=identifiers.claimed(other['codes'],key)
                    for key in ('isrc','barcode','catalognumber'))
        and (focus.get('disc') or '1')==(other.get('disc') or '1')==disc
        and focus.get('duration') and other.get('duration')
        and abs(focus['duration']-other['duration'])<=2000
        and focus.get('tag_title') and matching.title_relation(focus['tag_title'],other.get('tag_title') or '')=='same'
        and all(not focus.get(k) or not other.get(k) or focus[k]==other[k] for k in ('track','release','tag_recording')))


def _catalog(releases, tracks):
    """Batched, independent placement preference. Inferred links cannot vote."""
    by_edition, by_track = defaultdict(set), defaultdict(set)
    for kind,keys,groups in [('edition',releases,by_edition),('track',tracks,by_track)]:
        for key,pk in ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,
                external_id__in=keys,entity_id__isnull=False).values_list('external_id','entity_id'):
            groups[key].add(pk)
    from .configuration import effective
    from .placement_proof import independent_locations, uncontested
    config = effective()
    roots = Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH']) | Q(
        role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'])
    locations = Location.objects.filter(roots,present=True,
        asset__isnull=False,track__edition_id__in={pk for ids in by_edition.values() for pk in ids})
    present = independent_locations(locations)
    editions = set(present.values_list('track__edition_id',flat=True).distinct())
    established = set(present.filter(track_id__in={pk for ids in by_track.values() for pk in ids})
                      .values_list('track_id',flat=True).distinct())
    # Only resolve the final organizational tie among viable placements.
    # Count distinct recordings, never files, and bind just the preference
    # so a new track that leaves the same leader does not invalidate the job.
    preferred = ''
    if len(releases)>1:
        counts = dict(uncontested(locations.filter(managed=True)).values('track__edition_id')
            .annotate(total=Count('track__recording_id',distinct=True))
            .values_list('track__edition_id','total'))
        ranked = sorted(((counts.get(next(iter(ids)),0),rid) for rid,ids in by_edition.items()
                         if len(ids)==1), reverse=True)
        if ranked and ranked[0][0]>=3 and (len(ranked)==1 or ranked[0][0]>ranked[1][0]):
            preferred = ranked[0][1]
    return dict(organized=preferred, editions=sorted(r for r,ids in by_edition.items() if len(ids)==1 and ids & editions),
                tracks=sorted(t for t,ids in by_track.items() if len(ids)==1 and ids & established))


def _direct(o):
    return all(o.get(k) for k in ('recording_match','edition_match','placement_match'))


def _bad_number_only(claims):
    return (claims.get('invalid')==['catalognumber'] and not claims.get('multiple')
            and not identifiers.claimed(claims,'catalognumber'))


def _short_slot(o, data, report, policy):
    """A short introduction cannot produce an AcoustID result. Require a complete tagged slot."""
    tags = data['tags']
    duration = (data.get('technical') or {}).get('duration_ms')
    codes = o.get('identifiers',{})
    claims = identifiers.claims(tags)
    if (policy.get('IDENTIFY_MUSICBRAINZ')!='standard' or not _direct(o)
            or (data.get('acoustid') or {}).get('status')!='too_short'
            or (data.get('acoustid') or {}).get('matches')!=[]
            or type(duration) is not int or not 0<duration<30000
            or not _bad_number_only(claims) or not claims.get('isrc')
            or o.get('mismatches') or not o.get('eligible') or o.get('filename_conflicts')
            or tags.get('edition_version') or o.get('title_relation')!='same'
            or not o.get('joint_assignment') or o.get('assignment_tied')
            or report.get('focus')!=o.get('track_id') or report.get('margin',0)<=0
            or report.get('tied') or report.get('tied_rows') or report.get('order_breaks')
            or report.get('coverage',0)<75 or len(_peer_data(report,o))<3
            or not {'title','artist','album','albumartist','tracknumber','discnumber','date'}<=set(o.get('matched_fields',()))
            or not o.get('source_track_total') or o['source_track_total']!=o.get('track_count')
            or not o.get('source_disc_total') or o['source_disc_total']!=o.get('disc_count')
            or not all(codes.get(k)=='match' for k in ('isrc','label','musicbrainz_artistid',
                'musicbrainz_albumartistid','musicbrainz_releasegroupid'))
            or any(v!='match' for v in codes.values())):
        return False
    ids = {'musicbrainz_recordingid':'recording_id','musicbrainz_albumid':'release_id',
           'musicbrainz_releasetrackid':'track_id'}
    limit = min(policy.get('IDENTIFY_DURATION_MS',2000),500)
    return (all(len(tags.get(k,[]))==1 and tags[k][0].lower()==o.get(v) for k,v in ids.items())
            and all(type(o.get(k)) is int and 0<=o[k]<=limit for k in
                    ('release_track_delta_ms','provider_recording_delta_ms')))


def _ancillary_only(o, claims, tagged=False):
    # An unreadable label, catalog number or barcode supplies zero evidence.
    # Do not discard a valid value mixed with malformed values or any ISRC.
    invalid = set(claims.get('invalid', ()))
    return (outage_match.ancillary_only(claims)
            and invalid == set(o.get('invalid_identifiers') or ())
            and _direct(o) and (tagged or o.get('unique_acoustic')) and o.get('joint_assignment')
            and not o.get('mismatches') and not o.get('outside_tolerance')
            and {'title','artist','album','tracknumber'} <= set(o['matched_fields'])
            and (not claims.get('isrc') or o['identifiers'].get('isrc')=='match'))


CANDIDATE_BLOCKS = ('manual_lookup','local_track_id','review_only_tracklist',
            'tagged_slot_suggestion','sparse_suggestion','arrangement_suggestion',
            'id_conflict','recording_conflict','code_conflict','version_conflict','conflicting_tags',
            'track_isrc_conflict','ambiguous_track_mapping','calendar_conflicts','totals_conflict',
            'placement_conflict','explicit_recording_conflict','identifier_disagreement',
            'incomplete_artist_ids','catalog_block')


def _label_only(o, claims):
    codes=o.get('identifiers',{})
    return (_direct(o) and o.get('unique_acoustic')
            and codes.get('isrc')==codes.get('barcode')=='match' and codes.get('label')=='different'
            and not claims.get('multiple') and not claims.get('invalid') and not claims.get('catalognumber')
            and not o.get('mismatches') and not o.get('outside_tolerance')
            and {'album','artist','title','tracknumber','date'}<=set(o['matched_fields'])
            and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=500
            and all(v=='match' for k,v in codes.items() if k!='label'))


def _candidate_stop(o, claims, *, tagged=False, remaster=False):
    label=_label_only(o,claims)
    if (claims.get('invalid') or o.get('invalid_identifiers')) and not _ancillary_only(o,claims,tagged):
        return 'invalid_identifiers'
    for key in CANDIDATE_BLOCKS:
        if remaster and key=='calendar_conflicts' and o.get(key)==['date']:
            continue
        if label and key in ('code_conflict','identifier_disagreement'):
            continue
        if o.get(key):
            return key
    if edition_date.unresolved(o.get('date_evidence') or {}):
        return 'release_date'
    if not all(o.get(k) for k in ('recording_id','track_id','release_id','disc','position','release_group')):
        return 'missing_placement'
    if not all(o['text'].get(k) for k in ('title','artist','album','albumartist')):
        return 'missing_metadata'
    if not o['text'].get('date') and not (
            _direct(o) and (o.get('date_evidence') or {}).get('status')=='missing'
            and not o.get('mismatches') and not o.get('outside_tolerance')
            and o.get('release_track_delta_ms') is not None
            and {'title','artist','album','tracknumber'}<=set(o['matched_fields'])
            and all(o['identifiers'].get(k)=='match' for k in ('isrc','barcode'))):
        return 'missing_metadata'
    if not label and set(o.get('identifiers',{}).values()) & {'different','partial','unverified'}:
        return 'identifier_values'
    if o.get('credit_comparison',{}).get('status') in ('contradictory','partial') and not album_support.neutral_credit(o):
        return 'artist_credit'
    return 'missing_timing' if o.get('duration_delta_ms') is None else ''


def _numbered_album(o,data,peers):
    from .album_discovery import numbered_variant
    titles=data['tags'].get('album') or []
    alternate=numbered_variant(titles[0]) if len(titles)==1 else ''
    return bool(alternate and matching.normalize(alternate)==matching.normalize(o['text']['album'])
        and o.get('unique_acoustic') and o.get('joint_assignment') and len(peers)>=2
        and o.get('source_track_total') and o['source_track_total']==o.get('track_count')
        and o.get('release_track_delta_ms') in range(251)
        and {'artist','title','tracknumber','albumartist'}<=set(o['matched_fields']))


def _minor_title(o, data):
    titles = data['tags'].get('title') or []
    return (o.get('title_relation') in ('same','different') and o.get('unique_acoustic')
            and len(titles)==1 and 'title' in o['mismatches']
            and (_same_title(titles[0],o['text']['title']) or (
                o.get('title_relation')=='same' and o.get('release_track_delta_ms') in range(251)
                and matching.discovery_text(titles[0])==matching.discovery_text(o['text']['title'])
                and matching.versions(titles[0])==matching.versions(o['text']['title']))))


def _version(o, data):
    if o.get('title_relation')=='same' or _minor_title(o,data):
        return True
    # A recording display credit may differ from the explicitly tagged track.
    # Never drop a changed mix name, performance, edit or other version.
    v = o.get('version_evidence',{})
    return bool(_direct(o) and o.get('version_sources')==['recording']
        and 'title' in o['matched_fields'] and (
            o.get('structured_version_proof') or o.get('remix_relation') in (
                'alias','remix hyphen','remixer word order','spelling','expanded credit',
                'expanded initials','initials and terminology')
            or v.get('provider_relation')=='same descriptor'))


def competition(summary):
    linked = summary.get('acoustic_comparison') or {}
    return linked if linked.get('competition_version') else summary.get('recording_competition') or {}


def _separate_slots(o, row, slots, recording_ms):
    # Every occurrence must be distinguishable in both independent timing
    # observations. A recording appearing twice cannot hide a close match.
    # Advisory recording lookups do not compare nested release metadata.
    # Require independent code separation and reject conflicting lengths.
    return bool(slots and recording_ms and _direct(o) and row.get('isrc')=='Disjoint'
        and row.get('delta',0)>=5000 and all(
            s['track']!=o['track_id'] and (s['disc'],s['position'])!=(o['disc'],o['position'])
            and s.get('isrc')=='Disjoint' and s.get('recording_ms') in (None,0,recording_ms)
            and (s.get('delta') or 0)>=5000 for s in slots))


def _missing_outside(o, proof, observed, selected, peers):
    """Allow one untimed nonmember. Every on-release rival still needs both clocks."""
    target = o['recording_id']
    expected = set(proof.get('expected',[]))
    statuses = proof.get('detail_status',{})
    missing = [mid for mid,v in statuses.items() if v=='missing_duration']
    trial = proof.get('conditional_assignment',{})
    ids = o['identifiers']
    slots = proof.get('slots',{})
    if (len(missing)!=1 or missing[0]==target or proof.get('purpose')!='placement'
            or not proof.get('cache_inputs') or not o.get('isrc_set_match') or not _direct(o)
            or not all(ids.get(k)=='match' for k in ('isrc','barcode','label','musicbrainz_releasegroupid',
                       'musicbrainz_artistid','musicbrainz_albumartistid'))
            or o.get('mismatches') or o.get('title_relation')!='same' or o.get('slot_check')!='unopposed'
            or not o.get('track_count') or o.get('source_track_total')!=o['track_count']
            or selected.get('delta',1001)>250 or o.get('release_track_delta_ms') is None
            or o['release_track_delta_ms']>1000 or len(peers)<2
            or trial.get('status')!='consistent' or trial.get('independent',0)<3
            or trial.get('matched')!=trial.get('independent') or trial.get('margin',0)<=0
            or len(slots.get(target,[]))!=1 or missing[0] in slots
            or missing[0] in observed.get('release_hits',[]) or set(statuses)!=expected
            or set(proof.get('rows',{}))!=expected-set(missing)
            or any(statuses[r]!='complete' for r in proof['rows'])
            or any(proof.get('duration_observations',{}).get(mid,{}).get('release_agreement') is not True for mid in slots)):
        return False
    other = proof.get('untimed_metadata',{}).get(missing[0],{})
    return (other.get('isrc') in ('Missing','Disjoint') and other.get('title') not in (None,'','Withheld')
            and other.get('artist') not in (None,'','Withheld')
            and not proof.get('variants',{}).get(missing[0],{}).get('related'))


AUDIO_CHECKS = ('passed', 'outside_tolerance', 'support_or_rank', 'comparison_scope', 'target_duration_conflict', 'incomplete_or_unsupported', 'uncoded_rival', 'album_rival', 'target_metadata', 'same_release_rival', 'rival_metadata', 'close_rival', 'release_timing')


def _audio(o, data, summary, hits, peers, policy, observed, trace=None, support=''):
    def stop(reason, rid=None):
        if trace is not None:
            trace['audio_check']=reason
            if rid:
                detail=proof.get('rows',{}).get(rid,{})
                occurrences=slots.get(rid,[])
                measured=[v['delta'] for v in occurrences if type(v.get('delta')) is int]
                trace.update(blocking_rival=rid,rival_delta_ms=detail.get('delta'),
                             rival_slots=len(occurrences),timed_slots=len(measured),
                             nearest_slot_ms=min(measured,default=None),
                             rival_isrc=detail.get('isrc'))
        return ""
    target = o['recording_id']
    codes = o['identifiers']
    delta = o['duration_delta_ms']
    direct = _direct(o)
    full = direct and codes.get('isrc')=='match' and any(
        codes.get(k)=='match' for k in ('barcode','Disc ID','Sector table','catalognumber'))
    limit = min(2000,policy.get('IDENTIFY_DURATION_MS',2000))
    if trace is not None:
        trace.update(acoustic_hits=len(hits),duration_limit_ms=limit,
                     audio_check='passed',release_delta_ms=o.get('release_track_delta_ms'))
    if delta>limit:
        if (direct and limit==2000 and delta<=2500 and not o.get('mismatches')
                and o.get('release_track_delta_ms')==delta and o.get('title_relation')=='same'
                and o.get('source_track_total')==o.get('track_count') and o.get('track_count')
                and {'title','album','artist','tracknumber'}<=set(o['matched_fields'])
                and codes.get('barcode')=='match' and not hits.keys()-{target}
                and (set(hits)=={target} and hits[target]>=.95 and codes.get('isrc')=='match'
                     or not hits and len(peers)>=2 and codes.get('label')==codes.get('catalognumber')=='match')):
            if trace is not None:
                trace['extended_timing']=True
            return 'Exact recording, release, track and barcode evidence support a timing difference within 2.5 seconds.'
        if not (full and limit==2000 and delta<=2500 and len(peers)>=2
                and data.get('technical',{}).get('format_family')=='mp3'
                and o.get('release_track_delta_ms')==delta and o.get('source_track_total')
                and 'tracknumber' in o['matched_fields'] and not hits.keys()-{target}):
            return stop('outside_tolerance')
        return 'Exact recording, release and track identifiers, album codes and independent tracks support the small MP3 timing difference.'
    if set(hits)=={target} and o.get('unique_acoustic'):
        return 'One acoustic recording agrees with the release track and timing.'
    catalog_bound = all(codes.get(k)=='match' for k in (
        'label','catalognumber','musicbrainz_releasegroupid','musicbrainz_artistid','musicbrainz_albumartistid'))
    no_code = (direct and not data['tags'].get('isrc') and not o['mismatches'] and o.get('joint_assignment')
               and (len(peers)>=3 and all(codes.get(k)=='match' for k in ('barcode','catalognumber'))
                    or catalog_bound and delta<=250 and o.get('release_track_delta_ms')==delta
                    and o.get('source_track_total')==o.get('track_count') and o.get('track_count')
                    and {'album','artist','title','tracknumber','date'}<=set(o['matched_fields'])))
    flanked = (support=='score' and len(peers)>=3 and observed.get('album_support',{}).get('flanked')
               and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=250)
    album = (not direct and codes.get('isrc')=='match' and (len(peers)>=4 or flanked)
             and o.get('joint_assignment') and not o.get('outside_tolerance')
             and {'album','artist','tracknumber'}<=set(o['matched_fields'])
             and (support=='score' and set(o['mismatches'])<={'albumartist','title'}
                  or 'title' in o['matched_fields'] and set(o['mismatches'])<={'albumartist'}
                  and o.get('title_relation')=='same'))
    if not (full or no_code or album) and match_support.shared_slot(o,competition(summary),hits,observed,trace):
        trace['shared_slot']=True
        return 'Shared audio. The album, track count, year, title, credit and measured release position agree.'
    if not (full or no_code or album) or target not in hits or hits[target]<.95 or hits[target]<max(hits.values()):
        return stop('support_or_rank')
    # Complete release membership is stronger than the count of fingerprint
    # hits. A rival on the selected edition needs a separate exclusion proof.
    proof = competition(summary)
    linked = proof.get('purpose')=='placement'
    if (not proof.get('competition_version') or recording_conflict(proof)
            or proof.get('catalog_conflict') or proof.get('exact_catalog')=='conflicts'
            or set(proof.get('expected',[]))!=set(hits)
            or proof.get('target')!=target and not (album and not proof.get('target'))
            or linked and (proof.get('release')!=o['release_id'] or proof.get('track')!=o['track_id'])
            or o.get('isrc_set_match') and not linked
            or any(proof.get(k) for k in ('delayed','cache_unbound','over_budget'))):
        return stop('comparison_scope')
    selected = proof.get('rows',{}).get(target,{})
    # The recording's duration can differ from its release track. Two
    # observations of the recording itself must agree when both are known.
    timings = proof.get('duration_observations',{})
    recorded = timings.get(target,{}).get('recording_ms')
    slots = observed.get('acoustic_slots',{})
    if recorded and any(s.get('recording_ms') not in (None,0,recorded) for s in slots.get(target,[])):
        return stop('target_duration_conflict')
    from .recording_competition import complete
    if no_code or album:
        selected_codes=('Exact',)
        if support=='score' and len(data['tags'].get('isrc') or [])==1:
            selected_codes+=('Overlapping',)
        score_credit = support=='score' and album_support.score_credit(observed,selected)
        sequence = (score_credit and match_support.score_sequence(o,observed,hits,selected,peers))
        if (not complete(proof) or (o.get('release_track_delta_ms') is None or delta>1000)
                or observed.get('release_hits')!=[target]
                or not (selected.get('artist_match') or score_credit)
                or selected.get('title_match')!='same' and not (support=='score' and album_support.score_title(data,selected))
                or selected['delta']>limit and not (sequence and limit==2000)
                or selected['isrc'] not in (('Missing','Unclaimed') if no_code else selected_codes)):
            return stop('incomplete_or_unsupported')
        if flanked and trace is not None:
            trace['score_sequence']=True
        if score_credit and not selected.get('artist_match') and trace is not None:
            trace['structured_score_credit']=True
        for rid in sorted(hits.keys()-{target}):
            rival = proof['rows'][rid]
            if no_code:
                # The original release is explicit. A same-title, unclaimed
                # fingerprint on another release cannot displace a fully pinned
                # slot with the exact catalog number, credit and timed album.
                if (catalog_bound and len(peers)>=4 and delta<=100 and selected['delta']<=100
                        and o.get('release_track_delta_ms')==delta and o.get('provider_recording_delta_ms')==delta
                        and o.get('source_track_total')==o.get('track_count') and o.get('track_count')
                        and {'title','artist','album','albumartist','date','tracknumber','discnumber'}<=set(o['matched_fields'])
                        and not o.get('assignment_tied') and o.get('assignment_margin',0)>0
                        and len(slots.get(target,[]))==1 and slots[target][0]['track']==o['track_id']
                        and not slots.get(rid) and not proof.get('slots',{}).get(rid)
                        and rival['isrc']=='Unclaimed' and rival.get('artist_match') and rival.get('title_match')=='same'
                        and not proof.get('variants',{}).get(rid,{}).get('related')):
                    if trace is not None:
                        trace['exact_album_slot']=True
                    continue
                if rival['isrc'] not in ('Missing','Unclaimed') or rival['delta']<max(5000,limit+1000):
                    return stop('uncoded_rival', rid)
            elif (sequence and rival['isrc']=='Missing' and not slots.get(rid)
                  and rival.get('title') not in (None,'','Withheld') and rival.get('credit_signature')
                  and rival['credit_signature']!=selected['credit_signature']
                  and rival.get('title_match') in ('same','version difference')
                  and not proof.get('variants',{}).get(rid,{}).get('related')):
                if trace is not None:
                    trace['score_release_timing']=True
            elif (score_credit and flanked and len(peers)>=4 and delta<=100
                  and rival['isrc']=='Missing' and rival['title_match']=='different'
                  and rival.get('title') not in ('','Withheld',None) and not rival.get('artist_match')
                  and selected.get('credit_signature') and rival.get('credit_signature')
                  and selected['credit_signature']!=rival['credit_signature']
                  and not slots.get(rid) and len(slots.get(target,[]))==1
                  and slots[target][0]['isrc'] in selected_codes):
                if trace is not None:
                    trace['score_sequence']=True
            elif (score_credit and len(peers)>=6 and delta<=250
                  and rival['isrc']=='Missing' and rival['title_match']=='different'
                  and rival.get('title') not in ('','Withheld',None)
                  and rival['delta']>=max(2000,limit+500,selected['delta']+1000)
                  and len(slots.get(target,[]))==1
                  and slots[target][0]['isrc'] in selected_codes):
                # The code is unknown. Both the title and timing must
                # independently exclude this non-member of the album.
                if trace is not None:
                    trace['album_rival_excluded']=True
            elif rival['isrc']!='Disjoint' and not (
                    rival['isrc']=='Missing' and rival['delta']>=max(limit+1000,selected['delta']+2000)):
                return stop('album_rival', rid)
        if no_code and trace and trace.get('exact_album_slot'):
            return 'Exact track, release and catalog identifiers with independent album tracks distinguish the sole matching slot.'
        return ('No source ISRC. Exact identifiers, catalog evidence and timing exclude distant alternatives.'
                if no_code else 'Matching ISRC, recording details and independent tracks exclude competing recordings.')
    if (selected.get('isrc')!='Exact' or not selected.get('artist_match')
            or proof.get('detail_status',{}).get(target)!='complete'
            or selected.get('title_match')!='same' and not o.get('remix_relation')):
        return stop('target_metadata')
    same_release = set(observed.get('release_hits',[])) - {target}
    pinned = full and match_support.explicit_slot(o,proof,observed,selected,
        trace and trace.get('established_edition'))
    untimed = pinned or _missing_outside(o,proof,observed,selected,peers)
    if pinned and trace is not None:
        trace['retained_exact_slot']=True
    if untimed and trace is not None:
        trace['untimed_nonmember']=True
    for rid in sorted(hits.keys()-{target}):
        detail = proof.get('detail_status',{}).get(rid)
        row = proof.get('rows',{}).get(rid) or proof.get('untimed_metadata',{}).get(rid) or {}
        if rid in same_release or proof.get('slots',{}).get(rid):
            if (detail!='complete' or not (proof.get('complete') or untimed) or not _separate_slots(
                    o,row,slots.get(rid),timings.get(rid,{}).get('recording_ms'))):
                return stop('same_release_rival', rid)
        # A reused ISRC is not a unique recording identifier. Require
        # exact embedded IDs, a unique occurrence in the full release,
        # two close timing measurements and an independently timed rival.
        if (row.get('isrc')=='Exact' and full and proof.get('claim_scope')=='single'
                and complete(proof) and proof.get('complete') and not o.get('isrc_set_match')
                and observed.get('release_hits')==[target] and not proof.get('slots',{}).get(rid)
                and len(slots.get(target,[]))==1 and slots[target][0]['track']==o['track_id']
                and slots[target][0]['isrc']=='Exact'
                and codes.get('barcode')==codes.get('musicbrainz_releasegroupid')=='match'
                and not o['mismatches'] and o.get('source_track_total')==o.get('track_count')
                and o.get('track_count') and {'title','artist','album','tracknumber'}<=set(o['matched_fields'])
                and o.get('title_relation')==selected.get('title_match')=='same'
                and o.get('release_track_delta_ms')==delta and max(delta,selected['delta'])<=250
                and row['delta']>=10000 and row.get('duration_source')=='recording_detail'):
            if trace is not None:
                trace['reused_isrc']=True
            continue
        if (detail not in ('complete','missing_duration')
                or row.get('isrc') not in ('Missing','Disjoint')):
            return stop('rival_metadata', rid)
        if (row.get('isrc')=='Missing' and detail=='complete' and row.get('delta',0)<=delta+250
                and row.get('artist_match') and row.get('title_match')=='same'):
            # A missing ISRC on a different release is not a positive
            # link to this slot. Require independent, exact release codes.
            if not (untimed and not proof.get('variants',{}).get(rid,{}).get('related')) and not (
                    full and complete(proof) and proof.get('complete')
                    and observed.get('release_hits')==[target] and not slots.get(rid)
                    and codes.get('barcode')=='match' and not o.get('mismatches')
                    and codes.get('musicbrainz_releasegroupid')=='match'
                    and 'tracknumber' in o['matched_fields'] and selected['delta']<=limit
                    and o.get('release_track_delta_ms') is not None and delta<=1000
                    and selected['title_match']=='same' and o.get('title_relation')=='same'
                    and not o.get('isrc_set_match')):
                return stop('close_rival', rid)
            if trace is not None:
                trace['explicit_priority']=True
    if o.get('release_track_delta_ms') is None or delta>1000:
        return stop('release_timing')
    if same_release:
        return 'Matching IDs and ISRC. Rivals on this release have different ISRCs, distinct positions and timing differences of at least five seconds.'
    return 'Shared fingerprint. The explicit recording, track, release, ISRC and album codes agree and competing recordings do not occupy this release.'


def _equivalent(options, summary):
    if len(options)<=1:
        return True
    ids = {o['release_id'] for o in options}
    if len(ids)!=len(options) or len({(o['disc'],o['position'],o['release_group']) for o in options})!=1:
        return False
    comparison = summary.get('edition_comparison') or {}
    reference = comparison.get('reference')
    axes = {e['release']:e['axes'] for e in comparison.get('alternatives',[])}
    if reference in ids and ids-{reference} <= axes.keys():
        return all(all(axes[r].get(k)=='same' for k in
                       ('release_group','recording_sequence','layout')) for r in ids-{reference})
    layouts = {r['release']:r.get('best_match_inputs',{}).get('layout')
               for r in summary.get('editions',[]) if r['release'] in ids}
    return layouts.keys()==ids and all(layouts.values()) and len(set(layouts.values()))==1


def _same_roster(options, reports):
    """A printed number or medium format can differ without changing the ordered music."""
    if len(options)<2 or len({o['release_id'] for o in options})!=len(options):
        return False
    if len({(o['release_group'],o['recording_id'],o['disc'],o['position']) for o in options})!=1:
        return False
    rosters = {reports[o['release_id']].get('best_match_inputs',{}).get('ordinal_roster')
               for o in options}
    return len(rosters)==1 and all(rosters)


def _organization(options, reports, catalog):
    # Never manufacture independent evidence from previously inferred positions.
    # Only prefer the managed majority after each contender passed on its own.
    leader = catalog.get('organized')
    if (leader and any(o['release_id']==leader for o in options)
            and _same_roster(options,reports)
            and all(o.get('joint_assignment') or o.get('track_id') in
                    reports[o['release_id']]['best_match_inputs'].get('copies',[]) for o in options)):
        return dict(catalog, continuity=leader)
    return catalog


SEQUENCE_AXES = ('release_group','recording_sequence','edition_title','edition_credit','release_status',
                 'recording_titles','recording_credit','track_credit','recording_duration','track_duration')
EDITION_CHECKS = ('duplicate_edition','different_slot','missing_comparison','excluded_edition',
                  'unverified_axis','track_versions','source_evidence','timing','slot_assignment',
                  'equivalent_sequence','multiple_positions',*SEQUENCE_AXES)


def _sequence_check(options, summary, reports):
    """Only compare finalists which independently passed recording and placement checks."""
    ids={o['release_id'] for o in options}
    if len(ids)<2 or len(ids)!=len(options):
        return 'duplicate_edition'
    if len({(o['release_group'],o['recording_id'],o['disc'],o['position']) for o in options})!=1:
        return 'different_slot'
    comparison=summary.get('edition_comparison') or {}
    reference=comparison.get('reference')
    alternatives={v['release']:v for v in comparison.get('alternatives',[])}
    if reference not in ids or not ids-{reference}<=alternatives.keys():
        return 'missing_comparison'
    others=[alternatives[k] for k in sorted(ids-{reference})]
    if any(v.get('excluded') for v in others):
        return 'excluded_edition'
    for axis in SEQUENCE_AXES:
        values={v['axes'].get(axis) for v in others}
        if values!={'same'}:
            return axis if 'different' in values else 'unverified_axis'
    versions=set()
    for o in options:
        report=reports[o['release_id']]
        obs=report.get('best_match_inputs') or {}
        versions.add(obs.get('sequence_versions'))
        if (not o.get('single_medium') or not o.get('track_count')
                or o.get('source_track_total')!=o['track_count'] or o.get('mismatches')
                or o.get('title_relation')!='same'
                or not {'title','artist','album','albumartist','date','tracknumber'}<=set(o['matched_fields'])):
            return 'source_evidence'
        if (o.get('release_track_delta_ms') not in range(501)
                or o.get('provider_recording_delta_ms') not in range(501)):
            return 'timing'
        slots=obs.get('acoustic_slots',{}).get(o['recording_id'],[])
        if (not o.get('joint_assignment') or report.get('focus')!=o['track_id']
                or any(report.get(k) for k in ('incomplete','excluded_by','tied','tied_rows','collisions','order_breaks'))
                or obs.get('repeated') or obs.get('release_hits')!=[o['recording_id']]
                or len(slots)!=1 or slots[0]['track']!=o['track_id']):
            return 'slot_assignment'
    return 'equivalent_sequence' if len(versions)==1 and all(versions) else 'track_versions'


def _invariant(options, summary):
    # Only the current position can be inferred. Never merge the editions.
    reports={r['release']:r for r in summary.get('editions',[])}
    def corroborated(o):
        if o['identifiers'].get('isrc')=='match':
            return True
        report=reports.get(o['release_id'],{})
        return (not o['identifiers'].get('isrc') and len(_peer_data(report,o))>=3
                and o.get('source_track_total')==o.get('track_count') and o.get('track_count')
                and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=500
                and {'albumartist','date'}<=set(o['matched_fields']) and not report.get('tied'))
    if (len(options)<2 or len({o['release_id'] for o in options})!=len(options)
            or len({(o['recording_id'],o['release_group'],o['disc'],o['position']) for o in options})!=1
            or not all(o.get('unique_acoustic') and corroborated(o)
                and not o['mismatches'] and o.get('joint_assignment')
                and {'album','title','artist','tracknumber'}<=set(o['matched_fields'])
                and o.get('release_track_delta_ms') is not None for o in options)):
        return False
    ids = {o['release_id'] for o in options}
    comparison = summary.get('edition_comparison') or {}
    ref = comparison.get('reference')
    axes = {e['release']:e['axes'] for e in comparison.get('alternatives',[])}
    if ref not in ids and _same_roster(options,reports):
        return True
    return ref in ids and all(all(axes.get(r,{}).get(k)=='same' for k in
        ('release_group','recording_sequence','track_titles','edition_title','edition_credit'))
        for r in ids-{ref})


def _result(status,reason,recording='',choice=None):
    return dict(status=status,reason=reason,recording_id=recording,choice=choice)


def saved(data, options, config=None):
    """A read-only comparison. No provider lookup, replay authority or catalog writes."""
    from .identification_policy import snapshot
    try:
        policy = snapshot(dict(config or {},IDENTIFY_PROFILE='best_match'))
        return choose(data, options, data.get('album_context') or {}, policy)
    except (TypeError,ValueError,KeyError,AttributeError,IndexError):
        return _result('incomplete','The saved comparison lacks the evidence needed for a preview.')


def _peer_data(report, o):
    if o.get('flattened'):
        return o['flattened_peers']
    if o.get('remaster_family'):
        return report['best_match_inputs']['remaster']['peers']
    supported=album_support.peers(o,report)
    if supported:
        return supported
    observed = report.get('best_match_inputs')
    if observed is not None:
        return {rid:job for rid,job in observed['peers'].items() if rid!=o['recording_id']}
    # Historical snapshots can show assigned acoustic positions, but never use
    # them to clear a contested slot or to infer an unreported position.
    return {p['recording_id']:p['job'] for p in report.get('positions',[])
            if p.get('evidence_scope')=='unique_acoustic' and not p.get('advisory_local')
            and p.get('recording_id')!=o['recording_id']
            and {'title','position','duration'}<=set(p.get('reasons',[]))}


def _position(o, report, peers, established, fields, differences, correction, trace=None):
    direct = _direct(o)
    slot = [o['disc'],o['position']]
    obs = report.get('best_match_inputs') or {}
    copy = o['track_id'] in obs.get('copies',[])
    if o['track_id'] in obs.get('committed_copies',[]) and (
            len(peers)<2 or not o.get('unique_acoustic') or differences
            or not {'artist','album','title','tracknumber'}<=fields):
        return ''
    # One duplicate elsewhere on the release can suppress the whole solver.
    # Separate that case from a challenge to this exact slot.
    isolated = (bool(obs.get('repeated')) and slot not in obs['repeated']
        and o.get('identifiers',{}).get('isrc')=='match' and not differences
        and {'artist','title','album','tracknumber'}<=fields
        and report.get('focus')==o['track_id'] and o.get('joint_assignment')
        and report.get('margin',0)>0 and obs.get('release_hits')==[o['recording_id']]
        and len(obs.get('acoustic_slots',{}).get(o['recording_id'],[]))==1
        and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=1000)
    # Contested positions elsewhere cannot overrule a unique, measured
    # recording at an independently supported source position.
    pinned = (bool(obs) and o.get('unique_acoustic') and ('tracknumber' in fields or correction)
              and ('discnumber' in fields or o.get('single_medium'))
              and o.get('release_track_delta_ms') is not None and not o.get('outside_tolerance')
              and (direct or isolated or copy and o['identifiers'].get('isrc')=='match' or len(peers)>=2 and {'artist','album'}<=fields)
              and (copy or report.get('focus')==o['track_id'] and report.get('margin',0)>0))
    inspected=(direct and report.get('inspected_slot')==o['track_id']
               and (o.get('label_exception') or o.get('outside_tolerance'))
               and not report.get('collisions') and not report.get('tied_rows')
               and not obs.get('repeated') and not report.get('competitors'))
    if (report.get('incomplete') is not False or (report.get('excluded_by')
            and not ((o.get('flattened') or o.get('expanded_layout')) and report['excluded_by']==['track or disc total'])
            and not (o.get('label_exception') and report['excluded_by']==['label']))
            or o.get('slot_check')=='incompatible' and not inspected
            or report.get('order_breaks') or slot in obs.get('occupied',[])
            or report.get('collisions') and not report.get('isolated') and not pinned and (
                not obs or obs.get('repeated'))
            or o.get('slot_check')=='contested' and not (copy and pinned)):
        return ''
    if report.get('focus') and report['focus']!=o['track_id']:
        return ''
    if report.get('tied') and (not copy or report.get('tied_rows') or obs.get('repeated') and not pinned):
        return ''
    if o.get('remaster_family'):
        return 'Independent tagged positions share the remaster year, exact durations and album count.'
    if o.get('flattened'):
        return 'Independent tracks across the disc boundary confirm the album-wide position.'
    if album_support.kind(o,report)=='live':
        return 'Unique audio and independent live tracks confirm the tagged album position.'
    if direct:
        if (report.get('focus')!=o['track_id'] and not copy and not inspected and o.get('slot_check')!='unopposed'):
            return ''
        return 'The embedded release-track ID identifies this specific album position.'
    if copy and 'tracknumber' in fields and ('discnumber' in fields or o.get('single_medium')):
        return 'Independent encodings identify the same recording and position. They count as one track.'
    if (established and o.get('unique_acoustic') and o.get('identifiers',{}).get('isrc')=='match'
            and not differences and {'tracknumber','artist','title','album'}<=fields
            and (o.get('single_medium') or 'discnumber' in fields)
            and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=250
            and not any(report.get(k) for k in ('collisions','tied','tied_rows','competitors'))
            and not obs.get('repeated') and obs.get('release_hits')==[o['recording_id']]
            and len(obs.get('acoustic_slots',{}).get(o['recording_id'],[]))==1):
        return 'An independent catalog placement confirms the sole matching recording, ISRC and source position.'
    if (established and not differences and o.get('unique_acoustic') and len(peers)>=3
            and {'tracknumber','artist','title','album','albumartist','date'}<=fields
            and o.get('single_medium') and o.get('release_track_delta_ms') in range(101)
            and o.get('provider_recording_delta_ms') in range(251)
            and not any(report.get(k) for k in ('collisions','tied','tied_rows','competitors'))
            and not obs.get('repeated') and obs.get('release_hits')==[o['recording_id']]
            and len(obs.get('acoustic_slots',{}).get(o['recording_id'],[]))==1
            and report.get('focus') in ('',o['track_id'])):
        if trace is not None:
            trace['catalog_timing']=True
        return 'Catalog timing and three independent tracks confirm this position.'
    if not o.get('joint_assignment') or report.get('focus')!=o['track_id']:
        return ''
    run = o.get('numbering_run') or {}
    if (differences=={'tracknumber'} and run.get('count',0)>=3 and len(peers)>=2
            and len(obs.get('shifted',[]))>=2 and run.get('disc')==o['disc'] and run['start']<=o['position']<=run['end']):
        return 'At least three consecutive tracks establish the same numbering offset.'
    if 'tracknumber' in fields and ('discnumber' in fields or o.get('single_medium')):
        return 'The source position and the release tracklist agree.'
    if (len(peers)>=2 and o.get('unique_acoustic') and not report.get('tied_rows')
            and report.get('margin',0)>0 and 'tracknumber' not in o['mismatches']
            and (o.get('single_medium') or 'discnumber' in fields)):
        return 'The unique recording and other tracks identify the missing source position.'
    if (not differences and 'tracknumber' not in fields and o.get('single_medium')
            and o.get('unique_acoustic') and o.get('identifiers',{}).get('isrc')=='match'
            and o.get('release_track_delta_ms') in range(251)
            and not any(report.get(k) for k in ('tied','tied_rows','collisions','competitors'))
            and not obs.get('repeated') and {'artist','album','title','date'}<=fields
            and o.get('source_track_total')==o.get('track_count') and o.get('track_count')
            and len(obs.get('acoustic_slots',{}).get(o['recording_id'],[]))==1
            and o['position'] in (1,o['track_count']) and o['track_count']==2 and len(peers)==1):
        if trace is not None:
            trace['paired_slot']=True
        return 'The other independently matched track and an exact ISRC confirm this two-track release.'
    if established and 'tracknumber' not in o['mismatches']:
        return 'An independently retained catalog copy confirms the unique recording and slot.'
    return ''


def _rank(o, report, catalog, data):
    fields = set(o['matched_fields'])
    raw = (data['tags'].get('album') or [''])[0]
    exact_title = bool(raw and matching.normalize(raw)==matching.normalize(o['text']['album']))
    total = o.get('source_track_total')
    metrics = report.get('best_match_inputs') or {}
    # Aggregate timing over the set. A single track's offset must not cause
    # adjacent tracks from the same set to choose different pressings.
    mean = (metrics['offsets']/metrics['measured'] if metrics.get('measured',0)>=2 and metrics['measured']==metrics.get('tracks') else 2001)
    media = data['tags'].get('media') or []
    format_match = (len(media)==1 and bool(o.get('medium_format'))
                    and matching.normalize(media[0])==matching.normalize(o['medium_format']))
    peers = len(_peer_data(report,o))
    date=o['text'].get('date') if catalog.get('sequence_tie') else ''
    return (-int(_direct(o)), -int(o.get('edition_match',False)), -int(o.get('placement_match',False)),
            -int(bool(total and total==o.get('track_count'))),
            -int(bool(o.get('source_disc_total') and o['source_disc_total']==o.get('disc_count'))),
            -int(catalog.get('continuity')==o['release_id']), -int(o['release_id'] in catalog['editions']), -peers, -int('tracknumber' in fields), -int('discnumber' in fields),
            -int(exact_title), -int('albumartist' in fields),
            -int('date' in fields), -int('releasecountry' in fields), -int(format_match),
            mean, -int(catalog.get('organized')==o['release_id']), -len(date),date,o['release_id'],o['track_id'])


PREFERENCES = ('exact identifiers','embedded edition','release-track identifier','track total','disc total','same-roster album continuity','established catalog edition',
              'more independently supported recordings','track number','disc number',
              'album title','album credit','release date',
              'territory','medium format','mean track timing',
              'managed album coverage','release date precision','earliest comparable release','stable release identifier','stable track identifier')


def _preference(chosen, other, reports, catalog, data):
    first, second = (_rank(item,reports[item['release_id']],catalog,data) for item in (chosen,other))
    return next((label for label,a,b in zip(PREFERENCES,first,second) if a!=b),'equivalent placement')


def expanded(o,report,data):
    """Reconcile an original count only with proof of the longer edition."""
    if o.get('expanded_layout'):
        o=dict(o,expanded_layout=False,code_conflict=True,totals_conflict=True)
    obs=report.get('best_match_inputs') or {}
    total=o.get('source_track_total')
    if not (type(total) is int and 0<o.get('position',0)<=total<(o.get('track_count') or 0)
            and o.get('total_scope')=='track_conflict' and o.get('single_medium')
            and o.get('totals_conflict') and o.get('identifier_disagreement') is False
            and o.get('joint_assignment') and o.get('unique_acoustic')
            and {'artist','title','tracknumber'}<=set(o['matched_fields'])
            and set(o['mismatches'])<={'date','album'}
            and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=500
            and report.get('focus')==o['track_id'] and report.get('margin',0)>0
            and not any(report.get(k) for k in ('collisions','tied','tied_rows','order_breaks'))
            and len(obs.get('peers',{}))>=2 and (_direct(o) or
                any(n>total for n in obs.get('numbered',[])) and o['identifiers'].get('isrc')=='match')):
        return o
    if o['mismatches'] or o.get('title_relation')!='same':
        tags=data['tags']
        year=re.search(r'\((\d{4}) (?:digital )?remaster(?:ed)?\)$',o['text']['title'],re.I)
        base=re.sub(r'\s*\(remastered\)$','',(tags.get('album') or [''])[0],flags=re.I)
        if not (year and (o['text'].get('date') or '')[:4]==year[1]
                and matching.discovery_text(base)==matching.discovery_text(o['text']['album'])
                and matching.discovery_text((tags.get('title') or [''])[0])==matching.discovery_text(o['text']['title'])
                and o.get('version_sources',[]) in ([],['recording'])
                and (o.get('title_relation')=='same' or
                     matching.normalize(o.get('version_recording_title'))==matching.normalize(o['text']['title'][:year.start()]))
                and not matching.versions(o.get('version_recording_title') or '')
                and ('date' not in o['mismatches'] or (tags.get('date') or [''])[0][:4].isdigit()
                     and tags['date'][0][:4]<year[1])):
            return o
    return dict(o,expanded_layout=True,totals_conflict=False,code_conflict=False)


EXCEPTIONS = ('numbered_album','paired_slot','catalog_timing','adjacent_isrc','equivalent_sequence','aligned_roster','tagged_slot','tagged_sequence','score_release_timing','credit_order','shared_slot','remaster_family','retained_exact_slot','compatible_total','same_position','equivalent_numbering',
              'malformed_catalog_number','short_exact_slot','exact_album_slot','score_sequence',
              'duplicate_slot','unrelated_collision','untimed_nonmember','album_continuity',
              'adjacent_correction','extended_timing','explicit_priority','structured_score_credit',
              'album_rival_excluded','reused_isrc','expanded_layout','flattened','label_exception',
              'different_layout','malformed_ancillary','album_credit','position_offset','supported_slot')


def choose(data, options, summary, policy, *, audit=None):
    """Compare candidates independently of review order and numeric UI scores."""
    if audit is None:
        audit = {}
    gap = provider_outage.acoustic_gap(data)
    short = (data.get('acoustid') or {}).get('status')=='too_short'
    if (policy.get('IDENTIFY_PROFILE')!='best_match'
            or policy.get('IDENTIFY_MUSICBRAINZ') not in ('standard','ids')
            or not policy.get('IDENTIFY_ACOUSTID') or not isinstance(summary,dict)
            or summary.get('incomplete') is not False or not summary.get('editions')
            or any(summary.get(k) for k in ('search_gaps','context_limited','temporary_provider',
                   'provider_wait','frontier_defects','unresolved_calendar_editions','short_track_issue',
                   'invalid_recording_rows','catalog_agreement'))
            or not (short or gap) and (data.get('acoustid') or {}).get('status')!='complete'):
        return _result('incomplete','A complete, current release and acoustic comparison is required.')
    if (summary.get('conflicts') or (data.get('sections') or {}).get('conflicts')
            or (data.get('disc_evidence') or {}).get('incomplete')):
        return _result('conflict','The source or album has contradictory or incomplete evidence.')
    claims = identifiers.claims(data['tags'])
    if 'isrc' in claims['invalid'] or set(claims['multiple'])-{'isrc'}:
        return _result('conflict','Conflicting or invalid source identifiers need a decision.')
    hits = acoustid.competition(data['acoustid'],policy)['hits']
    reports = {r['release']:r for r in summary['editions']}
    original = [search_proof.candidate(o) for o in options if o.get('release_id') and not o.get('manual_lookup')]
    original = [expanded(o,reports.get(o['release_id'],{}),data) for o in original]
    original = [dict(o,label_exception=True) if _label_only(o,claims) else o for o in original]
    original = [dict(o,remaster_family=True) if album_support.remaster_family(
        o,reports.get(o['release_id'],{}),data,original) else dict(o,remaster_family=False)
        if o.get('remaster_family') else o for o in original]
    clean = []
    independent = {}
    families = defaultdict(list)
    for o in original:
        families[o.get('release_group'),o.get('disc'),o.get('position')].append(o)
        if (gap or short) and o['release_id'] in reports:
            route = outage_match.supported(o,data,reports[o['release_id']],policy,claims)
            if route and (route!='tagged_sequence' or len(reports)==1):
                independent[id(o)] = route
        if o['release_id'] not in reports:
            stop = 'missing_report'
        elif gap and id(o) not in independent:
            stop = 'corroboration'
        elif short and id(o) not in independent and not _short_slot(o,data,reports[o['release_id']],policy):
            stop = 'missing_timing'
        elif blocker := _candidate_stop(o,claims,tagged=short or id(o) in independent,remaster=o.get('remaster_family')):
            stop = blocker
        elif not o.get('remaster_family') and not o.get('expanded_layout') and not _version(o,data) and not album_support.kind(o,reports[o['release_id']]):
            stop = 'version'
        elif identifiers.unresolved(claims,o['identifiers']):
            stop = 'identifiers'
        else:
            clean.append(o)
            stop = 'title_or_artist'
        if audit is not None:
            audit[id(o)] = dict(recording=o.get('recording_id'), edition=o['release_id'],
                track=o.get('track_id'), disc=o.get('disc'), position=o.get('position'), step=stop,
                different=o.get('mismatches'), timing_ms=o.get('duration_delta_ms'),
                acoustic=o.get('acoustic_class'), direct=_direct(o))
    catalog = _catalog({o['release_id'] for o in clean},{o['track_id'] for o in clean}) if (
        clean and policy.get('IDENTIFY_CATALOG')) else dict(editions=[],tracks=[])
    records, contenders = set(), []
    for o in clean:
        report = reports[o['release_id']]
        peers = _peer_data(report,o)
        fields = set(o['matched_fields'])
        established = o['track_id'] in catalog['tracks']
        direct = _direct(o)
        trace = audit[id(o)] if audit is not None else {}
        obs = report.get('best_match_inputs') or {}
        if audit is not None:
            trace.update(peers=len(peers), established=established,
                established_edition=o['release_id'] in catalog['editions'],
                flattened=bool(o.get('flattened')), label_exception=bool(o.get('label_exception')),
                occupied=[o['disc'],o['position']] in obs.get('occupied',[]),
                copies=obs.get('copy_counts',{}).get(o['track_id'],0),
                disputed=len(obs.get('repeated',[])), shifted=len(obs.get('shifted',[])),
                assigned=report.get('focus')==o['track_id'], excluded=bool(report.get('excluded_by')),
                tied_rows=report.get('tied_rows'), slot=o.get('slot_check'))
        slot_family = families[o['release_group'],o['disc'],o['position']]
        family = match_support.compatible_family(o,slot_family,report)
        if (not family and len(hits)>1 and o.get('release_group')
                and o.get('provider_recording_delta_ms') in range(101,251)
                and all(v['release_id'] in reports and not v.get('totals_conflict')
                    and not v.get('mismatches') and v.get('release_track_delta_ms') in range(51)
                    and v.get('track_count')==o.get('source_track_total')
                    and reports[v['release_id']].get('best_match_inputs',{}).get('release_hits')==[o['recording_id']]
                    for v in slot_family) and _same_roster(slot_family,reports)):
            family=match_support.compatible_family(o,slot_family,report,aligned=True)
            if family:
                trace['aligned_roster']=True
        if family:
            trace[family]=True
        support=album_support.kind(o,report)
        if o.get('remaster_family'):
            fields.update(('title','album'))
            trace['remaster_family']=True
        if o.get('expanded_layout'):
            fields.add('album')
        if support:
            fields.update(('title','album'))
            trace['album_support']=support
        if _numbered_album(o,data,peers):
            fields.add('album')
            trace['numbered_album']=True
        if _minor_title(o,data) and (direct or len(peers)>=2):
            fields.add('title')
        if album_support.neutral_credit(o):
            fields.add('artist')
            trace['credit_order']=True
        if 'title' not in fields or 'artist' not in fields and not established:
            continue
        if id(o) in independent:
            basis = independent[id(o)]
            trace[basis] = True
            audio = ('Too short for acoustic lookup. ' if short else 'Acoustic lookup unavailable. ') + (
                'The recording, release and release-track IDs match the ISRC and both durations.'
                if basis=='tagged_slot' else 'Independent tagged tracks confirm the complete sequence, ISRC and timing.')
        elif o.get('remaster_family'):
            trace['audio_check']='passed'
            audio = ('A second release explicitly credits this remaster with the same recording ID.'
                     if match_support.remaster_audio(o,hits,competition(summary),obs) else '')
            if not audio:
                trace['audio_check']='incomplete_or_unsupported'
        elif short:
            trace['short_exact_slot']=True
            audio = 'Too short for acoustic lookup. Exact identifiers, both durations and independent album tracks agree.'
        else:
            audio = _audio(o,data,summary,hits,peers,policy,obs,trace,support)
        if not audio:
            trace['step'] = 'audio_or_timing'
            continue
        trace['step'] = 'rival_recording'
        if len(hits)>1 and (o['recording_id'] not in obs.get('release_hits',[o['recording_id']])
                or any(other['release_id']==o['release_id'] and other['recording_id'] in hits
                       and other['recording_id']!=o['recording_id']
                       and not any(s['track']==other['track_id'] for s in
                           obs.get('acoustic_slots',{}).get(other['recording_id'],[])) for other in original)):
            continue
        # Confirm the recording independently. A missing position or edition
        # may stop placement without erasing this evidence in review.
        records.add(o['recording_id'])
        trace['step'] = 'edition_support_or_policy'
        if (o.get('context_only') and not (direct or established or len(peers)>=2)
                or not direct and not established and 'album' not in fields
                or policy.get('IDENTIFY_MUSICBRAINZ')=='ids' and not o.get('edition_match')):
            continue
        if policy.get('IDENTIFY_FILENAME_REVIEW'):
            from .identification_policy import source_path_conflict
            if source_path_conflict(o,data) or o.get('filename_conflicts'):
                trace['step'] = 'filename_policy'
                continue
        trace['step'] = 'source_differences'
        differences = set(o['mismatches'])
        if o.get('remaster_family'):
            differences -= {'album','date','title'}
        if o.get('expanded_layout'):
            differences-= {'album','date'}
            trace['expanded_layout']=True
        if o.get('flattened'):
            differences-= {'discnumber','tracknumber'}
        if support:
            differences-= {'title','album'}
            if support=='score':
                differences.discard('albumartist')
        if 'title' in fields and _minor_title(o,data):
            differences.discard('title')
        if (len(peers)>=2 and {'title','artist','album'}<=fields
                and (o.get('album_credit_overlap') or o.get('album_member')
                     or len(peers)>=4 and o['identifiers'].get('isrc')=='match'
                     and data['tags'].get('albumartist')==data['tags'].get('artist')
                     and matching.normalize(o['text']['artist']).startswith(
                         matching.normalize(o['text']['albumartist'])+' ')
                     and o['text']['artist'].casefold().startswith(o['text']['albumartist'].casefold()+' & ')
                     or differences=={'albumartist'} and direct)):
            differences.discard('albumartist')
        correction = False
        if differences=={'tracknumber'} and direct and o.get('unique_acoustic'):
            source = matching.number_key((data['tags'].get('tracknumber') or [''])[0])
            correction = (source.isdecimal() and len(source)<=6 and int(source)>0
                and abs(int(source)-o['position'])==1 and len(peers)>=2
                and o.get('joint_assignment') and report.get('margin',0)>0
                and report.get('focus')==o['track_id'] and not report.get('tied')
                and 'artist' in fields and 'album' in fields
                and ('discnumber' in fields or o.get('single_medium')))
        if trace.get('numbered_album'):
            differences.discard('album')
        if trace.get('credit_order'):
            differences.discard('artist')
        if (differences=={'tracknumber'} and not direct and o.get('unique_acoustic')
                and o.get('identifiers',{}).get('isrc')=='match' and o.get('edition_match')
                and {'artist','title','album','albumartist'}<=fields and o.get('single_medium')
                and o.get('joint_assignment') and report.get('focus')==o['track_id']
                and len(peers)>=3 and report.get('margin',0)>0 and not report.get('tied')
                and not report.get('collisions') and not obs.get('repeated')
                and o.get('release_track_delta_ms') in range(251)
                and len(obs.get('acoustic_slots',{}).get(o['recording_id'],[]))==1):
            source=matching.number_key((data['tags'].get('tracknumber') or [''])[0])
            if source.isdecimal() and len(source)<=5 and int(source)>0 and abs(int(source)-o['position'])==1:
                correction=True
                trace['adjacent_isrc']=True
        if differences and not correction and not (
                differences=={'tracknumber'} and o.get('numbering_run') and not direct):
            continue
        place = _position(o,report,peers,established,fields,differences,correction,trace)
        if place and correction:
            trace['adjacent_correction'] = True
            place = ('Unique audio, the release identifier, ISRC and independent tracks resolve an adjacent position.'
                     if trace.get('adjacent_isrc') else
                     'Unique audio, exact identifiers and other tracks resolve a one-position numbering difference.')
        trace['step'] = 'position' if not place else 'corroboration'
        if not place or not (direct or established or trace.get('paired_slot') or len(peers)>=2 or
                {'album','artist','date','tracknumber'}<=fields or
                {'album','artist','tracknumber'}<=fields and o['identifiers'].get('isrc')=='match'):
            continue
        trace['step'] = 'contender'
        contenders.append((o,audio,place))
    if not clean and claims['invalid']:
        return _result('conflict','Invalid source identifiers in '+', '.join(claims['invalid']))
    if len(records)!=1:
        return _result('conflict','Compare recording versions, identifiers and timing before choosing a placement.')
    recording = next(iter(records))
    if not contenders:
        reason = 'The recording is supported. Confirm the release and track position.'
        for o in clean:
            if o['recording_id']!=recording:
                continue
            report = reports[o['release_id']]
            obs = report.get('best_match_inputs') or {}
            if [o['disc'],o['position']] in obs.get('occupied',[]) or o.get('slot_check')=='contested':
                reason = 'The recording is supported. Another file claims this position without matching duplicate evidence.'
                break
            if report.get('order_breaks') or report.get('tied') or obs.get('repeated'):
                reason = 'The recording is supported. The tracklist has competing assignments or inconsistent order.'
            elif o.get('mismatches'):
                reason = 'The recording is supported. Confirm differences in '+', '.join(o['mismatches'])+'.'
        return _result('recording',reason,recording)
    ranking = _organization([o for o,_,_ in contenders], reports, catalog)
    contenders.sort(key=lambda item:_rank(item[0],reports[item[0]['release_id']],ranking,data))
    chosen,audio,place = contenders[0]
    report = reports[chosen['release_id']]
    peers = _peer_data(report,chosen)
    rivals = [item[0] for item in contenders]
    # A complete, longer layout can defeat a shorter one with the same prefix
    # only when independently matched tracks actually occupy its extra slots.
    invariant = False
    if not _direct(chosen):
        def shorter(other):
            size,smaller = chosen.get('album_track_count'),other.get('album_track_count')
            if not (size and smaller and size>smaller and len(peers)>=size-1 and len(peers)>=2
                    and chosen['release_group']==other['release_group'] and report.get('gaps')==0):
                return False
            positions={(p['disc'],p['track']):p['recording_id'] for p in report['positions']}
            shorter=reports[other['release_id']]
            return bool(shorter.get('matched')==smaller and all(
                positions.get((p['disc'],p['track']))==p['recording_id'] for p in shorter['positions']))
        rivals = [o for o in rivals if not shorter(o)]
        invariant = not _equivalent(rivals,summary)
        if (invariant and _same_roster(rivals,reports)
                and len({reports[v['release_id']]['best_match_inputs'].get('layout') for v in rivals})>1
                and all(v.get('joint_assignment') and not v.get('mismatches')
                        and v.get('source_track_total')==v.get('track_count') and v.get('track_count')
                        and v.get('release_track_delta_ms') is not None
                        and v['release_track_delta_ms']<=500 for v in rivals)):
            audit[id(chosen)]['equivalent_numbering']=True
        elif invariant and not _invariant(rivals,summary):
            check=_sequence_check(rivals,summary,reports)
            if check!='equivalent_sequence':
                for o in rivals:
                    audit[id(o)].update(step='edition_tie',edition_check=check)
                return _result('recording','The release comparison could not establish equivalent editions.',recording)
            # Organizational preference only. Keep the source pressing inferred.
            ranking=dict(ranking,sequence_tie=True)
            finalists={id(o) for o in rivals}
            ordered=sorted((item for item in contenders if id(item[0]) in finalists),
                           key=lambda item:_rank(item[0],reports[item[0]['release_id']],ranking,data))
            rivals=[item[0] for item in ordered]
            chosen,audio,place=ordered[0]
            report=reports[chosen['release_id']]
            peers=_peer_data(report,chosen)
            audit[id(chosen)].update(equivalent_sequence=True,edition_check=check)
        # An artist or album credit omission alone may not remove a rival at
        # another unclaimed slot on an otherwise compatible edition.
        if any(o['recording_id']==recording and o['release_id']==chosen['release_id']
                and o['track_id']!=chosen['track_id'] and not set(o['mismatches'])&{'tracknumber','discnumber'}
                and not o.get('outside_tolerance') for o in clean):
            audit[id(chosen)].update(step='edition_tie',edition_check='multiple_positions')
            return _result('recording','The same recording fits more than one position.',recording)
    excluded = []
    for o in sorted(original,key=lambda x:(x['release_id'],x['track_id'])):
        if o is chosen:
            continue
        if o.get('id_conflict') or o.get('code_conflict'):
            why = 'source identifiers or totals differ'
        elif o['recording_id']!=recording:
            why = 'different recording'
        elif o in rivals:
            factor = _preference(chosen,o,reports,ranking,data)
            why = 'selected placement preferred by '+factor
            if audit is not None:
                audit[id(o)].update(step='lower_preference',preference=factor)
        elif o.get('mismatches'):
            why = 'different '+', '.join(o['mismatches'])
        else:
            why = 'weaker tracklist or position evidence'
        excluded.append(f"{o['release_id']} · {o['disc']}/{o['position']} · recording {o['recording_id']} · track {o['track_id']} · {why}")
    members = report.get('best_match_inputs',{}).get('release_hits',[])
    excluded.extend(mid+(' · different slot, ISRC and timing' if mid in members else
                         ' · competing acoustic recording outside this release')
                    for mid in sorted(hits.keys()-{recording}))
    differences = ['Source differs on '+field for field in chosen['mismatches']]
    differences.extend('Malformed '+key+' ignored after exact identifiers and corroborating evidence agreed'
                       for key in claims['invalid'])
    if audit is not None and audit[id(chosen)].get('explicit_priority'):
        differences.append('An equally close recording lacks an ISRC and does not occur on the identified release.')
    if audit is not None and audit[id(chosen)].get('structured_score_credit'):
        differences.append('Recording credits differ in order or include a choir. Independent artist IDs agree.')
    if audit is not None and audit[id(chosen)].get('album_rival_excluded'):
        differences.append('An alternative outside the album lacks an ISRC and differs in title and timing.')
    if audit is not None and audit[id(chosen)].get('reused_isrc'):
        differences.append('An alternative shares the ISRC but is absent from this release and differs by at least ten seconds.')
    if not chosen['text'].get('date'):
        differences.append('Release date unknown. The recording, release, track, barcode and ISRC agree.')
    if chosen.get('outside_tolerance'):
        differences.append(f"Timing difference of {chosen['duration_delta_ms']} ms")
    if chosen.get('title_relation')!='same' and 'title' not in chosen['mismatches']:
        differences.append('Recording wording differs from the matching release title')
    if chosen.get('filename_conflicts'):
        differences.append('Filename differs on '+', '.join(chosen['filename_conflicts']))
    inferred = not chosen.get('edition_match')
    edition = ('The embedded release ID agrees.' if not inferred else
        'Compatible releases share the same sequence and position. A stable preference selected this edition.'
        if len(rivals)>1 else 'The recording, source and compatible tracklist support this edition.')
    if chosen.get('label_exception'):
        differences.append('Label differs. Explicit identifiers, unique audio, ISRC and barcode agree.')
    if chosen.get('expanded_layout'):
        differences.append('Independent tracks and release evidence support the longer edition despite the original track count.')
    if chosen.get('flattened'):
        differences.append('Continuous numbering spans discs. The provider disc and position are preserved.')
    support=album_support.kind(chosen,report)
    if support:
        differences.append('Independent album tracks confirm the omitted live designation.' if support=='live'
                           else 'The composer and ensemble match the full track credit.')
    if invariant:
        differences.append('Layouts differ but the recording sequence, disc and track position agree.')
    if peers:
        edition += f' {len(peers)} other distinct recordings independently support the tracklist.'
    explanation = {k:chosen[k] for k in ('release_id','recording_id','track_id','disc','position')}
    explanation['copies'] = report.get('best_match_inputs',{}).get('copy_counts',{}).get(chosen['track_id'],0)
    if len(rivals)>1:
        explanation['preference'] = _preference(chosen,rivals[1],reports,ranking,data)
    trace = audit[id(chosen)]
    trace.update(malformed_catalog_number=_bad_number_only(claims),
                 malformed_ancillary=bool(claims['invalid']) and not _bad_number_only(claims),
                 different_layout=invariant, duplicate_slot=bool(explanation['copies']),
                 album_continuity=explanation.get('preference') in ('same-roster album continuity','managed album coverage'),
                 unrelated_collision=bool(report.get('best_match_inputs',{}).get('repeated'))
                    and [chosen['disc'],chosen['position']] not in report['best_match_inputs']['repeated'],
                 album_credit='albumartist' in chosen['mismatches'],
                 position_offset=bool(chosen.get('numbering_run') and 'tracknumber' in chosen['mismatches']),
                 supported_slot=bool(chosen.get('joint_assignment') and not _direct(chosen)))
    if trace.get('numbered_album'):
        differences.append('The album uses an abbreviated part or volume number. Independent positions and totals agree.')
    explanation['exceptions'] = [key for key in EXCEPTIONS if trace.get(key)]
    if trace.get('credit_order'):
        differences.append('All artist identifiers and full credit names agree with a different neutral join or order.')
    if trace.get('score_release_timing'):
        differences.append('The timed score sequence and complete ensemble credit distinguish a weaker uncoded alternative.')
    if trace.get('remaster_family'):
        differences.append('The earlier source date is compatible with an original issue. The dated remaster identifies this release.')
    if trace.get('aligned_roster'):
        differences.append('Complete editions agree on the recording sequence, measured track length and position.')
    if trace.get('compatible_total'):
        differences.append('Other editions place this recording at the same position but disagree with the source track count.')
    if trace.get('retained_exact_slot'):
        differences.append('An untimed namesake lacks a code and is absent from the established release.')
    elif trace.get('untimed_nonmember'):
        differences.append('One rival outside the release lacks a duration. Exact codes and independent tracks confirm the tagged slot.')
    if trace.get('score_sequence'):
        differences.append('Independently identified tracks on both sides confirm the score sequence.')
    if trace.get('album_continuity'):
        edition += ' Existing managed tracks favor this compatible edition.'
    if id(chosen) in independent:
        explanation['source_binding'] = _source_binding(data)
    explanation['timing_ms'] = chosen['duration_delta_ms']
    explanation['compared'] = len(original)
    explanation.update(version=1, profile='best_match', reason=audio+' '+edition+' '+place,
        inferred=inferred, recording=audio, placement=place, edition=edition, differences=differences,
        excluded=excluded, peers=sorted(peers.values()), catalog=catalog,
        catalog_releases=sorted({o['release_id'] for o in clean}),
        catalog_tracks=sorted({o['track_id'] for o in clean}))
    selected = dict(chosen, route='Best match', best_match=explanation,eligible=True)
    for name in ('automatic_block','acoustic_block'):
        if selected.get(name):
            explanation[name] = selected.pop(name)
    if audit is not None:
        audit[id(chosen)]['step'] = 'proposed'
        for other,_,_ in contenders:
            if audit[id(other)]['step']=='contender':
                audit[id(other)]['step'] = 'shorter_layout'
    return _result('placement',explanation['reason'],recording,selected)


def _source_binding(data):
    return digest([data.get(k) for k in ('sha256','technical','tags','identifiers','filename','disc_evidence','acoustid')])


def _comparison(summary):
    # file_rank is a display annotation added after selection by edition_evidence.
    reports = [{k:v for k,v in report.items() if k!='file_rank'} for report in summary['editions']]
    # The catalog comparison annotates its own result after provider ranking.
    provider = {k:v for k,v in competition(summary).items() if k!='exact_catalog'}
    return digest([reports,provider,{key:summary.get(key) for key in ('edition_comparison','conflicts',
        'incomplete','search_gaps','assignment_revision','context_limited')}])


def select(options, data, summary, config, manifests):
    """Bind every compared release, including excluded and lower-ranked editions."""
    from . import identity
    from .provider_frontier import discovery_current
    audit = {}
    result = choose(data,options,summary,config,audit=audit)
    for report in summary.get('editions',[]):
        audit_row=report.get('remaster_check')
        if audit_row and audit_row.get('check')=='positions_verified':
            target=report['best_match_inputs']['remaster']['track']
            candidate=next((v for v in options if v.get('track_id')==target
                            and v.get('release_id')==report['release']),None)
            audit_row['check']=(album_support.remaster_gate(candidate,report,data,options)
                                if candidate else 'candidate_mismatch')
    # A proposal still has to pass certificate, catalog and commit checks.
    summary['match_trace'] = dict(status=result['status'], candidates=list(audit.values()),
        recording=result.get('recording_id'), exceptions=(result.get('choice') or {}).get('best_match',{}).get('exceptions',[]))
    check=next((v['edition_check'] for v in audit.values() if v.get('edition_check')),None)
    if check:
        summary['match_trace']['edition_check']=check
    if result['status']=='recording':
        summary['supported_recording'] = dict(recording=result['recording_id'],reason=result['reason'])
    winner = result['choice']
    if not winner:
        summary['best_match_review'] = dict(status=result['status'],reason=result['reason'])
        return None
    if (not manifests or any(not r.get('best_match_inputs') for r in summary['editions'])
            or set(manifests)!={r['release'] for r in summary['editions']}
            or not discovery_current(config,summary)):
        summary['match_trace']['stop'] = 'coverage_or_discovery'
        summary['best_match_review'] = dict(status='incomplete',
            reason='Release coverage or discovery evidence changed before selection.')
        return None
    certs = identity.release_certificates(config,manifests)
    if not certs:
        summary['match_trace']['stop'] = 'release_certificates'
        summary['best_match_review'] = dict(status='incomplete',
            reason='A compared release expired or changed before selection.')
        return None
    winner['comparison_certificates'] = certs
    winner['best_match_manifests'] = dict(manifests)
    winner['best_match_comparison'] = _comparison(summary)
    summary['best_match'] = winner['best_match']
    return winner


def _consistent_recording(choice, data, policy):
    """Recheck conflicting catalog codes and aliases under the same catalog lock."""
    hits = acoustid.competition(data['acoustid'],policy)['hits']
    target = choice['recording_id']
    by_id = defaultdict(set)
    for mid,pk in ExternalIdentity.objects.filter(provider='musicbrainz',kind='recording',
            external_id__in=set(hits)|{target},entity_id__isnull=False).values_list('external_id','entity_id'):
        by_id[mid].add(pk)
    if any(len(ids)>1 for ids in by_id.values()):
        return False
    selected = by_id[target]
    rivals = {pk for rid in hits if rid!=target for pk in by_id[rid]}
    if (selected & rivals or ExternalIdentity.objects.filter(provider='musicbrainz',kind='recording',
            entity_id__in=selected).exclude(external_id=target).exists()):
        return False
    codes = identifiers.claimed(identifiers.claims(data['tags']),'isrc')
    if codes:
        for pk,values in MetadataFact.objects.filter(recording_id__in=selected|rivals,
                field='isrc',selected=True).values_list('recording_id','values'):
            status = identifiers.recording_codes(codes,values)
            if status not in (('Exact','Missing') if pk in selected else ('Disjoint','Missing')):
                return False
    return True


def block(choice, data, policy, summary):
    """The Best match exception is usable only with its full live comparison."""
    proof = choice.get('best_match') or {}
    manifests = choice.get('best_match_manifests') or {}
    remaster = 'remaster_family' in proof.get('exceptions',[]) and choice.get('remaster_family')
    short = any(r.get('release')==choice.get('release_id') and _short_slot(choice,data,r,policy)
                for r in summary.get('editions',[]))
    claims = identifiers.claims(data['tags'])
    route = next((k for k in ('tagged_slot','tagged_sequence') if k in proof.get('exceptions',[])), '')
    independent = bool(route and (route!='tagged_sequence' or len(summary.get('editions',[]))==1)
        and any(r.get('release')==choice.get('release_id')
                and outage_match.supported(choice,data,r,policy,claims)==route for r in summary.get('editions',[])))
    if (policy.get('IDENTIFY_PROFILE')!='best_match' or proof.get('version')!=1
            or route and (not independent or proof.get('source_binding')!=_source_binding(data)
                          or summary.get('temporary_provider') or summary.get('provider_wait')
                          or summary.get('frontier_defects') or (data.get('sections') or {}).get('conflicts')
                          or (data.get('disc_evidence') or {}).get('incomplete'))
            or summary.get('incomplete') is not False or summary.get('conflicts')
            or summary.get('search_gaps') or summary.get('context_limited')
            or not policy.get('IDENTIFY_ACOUSTID')
            or not (short or independent) and (data.get('acoustid') or {}).get('status')!='complete'
            or choice.get('route')!='Best match' or not choice.get('eligible')
            or competition(summary).get('exact_catalog')=='conflicts'
            or summary.get('best_match')!=proof or _candidate_stop(choice,claims,tagged=short or independent,remaster=remaster)
            or choice.get('expanded_layout') and not any(
                r.get('release')==choice['release_id'] and expanded(choice,r,data).get('expanded_layout')
                for r in summary.get('editions',[]))
            or not remaster and not choice.get('expanded_layout') and not _version(choice,data) and not any(
                r.get('release')==choice['release_id'] and album_support.kind(choice,r)
                for r in summary.get('editions',[]))
            or choice.get('best_match_comparison')!=_comparison(summary)
            or not manifests or manifests.get(choice['release_id'])!=choice.get('manifest_key')
            or {r:c.get('manifest') for r,c in choice.get('comparison_certificates',{}).items()}!=manifests
            or any(choice[k]!=proof.get(k) for k in ('recording_id','release_id','track_id','disc','position'))
            or not _consistent_recording(choice,data,policy)):
        return 'Best match evidence changed. Compare the original placement and current candidates.'
    if policy.get('IDENTIFY_CATALOG') and _catalog(
            proof['catalog_releases'],proof['catalog_tracks'])!=proof['catalog']:
        return 'The established album or track changed. Compare the placements again.'
    return ''


def provisional(options, summary, hits):
    """A review hint only. Missing rivals must stay visible and unapproved."""
    if (summary.get('supported_recording') or summary.get('conflicts')
            or summary.get('catalog_agreement') or not hits):
        return
    placements=[o for o in options if {'title','artist','album','tracknumber'}<=set(o.get('matched_fields',()))
                and o.get('title_relation')=='same' and not o.get('outside_tolerance')
                and o.get('release_track_delta_ms') is not None and o['release_track_delta_ms']<=500
                and not any(o.get(k) for k in CANDIDATE_BLOCKS if k not in ('totals_conflict','code_conflict'))
                and not o.get('invalid_identifiers') and not (o.get('code_conflict') and not o.get('totals_conflict'))]
    if (len({o['release_id'] for o in placements})<2
            or len({(o['recording_id'],o['disc'],o['position']) for o in placements})!=1):
        return
    rid=placements[0]['recording_id']
    if hits.get(rid,0)<max(.95,max(hits.values())):
        return
    summary['provisional_recording']=dict(recording=rid,provisional=True,
        reason='Several editions agree on the recording and track position. Other recordings or layouts still need comparison.')
