"""Independent acceptance evidence. Rankings and filename hints alone cannot authorize."""
from . import matching, identifiers, credit_comparison
from .decision_checks import timing_supported, album_timing, mixed_competitor_timing, MAX_SHARED_RECORDINGS, recording_conflict


def recording_hits(config, data):
    if not config.get('IDENTIFY_ACOUSTID',True):
        return set()
    from . import acoustid
    return set(acoustid.competition(data.get('acoustid'), config)['hits'])


def repeated_guest(tags, track, recording):
    """Recognize only a literal repeat of an independently credited guest."""
    import re
    credits = recording.get('artist-credit')
    if (not isinstance(credits,list) or len(credits)!=2 or credits != track.get('artist-credit')
            or not all(isinstance(c,dict) and isinstance(c.get('artist'),dict)
                       and isinstance(c['artist'].get('id'),str) and c['artist']['id']
                       and isinstance(c.get('name'),str) and c['name'] for c in credits)
            or credits[0].get('joinphrase','').strip().casefold() not in ('feat.', 'feat', 'featuring')
            or credits[1].get('joinphrase') or tags.get('edition_version')):
        return False
    base = track.get('title') or ''
    guest = credits[1]['name']
    ids = [c['artist']['id'] for c in credits]
    if (not base or tags.get('title') != [base] or matching.versions(base)
            or matching.QUALIFIER.search(guest) or len(set(ids)) != 2
            or sorted(tags.get('musicbrainz_artistid') or []) != sorted(ids)):
        return False
    return bool(re.fullmatch(re.escape(base) + r' \((?:feat\.?|featuring) ' + re.escape(guest) + r'\)',
                             recording['title'], re.I))


def saved_guest(tags, text, recording, expected, track=None):
    """Repeat the literal guest comparison using the catalog's ordered artist identities."""
    if (not recording or not recording.artist_id or recording.manual_fields
            or recording.artist.manual_fields or recording.artist.merged_into_id
            or recording.artist.name != text['artist'] or not expected or len(expected)!=2):
        return False
    credit = recording.artist.provenance.get('credit')
    if (not isinstance(credit,list) or credit_comparison.members(credit)!=expected
            or recording.provenance.get('recording_credit_members',expected)!=expected
            or matching.artist_credit(credit)!=text['artist']):
        return False
    if track and (track.manual_fields or track.recording_id!=recording.pk or track.title!=text['title']
            or track.provenance.get('track_artist_credit')!=text['artist']
            or track.provenance.get('track_credit_members',expected)!=expected):
        return False
    return repeated_guest(tags,{'title':text['title'],'artist-credit':credit},
                          {'title':recording.title,'artist-credit':credit})


def compare_competition(config, data, release, result, duration, rows):
    """Compare one embedded slot. Unknown codes never count as exclusions."""
    tags = data['tags']
    target = next((mid for mid in result['top'] if explicit_recording(tags, mid)), None)
    report = dict(rows={}, resolved=False)
    if not target or len(result['hits']) < 2:
        return report
    report['target'] = target
    tracks = tags.get('musicbrainz_releasetrackid') or []
    albums = tags.get('musicbrainz_albumid') or []
    if (len(tracks) != 1 or len(albums) != 1 or albums[0].lower() != release['id']
            or not duration or result['best'] < .95 or len(result['hits']) > MAX_SHARED_RECORDINGS
            or (data.get('acoustid') or {}).get('status') != 'complete'):
        return report
    slots = {}
    rival_slots = {}
    chosen = None
    for medium in release['media']:
        for track in medium['tracks']:
            rec = track['recording']
            if rec['id'] in result['hits']:
                slots.setdefault(rec['id'], []).append((medium['position'], track['position']))
                rival_slots.setdefault(rec['id'], []).append((track,rec))
            if track['id'] == tracks[0].lower() and rec['id'] == target:
                chosen = rec
                tagged_track = track
    claims = identifiers.claims(tags)
    wanted = identifiers.claimed(claims, 'isrc')
    if (not chosen or len(wanted) < 2 or claims['invalid']
            or identifiers.compare(claims, release, chosen).get('isrc') != 'match'):
        return report
    report['track'] = tracks[0].lower()
    report['release'] = release['id']
    report['slots'] = slots
    # Record what the catalog already knows without writing or merging identities.
    from .models import ExternalIdentity, MetadataFact
    catalog = {}
    for mid, internal in ExternalIdentity.objects.filter(provider='musicbrainz', kind='recording',
            external_id__in=list(result['hits']), entity_id__isnull=False).values_list('external_id','entity_id'):
        catalog.setdefault(mid, set()).add(internal)
    report['mapped'] = sorted(catalog)
    report['catalog_conflict'] = False
    for mid, records in catalog.items():
        if len(records) != 1 or (mid != target and records & catalog.get(target, set())):
            report['catalog_conflict'] = True
        if mid != target:
            values = MetadataFact.objects.filter(recording_id__in=records, selected=True,
                                                  field='isrc').values_list('values', flat=True)
            if any(identifiers.recording_codes(wanted, codes) not in ('Disjoint', 'Missing') for codes in values):
                report['catalog_conflict'] = True
    from .recording_competition import acquire, bind_response
    from .identity import RELEASE_PARAMS
    bind_response(config,report,'release/'+release['id'],RELEASE_PARAMS,release)
    acquire(config,data,result,duration,report,chosen=chosen,tagged_track=tagged_track,catalog=catalog,
            release_slots=rival_slots)
    selected = report['rows'].get(target)
    if selected and selected['title_match'] == 'version difference':
        placement = tagged_track.get('title') or chosen['title']
        kind = matching.remix_relation(tags['artist'][0], placement, chosen['title'], tags.get('remixer'))
        # The release-track spelling must match the source exactly. A provider
        # spelling relation does not resolve any rival or supply a peer vote.
        if (kind and chosen['title'] == selected['title']
                and matching.title_relation(tags['title'][0], placement) == 'same'
                and selected['isrc'] == 'Exact' and selected['artist_match']
                and not tags.get('edition_version')):
            report['title_equivalence'] = kind
            selected['original_title_match'] = selected['title_match']
            selected['title_match'] = 'same'
    issues = []
    rivals = [mid for mid in result['hits'] if mid != target]
    if report['catalog_conflict']:
        issues.append('A catalog identity or ISRC conflicts with this recording.')
    if recording_conflict(report):
        issues.append('Recording details disagree across provider responses. Compare the credits, ISRCs and durations.')
    if not selected:
        issues.append('The tagged recording lacks complete recording details or duration.')
    else:
        if (selected['title_match'] == 'different' and selected['artist_match']
                and selected['isrc'] == 'Exact' and selected['delta'] <= 250
                and repeated_guest(tags, tagged_track, chosen)):
            report['repeated_guest'] = True
            report['guest_credit'] = credit_comparison.members(chosen['artist-credit'])
        elif selected['title_match'] != 'same':
            issues.append('The tagged recording describes a different version.' if selected['title_match'] == 'version difference'
                          else 'The recording title differs from the embedded title.')
        if not selected['artist_match']:
            issues.append('The recording artist differs from the embedded artist.')
        if selected['isrc'] != 'Exact':
            issues.append('The tagged recording does not confirm the full ISRC set.')
        if selected['delta'] > min(1000, config.get('IDENTIFY_DURATION_MS', 2000)):
            issues.append('The selected recording duration exceeds tolerance.')
    if len(slots[target]) != 1:
        issues.append('The selected recording occurs more than once on this edition.')
    missing = []
    for mid in rivals:
        row = report['rows'].get(mid)
        if mid in slots:
            # One independently different, explicitly located rival may be
            # excluded only with disjoint codes in both provider representations
            # and a different title, not from absence of a tag or a shared title.
            rival = rival_slots[mid]
            distinct = (row and row['isrc']=='Disjoint' and len(rival)==1
                        and report['detail_status'].get(mid)=='complete'
                        and report['duration_observations'][mid].get('release_agreement') is True
                        and len(slots[target])==1 and slots[mid][0]!=slots[target][0]
                        and row['title_match']=='different'
                        and identifiers.recording_codes(wanted,rival[0][1].get('isrcs'))=='Disjoint'
                        and matching.title_relation(tags['title'][0],rival[0][0].get('title') or rival[0][1]['title'])=='different'
                        and row['title']==rival[0][1]['title']
                        and matching.artist_credit(rival[0][1].get('artist-credit'))==row['artist'])
            if distinct:
                row['slot_excluded'] = True
                row['state'] = 'Excluded'
            else:
                issues.append(f'{mid[:8]} also appears on the tagged edition.')
        if not row:
            status = report['detail_status'].get(mid)
            issues.append(f'{mid[:8]} lacks complete recording details or duration. ' +
                {'lookup_failed':'Recording lookup failed.', 'delayed':'Provider requested a delay.',
                 'missing_duration':'The recording has no usable length.',
                 'invalid_response':'The response did not match the recording.'}.get(status,'Details unavailable.'))
        elif row['isrc'] == 'Invalid':
            issues.append(f'{mid[:8]} has invalid ISRC data.')
        elif row['isrc'] in ('Exact', 'Overlapping'):
            issues.append(f'{mid[:8]} shares an ISRC with the selected recording.')
        elif row['isrc'] == 'Missing':
            missing.append(mid)
    slot_exclusions = [mid for mid in rivals if report['rows'].get(mid,{}).get('slot_excluded')]
    mixed = bool(slot_exclusions and missing)
    if mixed and not mixed_competitor_timing(report):
        issues.append('Distinct edition rivals and missing competitor ISRCs need complete separate proof.')
    from .recording_competition import complete
    if not issues and not complete(report):
        issues.append('The recording comparison lacks current, complete recording evidence.')
    report['unknown_codes'] = missing
    from .album_consensus import pinned_neighbors
    details = []
    from .album_consensus import retained_anchors
    audit = {}
    traces = {}
    anchors = retained_anchors(rows,release,config,audit=audit,traces=traces)
    protected = {peer['job'] for peer in rows[1:] if peer.get('vote_history')=='protected'}
    peers = pinned_neighbors(rows,release,target,config.get('IDENTIFY_DURATION_MS',2000),
                             details=details,anchors=anchors)
    # Independent exact-slot subgraph, evaluated before the focus may
    # borrow any of its witnesses. The existing final joint assignment and
    # locked retained-source checks remain required.
    from .track_assignment import independent_anchor_positions
    independent = independent_anchor_positions(rows,release,config,details,anchors)
    eligible_peers = set(peers)
    peers = [job for job in peers if job in independent]
    report['independent_assignments'] = independent
    report['independent_assigned_peer_count'] = len(peers)
    for item in details:
        if item['job'] in eligible_peers:
            item['anchor_assigned'] = item['job'] in independent
    report['anchors'] = {job:anchors[job] for job in peers if job in anchors}
    report['album_timing_check'] = (album_timing(report,abs(duration-tagged_track['length']))
        if selected and not issues and tagged_track.get('length') and missing
        and not mixed and not report.get('title_equivalence') else '')
    for item in details:
        item['history'] = audit.get(item['job'])
        if 'history_excluded' in item['reasons'] and item['history'] in (None,'no_history'):
            item['history'] = 'protected' if item['job'] in protected else 'dependent'
        item.update(traces.get(item['job'],{}))
        if item['history']:
            from .witness_history import REASONS
            item['history_detail'] = REASONS.get(item['history'])
    report['neighbors'] = details
    report['peer_count'] = len(eligible_peers)
    report['album_peer_count'] = sum(p['album'] for p in details)
    if (missing and selected and not issues and not report.get('delayed')
            and not report.get('repeated_guest') and not report.get('title_equivalence')
            and not mixed and tagged_track.get('length')
            and not tags.get('edition_version') and not timing_supported(report)):
        delta = abs(duration-tagged_track['length'])
        basis = album_timing(report,delta)
        if basis:
            if len(peers) >= 2:
                report.update(album_basis=basis, witnesses=peers, release_delta=delta)
    if missing and selected:
        if not report.get('album_basis') and selected['delta'] > 250:
            issues.append('With missing competitor ISRCs, the selected recording must be within 250 ms.')
        for mid in missing:
            row = report['rows'][mid]
            row['advantage_ms'] = row['delta'] - selected['delta']
            if not report.get('album_basis') and row['advantage_ms'] < 1000:
                issues.append(f"{mid[:8]} lacks ISRCs. The selected recording needs a 1,000 ms advantage (observed {row['advantage_ms']:g} ms).")
    report['issues'] = issues
    report['resolved'] = not issues
    if not issues:
        report['basis'] = ('slot_mixed' if mixed else 'slot_disjoint' if slot_exclusions else 'album' if report.get('album_basis')
                           else 'timing' if missing else 'disjoint')
    return report


def unresolved_reason(option, summary, config):
    proof = summary.get('acoustic_comparison') or {}
    if not option.get('explicit_recording'):
        return 'The embedded recording ID is missing or ambiguous.'
    if option.get('acoustic_class') == 'Unavailable':
        status = summary.get('acoustic_status')
        return {'too_short':'The audio is too short for a qualifying fingerprint. Confirm the recording manually.',
                'disabled':'Acoustic lookup is disabled. Confirm the recording manually.',
                'not_configured':'Acoustic lookup is not configured. Confirm the recording manually.',
                'cooldown':'The acoustic provider requested a delay. Try again after the cooldown.',
                'unavailable':'The acoustic provider was unavailable. Retry when it recovers.'}.get(
                    status,'No qualifying acoustic match confirms the multiple ISRCs.')
    if option.get('acoustic_class') not in ('Shared', 'Dominant'):
        return ''
    if config.get('IDENTIFY_MUSICBRAINZ', 'standard') != 'standard':
        return 'Shared recording comparison requires standard MusicBrainz lookup.'
    if not proof.get('target'):
        return 'The embedded recording must be among the highest scoring acoustic matches.'
    if proof.get('catalog_conflict'):
        return 'Catalog mappings or competing recording ISRCs are inconsistent.'
    if proof.get('delayed'):
        return 'MusicBrainz requested a delay before all competitors could be compared.'
    if proof.get('over_budget'):
        return 'More than eleven competing recordings need comparison. No partial selection was made.'
    if not proof.get('track'):
        return 'Shared evidence needs an exact tagged slot, a complete lookup and a top score of at least 0.95.'
    if not proof.get('resolved'):
        return ' '.join(proof.get('issues') or ['The recording comparison is incomplete.'])
    if proof.get('repeated_guest') and option.get('slot_check') != 'unopposed':
        return 'The recording repeats the guest credit. The tagged position needs independent confirmation.'
    if proof.get('basis') == 'album':
        return 'Album timing needs an unopposed assignment, independent tracks, exact credits and matching release identifiers.'
    if proof.get('basis') == 'slot_mixed':
        if option.get('slot_check') != 'unopposed':
            return 'The mixed competitor comparison needs an unopposed tagged position.'
        if any(option.get('identifiers',{}).get(k) != 'match' for k in
               ('barcode','musicbrainz_albumartistid','musicbrainz_releasegroupid')):
            return 'The mixed competitor comparison needs exact barcode, album artist and release group identifiers.'
    if proof.get('basis') == 'timing':
        if option.get('duration_source') != 'MusicBrainz release track':
            return 'The release track needs its own duration for comparison.'
        if 'releasecountry' not in option.get('matched_fields', []):
            return 'The release country must match when competitors lack ISRCs.'
    if option.get('assignment_tied'):
        return 'The album assignment is tied or another placement competes.'
    if not option.get('joint_assignment') or option.get('album_rank') != 1 or option.get('assignment_margin', 0) <= 0:
        return 'The tagged track needs a unique leading album assignment.'
    if option.get('filename_conflicts'):
        return 'Filename or folder evidence disagrees with the shared recording proposal.'
    if option.get('duration_delta_ms') is None or option['duration_delta_ms'] > 1000:
        return 'The release track must be within 1,000 ms for a shared recording.'
    if option.get('incomplete_artist_ids') or option.get('identifiers', {}).get('musicbrainz_artistid') != 'match':
        return 'Confirm the MusicBrainz artist identifiers.'
    if summary.get('incomplete') or summary.get('context_limited'):
        return 'The album comparison is incomplete.'
    if option.get('version_conflict') or option.get('title_relation') != 'same':
        return 'The title and version must agree with the selected recording.'
    return 'The tagged placement lacks complete independent corroboration.'


def shared_placement(option, summary, tags, config):
    from .recording_competition import complete
    proof = summary.get('acoustic_comparison') or {}
    if (proof.get('competition_version')!=1 or proof.get('purpose')!='placement'
            or proof.get('claim_scope')!='multiple' or not complete(proof)
            or bool(option.get('repeated_guest'))!=bool(proof.get('repeated_guest'))):
        return False
    if proof.get('repeated_guest') and (
            option.get('slot_check') != 'unopposed' or not option.get('provisional_assignment')
            or not proof.get('guest_credit')
            or proof['guest_credit'] != (option.get('credit_comparison') or {}).get('members')
            or option.get('duration_source') != 'MusicBrainz release track'
            or 'releasecountry' not in option.get('matched_fields', [])
            or option.get('duration_delta_ms') is None or option['duration_delta_ms'] > 250
            or not option.get('repeated_guest') or option.get('remix_exception')):
        return False
    if proof.get('basis') == 'album':
        if proof.get('track') != option.get('track_id') or proof.get('release') != option.get('release_id'):
            return False
        report = next((r for r in summary.get('editions',[]) if r['release']==proof['release']),{})
        expected = {p['job']:(p.get('disc'),p.get('position'),p.get('recording_id'),p.get('track_id'))
                    for p in proof.get('neighbors',[]) if p.get('recording')}
        assigned = {p['job'] for p in report.get('positions',[]) if p['disc']==option['disc']
                    and p.get('evidence_scope') in ('retained_replay','unique_acoustic')
                    and expected.get(p['job'])==(str(p['disc']),str(p['track']),p.get('recording_id'),p.get('track_id'))}
        peers = set(proof.get('witnesses',[]))
        # Each consumed vote needs a distinct assigned slot. Never accept
        # the focus, a provisional slot or an untracked retained dependency.
        anchors = proof.get('anchors',{})
        if (len(peers)<2 or not peers <= assigned or len({expected[k][:2] for k in peers})!=len(peers)
                or len({expected[k][2] for k in peers})!=len(peers)
                or (str(option['disc']),str(option['position'])) in {expected[k][:2] for k in peers}
                or not set(anchors)<=peers or option.get('retained_anchors',{})!=anchors
                or not option.get('album_supported')
                or set(option.get('consensus_jobs',[])) != peers
                or option.get('slot_check') != 'unopposed' or not option.get('provisional_assignment')
                or any(report.get(k) for k in ('collisions','order_breaks','incomplete','competing','tied'))
                or option.get('duration_source') != 'MusicBrainz release track'
                or 'releasecountry' not in option.get('matched_fields',[]) or option.get('remix_exception')
                or not proof.get('album_basis') or proof['album_basis'] != album_timing(proof,option.get('duration_delta_ms'))
                or any(option['identifiers'].get(k)!='match' for k in
                       ('barcode','musicbrainz_albumartistid','musicbrainz_releasegroupid'))):
            return False
    if proof.get('basis') == 'slot_disjoint':
        if (option.get('slot_check')!='unopposed' or not option.get('provisional_assignment')
                or proof.get('unknown_codes') or not proof.get('rows')
                or any(row['isrc']!='Disjoint' or mid in proof['slots'] and not row.get('slot_excluded')
                       for mid,row in proof['rows'].items() if mid!=proof['target'])
                or not any(row.get('slot_excluded') for row in proof['rows'].values())):
            return False
    if proof.get('basis') == 'slot_mixed':
        if (not mixed_competitor_timing(proof) or option.get('slot_check') != 'unopposed'
                or not option.get('provisional_assignment') or proof.get('album_basis')
                or option.get('duration_source') != 'MusicBrainz release track'
                or option.get('remix_exception')
                or any(option['identifiers'].get(k)!='match' for k in
                       ('barcode','musicbrainz_albumartistid','musicbrainz_releasegroupid'))):
            return False
    if proof.get('title_equivalence'):
        if (not option.get('remix_exception') or option.get('remix_relation') != proof['title_equivalence']
                or option.get('version_sources') != ['recording'] or proof.get('basis') != 'timing'
                or not timing_supported(proof) or option.get('slot_check') != 'unopposed'):
            return False
    if proof.get('basis') == 'timing' and (not timing_supported(proof)
            or not option.get('provisional_assignment') or option.get('duration_source') != 'MusicBrainz release track'
            or 'releasecountry' not in option.get('matched_fields', [])
            or option.get('remix_exception') and not proof.get('title_equivalence')):
        return False
    if (not proof.get('resolved') or proof.get('target') != option['recording_id']
            or proof.get('track') != option['track_id'] or proof.get('release') != option['release_id']
            or config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
            or summary.get('incomplete') or summary.get('context_limited') or summary.get('conflicts')
            or not option.get('isrc_set_match') or not option.get('eligible') or not compatible(option)
            or option.get('context_only') or option.get('manual_lookup') or option.get('recording_fallback')
            or option.get('incomplete_artist_ids') or option.get('type_alias') or tags.get('edition_version')
            or option.get('title_relation') != 'same' or option.get('filename_conflicts')
            or option.get('album_rank') != 1 or not option.get('joint_assignment')
            or option.get('assignment_margin', 0) <= 0 or option['duration_delta_ms'] > 1000
            or option['identifiers'].get('musicbrainz_artistid') != 'match'
            or any(v != 'match' for v in option['identifiers'].values())):
        return False
    required = {'title','artist','album','albumartist','date','discnumber','tracknumber'}
    # An absent date is not a conflicting date. Only the exact mixed route
    # with the additional barcode/artist/group checks may use a dateless slot.
    if (proof.get('basis') == 'slot_mixed' and not tags.get('date')
            and not option['text']['date'] and option.get('dateless_exact')
            and option.get('date_evidence', {}).get('status') == 'missing'):
        required.remove('date')
    return (required <= set(option['matched_fields']) and explicit_recording(tags, option['recording_id'])
            and all(option.get(k) for k in ('recording_match','edition_match','placement_match')))


def corroboration(option):
    evidence=option['identifiers']
    audio=option.get('unique_acoustic') or option['recording_match'] or evidence.get('isrc')=='match'
    disc=any(evidence.get(k)=='match' for k in ('Disc ID','Sector table'))
    release=disc or evidence.get('barcode')=='match' or (
        evidence.get('label')==evidence.get('catalognumber')=='match')
    return bool(audio),bool(release),disc


def compatible(option):
    return (not option.get('version_conflict') and not option.get('invalid_identifiers')
            and not option.get('conflicting_tags') and not option.get('id_conflict')
            and not option.get('mismatches') and not option.get('code_conflict')
            and not option.get('recording_conflict') and not option.get('outside_tolerance')
            and option.get('duration_delta_ms') is not None
            and option.get('title_relation')!='version difference'
            and not option.get('review_only_tracklist') and not option.get('assignment_tied')
            and bool(option['text']['albumartist']))


def route(option, existing, codes):
    if not compatible(option) or option['context_only'] or codes['invalid']:
        return ''
    # These are positive embedded comparisons only. A missing disc tag is
    # unambiguous on a one-medium release, never on a multi-disc release.
    fields=set(option['matched_fields'])
    placed='tracknumber' in fields and ('discnumber' in fields or option['single_medium'])
    if not placed or not option['joint_assignment']:
        return ''
    audio,release,disc=corroboration(option)
    named={'title','artist','album'} <= fields
    if option['edition_match'] and (named or (audio and 'album' in fields)):
        return 'Release ID and position'
    if disc and (audio or named):
        return 'Disc and position'
    if release and audio and 'album' in fields and fields.intersection(('title','artist')):
        return 'Recording and edition'
    if (named and audio and {'albumartist','date'}<=fields
            and existing['date']==option['text']['date'] and option['text']['date']):
        return 'Recording and metadata'
    return ''


def descriptive_field(option, tags):
    """A review hint, never authorization by itself. Works on prior evidence too."""
    differences = option.get('original_mismatches') or option.get('mismatches') or []
    if len(differences) != 1:
        return ''
    field = differences[0]
    values = tags.get(field) or []
    if (len(values) == 1 and matching.description_difference(
            field, values[0], option.get('text', {}).get(field))):
        return field
    return ''


def descriptive_route(option, tags, summary, codes, config):
    field = descriptive_field(option, tags)
    if (not field or config.get('IDENTIFY_PROFILE') not in ('balanced', 'permissive', 'best_match')
            or not all(option.get(k) for k in ('edition_match', 'recording_match',
                        'placement_match', 'unique_acoustic', 'joint_assignment'))
            or field == 'album' and option.get('title_relation') != 'same'
            or option.get('context_only') or option.get('recording_fallback')
            or option.get('manual_lookup') or codes['invalid']
            or identifiers.unresolved(codes, option.get('identifiers', {}))
            or summary.get('context_limited') or summary.get('conflicts') or summary.get('incomplete')
            or option['identifiers'].get('isrc') != 'match'
            or not option['text']['date'] or not compatible(dict(option, mismatches=[]))
            or option['duration_delta_ms'] > 1000 or option.get('album_rank') != 1
            or option.get('assignment_margin',0) <= 0 or matching.version_conflict(tags,option['text']['title'])):
        return ''
    fields = set(option['matched_fields'])
    required = {'title', 'artist', 'album', 'albumartist', 'date', 'tracknumber'} - {field}
    if not required <= fields or not ('discnumber' in fields or option['single_medium']):
        return ''
    if set(option.get('filename_conflicts', ())) - {field}:
        return ''
    return field


def description_hint(field, hint, option, tags):
    """Only a path hint may omit a colon in an already corroborated album."""
    proposed = option['text'][field]
    if (not hint or matching.compare_tag(field, hint, proposed) is True
            or matching.description_difference(field, hint, proposed)):
        return True
    if field != 'album' or descriptive_field(option, tags) != 'album':
        return False
    source = tags['album'][0]
    return (':' in source and ' '.join(source.replace(':', ' ').casefold().split())
            == ' '.join(hint.casefold().split()))


def verified_album_member(option, tags, summary, config, hints):
    """A partial album credit cannot establish a recording or edition."""
    if (not option.get('album_member') or option.get('mismatches') != ['albumartist']
            or config.get('IDENTIFY_PROFILE') not in ('balanced', 'permissive', 'best_match')
            or config.get('IDENTIFY_MUSICBRAINZ') != 'standard'
            or not config.get('IDENTIFY_ACOUSTID') or not option.get('unique_acoustic')
            or not compatible(dict(option, mismatches=[]))
            or any(option.get(k) for k in ('manual_lookup','context_only','recording_fallback',
                    'type_alias','excluded_by','incomplete_artist_ids','release_event_date',
                    'whole_release_total','assignment_waiting','totals_conflict','placement_conflict'))
            or any(summary.get(k) for k in ('incomplete','context_limited','conflicts'))
            or not option.get('joint_assignment') or option.get('album_rank') != 1
            or option.get('assignment_margin',0) <= 0 or option.get('title_relation') != 'same'
            or option.get('release_track_delta_ms') is None
            or option['release_track_delta_ms'] > min(1000, config.get('IDENTIFY_DURATION_MS',2000))
            or set(option.get('filename_conflicts', ())) - {'albumartist'}
            or hints.get('conflicts')):
        return False
    evidence = option['identifiers']
    if (not {'isrc','musicbrainz_artistid','musicbrainz_albumartistid','musicbrainz_releasegroupid'} <= set(evidence)
            or any(v != 'match' for v in evidence.values())):
        return False
    if not explicit_recording(tags,option['recording_id']):
        return False
    for field, target in (('musicbrainz_albumid','release_id'),('musicbrainz_releasetrackid','track_id')):
        if [v.lower() for v in tags.get(field, [])] != [option[target]]:
            return False
    fields = set(option['matched_fields'])
    if not {'album','title','artist','tracknumber','date'} <= fields or not (
            'discnumber' in fields or option['single_medium']):
        return False
    hint = hints.get('albumartist_hint')
    return not hint or any(matching.compare_tag('albumartist',hint,name) is True
                           for name in (tags['albumartist'][0],option['text']['albumartist']))


def verified_credit(option, tags, summary, config, hints):
    """Allow only one artist-text discrepancy on an independently proven slot."""
    credit = option.get('credit_comparison') or {}
    status = credit.get('status')
    if status not in ('partial', 'equivalent') or option['mismatches'] != ['artist']:
        return False
    if status == 'partial' and config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match'):
        return False
    if (not compatible(dict(option, mismatches=[])) or option.get('manual_lookup')
            or option.get('context_only') or option.get('recording_fallback')
            or option.get('type_alias') or option.get('excluded_by')
            or summary.get('context_limited') or summary.get('incomplete') or summary.get('conflicts')
            or not option.get('joint_assignment') or option.get('album_rank') != 1
            or option.get('assignment_margin', 0) <= 0 or option.get('title_relation') != 'same'
            or option['duration_delta_ms'] > min(2000, config.get('IDENTIFY_DURATION_MS', 2000))
            or not option.get('unique_acoustic') or option['identifiers'].get('isrc') != 'match'
            or option['identifiers'].get('musicbrainz_artistid') != 'match'
            or any(v != 'match' for v in option['identifiers'].values())
            or set(option.get('filename_conflicts', [])) - {'artist'}):
        return False
    for field, target in (('musicbrainz_albumid','release_id'),
                          ('musicbrainz_recordingid','recording_id'),
                          ('musicbrainz_releasetrackid','track_id')):
        if [v.lower() for v in tags.get(field, [])] != [option[target]]:
            return False
    required = {'album','title','tracknumber','date','albumartist'}
    fields = set(option['matched_fields'])
    if not required <= fields or not ('discnumber' in fields or option['single_medium']):
        return False
    hint = hints.get('artist_hint')
    return not hint or any(matching.compare_tag('artist', hint, name) is True
                           for name in (tags['artist'][0], option['text']['artist']))


def explicit_recording(tags, recording_id):
    # Picard's TRACKID may denote the recording. Never count a release-track
    # ID in this field as independent recording evidence.
    values = tags.get('musicbrainz_recordingid') or tags.get('musicbrainz_trackid') or []
    return len(values) == 1 and values[0].lower() == recording_id


def verified_remix(option, tags, summary, config):
    """Resolve only the provider's release-track versus recording wording."""
    if (config.get('IDENTIFY_PROFILE', 'balanced') not in ('balanced', 'permissive', 'best_match')
            or option.get('version_sources') != ['recording']
            or option.get('title_relation') != 'version difference'
            or not (option.get('remix_alias') or
                    (option.get('remix_spelling') or option.get('remix_credit'))
                    and option.get('remix_high_confidence'))
            or option.get('remix_relation') in ('remixer word order','remix hyphen','expanded credit','expanded initials') and (
                option.get('recording_delta_ms') is None or not option.get('remix_high_confidence'))
            or tags.get('edition_version')
            or option.get('manual_lookup') or option.get('context_only')
            or option.get('recording_fallback') or option.get('type_alias')
            or option.get('excluded_by') or option.get('incomplete_artist_ids')
            or summary.get('context_limited') or summary.get('incomplete') or summary.get('conflicts')
            or not compatible(dict(option, title_relation='same'))
            or not option.get('joint_assignment') or option.get('album_rank') != 1
            or option.get('assignment_margin', 0) <= 0 or not option.get('unique_acoustic')
            or max(option['duration_delta_ms'], option.get('recording_delta_ms', 0))
                > min(1000, config.get('IDENTIFY_DURATION_MS', 2000))
            or option['identifiers'].get('isrc') != 'match'
            or option['identifiers'].get('musicbrainz_artistid') != 'match'
            or any(v != 'match' for v in option['identifiers'].values())
            or set(option.get('filename_conflicts', ())) - {'date'}):
        return False
    for field, target in (('musicbrainz_albumid', 'release_id'),
                          ('musicbrainz_releasetrackid', 'track_id')):
        if [v.lower() for v in tags.get(field, [])] != [option[target]]:
            return False
    required = {'artist', 'album', 'albumartist', 'title', 'date', 'tracknumber'}
    fields = set(option['matched_fields'])
    return (explicit_recording(tags, option['recording_id'])
            and required <= fields and ('discnumber' in fields or option['single_medium'])
            and len(tags.get('title', [])) == 1
            and matching.title_relation(tags['title'][0], option['text']['title']) == 'same')



def verified_structured_version(option, tags, summary, config):
    """Literal qualifier equivalence, using the strict explicit-slot route."""
    from .version_evidence import wording_proof
    from .decision_checks import measured
    track_title=option.get('text',{}).get('title')
    recording_title=option.get('version_recording_title')
    proof=wording_proof(track_title,recording_title)
    if (not proof or option.get('structured_version_proof')!=proof
            or config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
            or config.get('IDENTIFY_MUSICBRAINZ','standard')!='standard'
            or option.get('version_sources')!=['recording']
            or option.get('original_title_relation',option.get('title_relation'))!='version difference'
            or tags.get('edition_version') or not option.get('structured_high_confidence')
            or not option.get('unique_acoustic')
            or any(option.get(k) for k in ('manual_lookup','context_only','recording_fallback','type_alias',
                'excluded_by','incomplete_artist_ids','filename_conflicts','version_conflict'))
            or any(summary.get(k) for k in ('context_limited','incomplete','conflicts'))
            or not compatible(dict(option,title_relation='same'))
            or not option.get('joint_assignment') or option.get('album_rank')!=1
            or option.get('assignment_margin',0)<=0
            or option.get('identifiers',{}).get('isrc')!='match'
            or option.get('identifiers',{}).get('musicbrainz_artistid')!='match'
            or any(v!='match' for v in option.get('identifiers',{}).values())):
        return False
    duration_limit=min(1000,config.get('IDENTIFY_DURATION_MS',2000))
    if any(not measured(option.get(k)) or option[k]>duration_limit
           for k in ('provider_recording_delta_ms','release_track_delta_ms')):
        return False
    if not all([v.lower() for v in tags.get(field,[])]==[option.get(key)] for field,key in
               (('musicbrainz_albumid','release_id'),('musicbrainz_releasetrackid','track_id'))):
        return False
    fields=set(option.get('matched_fields',[]))
    return (explicit_recording(tags,option.get('recording_id'))
            and {'artist','album','albumartist','title','date','tracknumber'}<=fields
            and ('discnumber' in fields or option.get('single_medium'))
            and len(tags.get('title',[]))==1
            and matching.title_relation(tags['title'][0],track_title)=='same')

def short_track_slot(config, data, release, *, summary=None):
    """Only a genuinely short file, complete tagged provider slot and two provider lengths."""
    from . import acoustid, edition_evidence
    tags = data['tags']
    duration = data['technical'].get('duration_ms')
    if (config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
            or config.get('IDENTIFY_MUSICBRAINZ')!='standard' or not config.get('IDENTIFY_ACOUSTID')
            or (data.get('acoustid') or {}).get('status')!='too_short'
            or acoustid.evidence(data.get('acoustid'))['scores']
            or type(duration) is not int or not 0 < duration < 30000
            or tags.get('edition_version')):
        return ''
    fields = ('title','artist','album','albumartist','date','discnumber','tracknumber',
              'releasecountry','tracktotal','disctotal','musicbrainz_albumid',
              'musicbrainz_releasetrackid','musicbrainz_recordingid')
    if any(len(tags.get(k,[]))!=1 for k in fields):
        return ''
    if tags['musicbrainz_albumid'][0].lower()!=release['id']:
        return ''
    codes = identifiers.claims(tags)
    if codes['invalid'] or codes['multiple']!=['isrc'] or not codes.get('barcode'):
        return ''
    album_credit=matching.artist_credit(release.get('artist-credit'))
    if not album_credit:
        if summary is not None:
            summary['short_track_issue']='The release is missing the album artist credit needed to confirm this short track.'
        return ''
    target = tags['musicbrainz_releasetrackid'][0].lower()
    for medium in release['media']:
        for track in medium['tracks']:
            if track['id']!=target:
                continue
            rec = track['recording']
            if not explicit_recording(tags,rec['id']) or tags['musicbrainz_recordingid'][0].lower()!=rec['id']:
                return ''
            track_length, rec_length = track.get('length'), rec.get('length')
            if (type(track_length) is not int or track_length<=0 or abs(duration-track_length)>min(1000,config['IDENTIFY_DURATION_MS'])
                    or type(rec_length) is not int or rec_length<=0 or abs(duration-rec_length)>250):
                return ''
            text = dict(title=track.get('title') or rec['title'],artist=matching.artist_credit(track.get('artist-credit') or rec.get('artist-credit')),
                album=release['title'],albumartist=album_credit,date=release.get('date',''),
                discnumber=str(medium['position']),tracknumber=str(track['position']),releasecountry=release.get('country',''),
                tracktotal=str(len(medium['tracks'])),disctotal=str(len(release['media'])))
            if (not all(matching.compare_tag(k,tags[k][0],v) is True for k,v in text.items())
                    or matching.title_relation(tags['title'][0],rec['title'])!='same'
                    or matching.compare_tag('artist',tags['artist'][0],matching.artist_credit(rec.get('artist-credit'))) is not True):
                return ''
            checks=identifiers.compare(codes,release,rec)
            checks.update(identifiers.credits(tags,release,track,rec))
            checks.update(edition_evidence.release_facts(release,tags))
            if (not all(checks.get(k)=='match' for k in ('isrc','barcode','musicbrainz_artistid',
                    'musicbrainz_albumartistid','musicbrainz_releasegroupid')) or any(v!='match' for v in checks.values())):
                return ''
            return target
    return ''


def short_track_placement(option, summary):
    return (option.get('short_track_exact') is True and compatible(option)
            and option.get('eligible') and option.get('joint_assignment')
            and option.get('slot_check')=='unopposed' and option.get('album_rank')==1
            and option.get('assignment_margin',0)>0 and not option.get('filename_conflicts')
            and not option.get('context_only') and not option.get('recording_fallback')
            and not option.get('manual_lookup') and not option.get('incomplete_artist_ids')
            and not option.get('type_alias') and not option.get('assignment_tied')
            and not any(summary.get(k) for k in ('incomplete','context_limited','conflicts'))
            and option.get('isrc_set_match') and option.get('explicit_recording')
            and all(option.get(k) for k in ('recording_match','edition_match','placement_match'))
            and option.get('title_relation')=='same' and option.get('duration_source')=='MusicBrainz release track'
            and all(v=='match' for v in option['identifiers'].values()))


def single_without_hit(option, tags, config, summary):
    """One complete single, independently corroborated when no hit qualified."""
    from .edition_evidence import compatible_dates
    codes = option['identifiers']
    date = tags.get('date') or []
    return (config.get('IDENTIFY_PROFILE') in ('balanced','permissive','best_match')
            and config.get('IDENTIFY_MUSICBRAINZ') == 'standard' and config.get('IDENTIFY_ACOUSTID')
            and not any(summary.get(k) for k in ('incomplete','conflicts','context_limited'))
            and option.get('confirmed_single') and option.get('acoustic_class') == 'Unavailable' and compatible(option)
            and not any(option.get(k) for k in ('manual_lookup','context_only','type_alias','recording_fallback',
                                                'filename_conflicts','incomplete_artist_ids','isrc_set_match'))
            and option.get('joint_assignment') and option.get('album_rank')==1
            and option.get('assignment_margin',0)>0
            and option['disc_count']==option['track_count']==option['disc']==option['position']==1
            and option['title_relation']=='same' and not tags.get('edition_version')
            and option['duration_source']=='MusicBrainz release track' and option['duration_delta_ms']<=250
            and {'title','artist','album','albumartist','date'} <= set(option['matched_fields'])
            and not tags.get('tracknumber') and option.get('placement_match')
            and [v.lower() for v in tags.get('musicbrainz_releasetrackid',[])] == [option['track_id']]
            and codes.get('barcode') == 'match'
            and len(date)==1 and compatible_dates([date[0],option['text']['date']])
            and all(codes.get(k)=='match' for k in ('isrc','musicbrainz_releasegroupid',
                                                    'musicbrainz_artistid','musicbrainz_albumartistid'))
            and all(status=='match' for status in codes.values()))


def total_scope(tags, medium, release):
    """Preserve wrong totals separately from a whole-release track count."""
    if not totals_conflict(tags,medium,release):
        return 'consistent'
    discs = len(release['media'])
    if any(len({matching.number_key(v) for v in tags.get(key,[]) if v})>1
           for key in ('tracktotal','disctotal')):
        return 'conflicting_counts'
    if any(matching.number_key(v) != str(discs) for v in tags.get('disctotal',[]) if v):
        return 'disc_conflict'
    total = tags.get('tracktotal') or []
    if (discs > 1 and len(total)==1 and total[0].strip().isascii() and total[0].strip().isdecimal()
            and matching.number_key(total[0]) == str(sum(len(d['tracks']) for d in release['media']))):
        return 'whole_release'
    return 'track_conflict'


def supported_total(option, tags, config, report, summary):
    """Only a fully pinned placement can distinguish album count from disc count."""
    if (option.get('total_scope') != 'whole_release' or not report
            or config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
            or config.get('IDENTIFY_MUSICBRAINZ') != 'standard'
            or any(summary.get(k) for k in ('incomplete','context_limited','conflicts'))
            or any(report.get(k) for k in ('incomplete','tied','collisions','order_breaks','competitors'))
            or report.get('focus') != option['track_id'] or report.get('margin',0)<=0
            or not option.get('unique_acoustic') or option.get('filename_conflicts')
            or option.get('identifier_disagreement') or option.get('incomplete_artist_ids')
            or option.get('context_only') or option.get('recording_fallback')
            or option.get('type_alias') or tags.get('edition_version')
            or option.get('duration_source') != 'MusicBrainz release track'
            or option.get('duration_delta_ms') is None or option['duration_delta_ms'] > 1000
            or option.get('title_relation') != 'same'
            or not compatible(dict(option,code_conflict=False,totals_conflict=False))
            or not {'title','artist','album','albumartist','date','discnumber','tracknumber'} <= set(option['matched_fields'])
            or any(v!='match' for v in option['identifiers'].values())
            or any(option['identifiers'].get(k)!='match' for k in ('isrc','musicbrainz_artistid'))):
        return False
    # Picard can save the recording UUID in TRACKID. The independent release
    # track UUID is still mandatory and must identify a different entity.
    if option['recording_id']==option['track_id'] or not explicit_recording(tags,option['recording_id']):
        return False
    return all([v.lower() for v in tags.get(k,[])] == [expected] for k,expected in (
        ('musicbrainz_albumid',option['release_id']),
        ('musicbrainz_releasetrackid',option['track_id']),('disctotal',str(option['disc_count']))))


def totals_conflict(tags, medium, release):
    for key,actual in (('tracktotal',len(medium['tracks'])),('disctotal',len(release['media']))):
        if any(matching.number_key(v)!=str(actual) for v in tags.get(key,[]) if v):
            return True
    return False

