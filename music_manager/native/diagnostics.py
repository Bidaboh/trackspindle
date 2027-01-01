"""Decision observations only. Never used to rank, accept or reprocess audio."""
from . import acoustid

# Ordered precedence for legacy records and unstructured provider/policy failures.
RULES = (
    ('QUALITY_REVIEW', ('Quality',)),
    ('ACOUSTIC_TOO_MANY', ('more than four competing','more than eleven competing')),
    ('RECORDING_DETAILS_MISSING', ('tagged recording lacks complete',)),
    ('RECORDING_TITLE_CONFLICT', ('recording title differs',)),
    ('RECORDING_ARTIST_CONFLICT', ('recording artist differs',)),
    ('COMPETITOR_DURATION_MISSING', ('lacks complete recording',)),
    ('DURATION_ADVANTAGE_LOW', ('advantage',)),
    ('RECORDING_DURATION_MISMATCH', ('recording duration', 'within 250 ms')),
    ('RELEASE_DURATION_MISMATCH', ('release track must be within','release-track duration')),
    ('ACOUSTIC_NO_MATCH', ('no qualifying acoustic','no acoustic match','too short for a qualifying fingerprint')),
    ('COMPETITOR_ISRC_MISSING', ('lacks isrcs','missing competitor isrcs')),
    ('ACOUSTIC_SHARED', ('multiple recordings','fingerprint','unique acoustic','shared recording')),
    ('PROVIDER_INCOMPLETE', ('provider unavailable','acoustic provider was unavailable','acoustic provider requested','incomplete release','temporary provider','incomplete evidence','provider requested')),
    ('PROVIDER_NO_CANDIDATES', ('no candidates','no matching placement')),
    ('VERSION_CONFLICT', ('version','arrangement','remix')),
    ('ALBUM_ASSIGNMENT_AMBIGUOUS', ('assignment','tracklist','coverage','album positions')),
    ('EDITION_AMBIGUOUS', ('competing placement','competing edition','placements fit','separation')),
    ('TRACK_POSITION_CONFLICT', ('tracknumber','discnumber','track position','track totals')),
    ('ALBUM_TITLE_CONFLICT', ('different album','album title')),
    ('IDENTIFIER_CONFLICT', ('confirms all identifier','identifier conflict','identifier evidence','isrc','musicbrainz id')),
    ('CATALOG_CONFLICT', ('catalog','local placement','local exact')),
    ('POLICY_REVIEW', ('profile','settings','review everything','review policy')),
    ('INSUFFICIENT_METADATA', ('independent','corroboration','insufficient')),
    ('SOURCE_CONFLICT', ('conflicting','conflict')),
)
FIELDS = ('title','artist','album','albumartist','date','discnumber','tracknumber','releasecountry')
FLAGS = ('version_conflict','recording_conflict','id_conflict','placement_conflict','explicit_recording_conflict','code_conflict','identifier_disagreement','assignment_tied',
         'totals_conflict','outside_tolerance','recording_match','edition_match','placement_match',
         'isrc_set_match','shared_resolution','joint_assignment','assignment_waiting','eligible',
         'unique_acoustic','explicit_recording','conflicting_tags','isrc_corroborated',
         'context_only','incomplete_artist_ids','provisional_assignment','manual_lookup',
         'album_supported','domestic_equivalent','arrangement_suggestion','sparse_suggestion',
         'whole_release_total','short_track_exact','year_equivalent','copyright_label_hint','single_without_hit','country_equivalent','repeated_guest','confirmed_single','remix_exception','dateless_exact','structured_version_exception','release_event_date')
NUMBERS = ('score','duration_delta_ms','recording_delta_ms','release_track_delta_ms','provider_recording_delta_ms','disc','position','album_rank',
           'assignment_margin','disc_count','track_count','album_track_count','peer_count','source_track_total','source_disc_total')
CODES = {name for name, _ in RULES} | {'AUTOMATIC','MANUAL_RETURN','PLACEMENT_REQUIREMENTS',
        'INVALID_SOURCE_IDENTIFIER','BEST_MATCH_EVIDENCE_CHANGED','PLACEMENT_PREREQUISITE','RECORDING_SUPPORTED','FILENAME_CONFLICT','TIMING_MISSING',
        'COMPETITOR_ISRC_MISSING','FILENAME_DIFFERENCE','ALBUM_ASSIGNMENT_WAITING',
        'ACOUSTIC_CONFLICT','TAGGED_SLOT_UNSUPPORTED','RECORDING_AMBIGUOUS','CATALOG_ISRC_MISSING','NO_DECISION','OTHER'}
PROFILES = ('balanced','permissive','best_match','strict','custom','review')


# Before diagnostic codes, first outcomes stored the category produced by
# identification_stats.diagnose. These are labels, not free-text reasons.
# Ambiguous labels (for example, a duration with no measurement source) and
# unknown history must never inherit the live classifier's default.
HISTORICAL_FIRST_CODES = {
    'Album context limit': 'OTHER',
    'Systematic tag conflict': 'SOURCE_CONFLICT',
    'Temporary provider failure': 'PROVIDER_INCOMPLETE',
    'Search budget': 'PROVIDER_INCOMPLETE',
    'Incomplete evidence': 'PROVIDER_INCOMPLETE',
    'Conflicting claims': 'SOURCE_CONFLICT',
    'Review policy': 'POLICY_REVIEW',
    'No candidates': 'PROVIDER_NO_CANDIDATES',
    'Competing placements': 'EDITION_AMBIGUOUS',
    'Local placement comparison': 'CATALOG_CONFLICT',
    'Insufficient corroboration': 'INSUFFICIENT_METADATA',
    'Unresolved identifiers': 'IDENTIFIER_CONFLICT',
    'Conflicting disc or track totals': 'TRACK_POSITION_CONFLICT',
    'Acoustic recording disagreement': 'ACOUSTIC_CONFLICT',
    'Version difference': 'VERSION_CONFLICT',
    'Missing timing': 'TIMING_MISSING',
    'Multiple tag claims': 'SOURCE_CONFLICT',
    'Tied assignment': 'ALBUM_ASSIGNMENT_AMBIGUOUS',
    'Different album': 'ALBUM_TITLE_CONFLICT',
    'Different discnumber': 'TRACK_POSITION_CONFLICT',
    'Different tracknumber': 'TRACK_POSITION_CONFLICT',
    'Different artist': 'SOURCE_CONFLICT',
    'Different albumartist': 'SOURCE_CONFLICT',
    'Placement requirements': 'PLACEMENT_REQUIREMENTS',
    # Some categories were generated directly from a placement code.
    **{code.replace('_', ' ').capitalize(): code for code in CODES
       if code not in ('AUTOMATIC', 'NO_DECISION', 'QUALITY_REVIEW')},
}


def reason_code(reason):
    value = (reason or '').lower()
    if value.startswith('quality'):
        return 'QUALITY_REVIEW'
    return next((name for name, terms in RULES[1:] if any(t.lower() in value for t in terms)),
                'PLACEMENT_REQUIREMENTS')


def checks(option):
    result = dict(failed=[], missing=[], waiting=[], advisory=[])
    # Local conflicts block automatic selection even when corroboration is
    # absent. The diagnostic must not imply a contradictory catalog claim.
    local = option.get('local_comparison') if option.get('local_track_id') else None
    if isinstance(local, dict):
        statuses = set(local.values()) | set((option.get('identifiers') or {}).values())
        if 'missing' in statuses:
            result['missing'].append('INSUFFICIENT_METADATA')
        if statuses.intersection(('partial','unverified','multiple')):
            result['advisory'].append('INSUFFICIENT_METADATA')
        option = {**option,
                  'id_conflict':any(field.startswith('musicbrainz_') and state=='different'
                                    for field,state in local.items()),
                  'code_conflict':'different' in (option.get('identifiers') or {}).values(),
                  'mismatches':[field for field,state in local.items() if state=='different']}
    for key, code in (('assignment_tied','ALBUM_ASSIGNMENT_AMBIGUOUS'),
                      ('version_conflict','VERSION_CONFLICT'), ('totals_conflict','TRACK_POSITION_CONFLICT'),
                      ('invalid_identifiers','INVALID_SOURCE_IDENTIFIER'), ('id_conflict','IDENTIFIER_CONFLICT'), ('code_conflict','IDENTIFIER_CONFLICT'),
                      ('recording_conflict','ACOUSTIC_CONFLICT'), ('conflicting_tags','SOURCE_CONFLICT')):
        if key == 'code_conflict' and 'identifier_disagreement' in option:
            # The worker also blocks on totals through code_conflict. Report the
            # underlying position mismatch once, without inventing an ID failure.
            key = 'identifier_disagreement'
        if option.get(key):
            result['failed'].append(code)
    if option.get('title_relation') == 'version difference':
        result['failed'].append('VERSION_CONFLICT')
    if option.get('outside_tolerance'):
        result['failed'].append('RELEASE_DURATION_MISMATCH' if option.get('duration_source') == 'MusicBrainz release track'
                                else 'RECORDING_DURATION_MISMATCH')
    if option.get('duration_delta_ms') is None:
        result['missing'].append('TIMING_MISSING')
    if option.get('catalog_isrc') == 'Missing':
        result['missing'].append('CATALOG_ISRC_MISSING')
    for field in option.get('mismatches') or []:
        if field in ('discnumber','tracknumber'):
            result['failed'].append('TRACK_POSITION_CONFLICT')
        elif field == 'album':
            result['failed'].append('ALBUM_TITLE_CONFLICT')
        elif field in ('artist','albumartist'):
            result['failed'].append('SOURCE_CONFLICT')
    if option.get('slot_check') == 'contested':
        result['failed'].append('ALBUM_ASSIGNMENT_AMBIGUOUS')
    if option.get('assignment_waiting'):
        result['waiting'].append('ALBUM_ASSIGNMENT_WAITING')
    if option.get('slot_check') == 'incompatible':
        result['failed'].append('TAGGED_SLOT_UNSUPPORTED')
    if option.get('filename_conflicts'):
        dest = 'failed' if 'filename' in (option.get('automatic_block') or '').lower() else 'advisory'
        result[dest].append('FILENAME_DIFFERENCE')
    result['failed'] = list(dict.fromkeys(result['failed']))
    return result


def leader(options):
    return next((o for o in options if o.get('automatic_block')), None) or max(
        options, key=lambda o: o.get('score') or 0, default={})


SEARCH_GAPS = {
    'artist_browse':'Artist release list was incomplete or exceeded the search budget',
    'membership_limit':'Recording membership lookups left unexamined',
    'sparse_limit':'Sparse discovery exceeded the advisory budget',
    'sparse_advisory':'Sparse discovery results require manual comparison',
    'membership_changed':'Recording membership cache version changed',
    'peer_lookup':'Related recording search was incomplete',
    'page_budget':'Provider page budget reached',
    'recording_limit':'More than 64 candidate recordings',
    'result_limit':'Provider result limit reached',
    'page_drift':'Result count changed between pages',
    'duplicate_page':'Duplicate result identifiers',
    'invalid_page':'Incomplete or inconsistent result page',
    'invalid_response':'Invalid provider response',
    'invalid_recording_rows':'Recording search returned incomplete titles or artist credits',
    'short_track_credit':'Album artist credit missing for short-track comparison',
    'context_limit':'Additional related editions exceeded the comparison budget',
    'release_limit':'More than 96 possible editions',
    'arrangement_limit':'Additional arrangement suggestions exceeded the recording budget',
    'expired_membership':'An earlier release detail expired before comparison',
    'fallback_limit':'Additional recording memberships exceeded the fallback limit',
    'fallback_filtered':'Browse-conflicting recording memberships were not fully compared',
    'invalid_manifest':'Release detail failed validation',
    'missing_release':'Release no longer available',
    'assignment_budget':'Album comparison budget exhausted',
    'tracklist_shape':'Nonconsecutive disc or track positions',
    'lookup_failure':'Provider request did not finish',
    'rejected_release':'Release rejected before registration',
    'registration_changed':'Catalog or release changed during registration',
}


SHARED_CHECKS = ('complete_details','exact_target_codes','catalog_clear','ordinary_timing',
                 'album_timing','mixed_competitor_timing','verified_title_relation','two_independent_tracks','assigned_witnesses','unopposed','leading_assignment','complete_search')


def witness_counts(proof):
    """Count the same peers through the independent and final solves.

    The engine records 'assigned' by matching job, disc, position, recording
    and track against the final solve. Totals over eligible peers alone cannot
    establish which of the independent anchors survived.
    """
    anchors = proof.get('independent_assignments')
    neighbors = proof.get('neighbors')
    count = proof.get('independent_assigned_peer_count')
    if (not isinstance(anchors, dict) or not isinstance(neighbors, list)
            or type(count) is not int or count != len(anchors)):
        return None, None
    seen, positions, recordings, tracks = set(), set(), set(), set()
    assigned = 0
    for peer in neighbors:
        if not isinstance(peer, dict):
            return None, None
        job = peer.get('job')
        if not isinstance(job, str) or not job:
            return None, None
        if job not in anchors:
            if peer.get('anchor_assigned') is True:
                return None, None
            continue
        anchor = anchors[job]
        if (job in seen or not isinstance(anchor, dict) or peer.get('recording') is not True
                or peer.get('anchor_assigned') is not True
                or any(not isinstance(anchor.get(key), str) or not anchor[key] or peer.get(key) != anchor[key]
                       for key in ('disc','position','recording_id','track_id'))):
            return None, None
        position = (anchor['disc'], anchor['position'])
        if (position in positions or anchor['recording_id'] in recordings
                or anchor['track_id'] in tracks):
            return None, None
        seen.add(job)
        positions.add(position)
        recordings.add(anchor['recording_id'])
        tracks.add(anchor['track_id'])
        if type(peer.get('assigned')) is not bool:
            assigned = None
        elif assigned is not None:
            assigned += int(peer['assigned'])
    return (count, assigned) if len(seen) == count else (None, None)


def witness_report(proof, saved):
    """Project older observations without changing their recorded decisions."""
    checks = {key:saved[key] for key in SHARED_CHECKS if type(saved.get(key)) is bool}
    independent, assigned = witness_counts(proof)
    if checks or proof.get('track'):
        checks.update(two_independent_tracks=independent >= 2 if independent is not None else None,
                      assigned_witnesses=assigned >= 2 and assigned == independent if assigned is not None else None)
    return dict(checks=checks, independent=independent, assigned=assigned,
                unassigned=independent-assigned if assigned is not None else None)


def shared_checks(options, group):
    proof = group.get('acoustic_comparison') or {}
    if not proof.get('track'):
        return {}
    rows = proof.get('rows',{})
    selected = rows.get(proof['target'],{})
    option = next((o for o in options if not o.get('local_track_id') and o.get('track_id')==proof['track']
                   and o.get('release_id')==proof['release']),{})
    complete = bool(selected and not proof.get('delayed') and not proof.get('over_budget')
                    and set(rows)==set(proof.get('detail_status',{}))
                    and all(v=='complete' for v in proof.get('detail_status',{}).values()))
    result = dict(complete_details=complete, exact_target_codes=selected.get('isrc')=='Exact',
                  catalog_clear=not proof.get('catalog_conflict'),
                  leading_assignment=bool(option.get('joint_assignment') and option.get('album_rank')==1
                      and not option.get('assignment_tied') and option.get('assignment_margin',0)>0),
                  complete_search=not group.get('incomplete') and not group.get('context_limited'))
    if option.get('slot_check'):
        result['unopposed'] = option['slot_check']=='unopposed'
    if complete and proof.get('unknown_codes'):
        from .decision_checks import timing_supported, mixed_competitor_timing
        result.update(ordinary_timing=timing_supported(proof),album_timing=bool(proof.get('album_timing_check')),
                      mixed_competitor_timing=mixed_competitor_timing(proof))
    if proof.get('title_equivalence'):
        result['verified_title_relation'] = True
    return witness_report(proof, result)['checks']


def placement_explanation(options, summary, reason):
    # Explain the retained proposal after selection. Do not aggregate alternative
    # mismatches into a reason for this file or use a score to authorize a match.
    if summary.get('incomplete') or summary.get('temporary_provider'):
        gaps = [SEARCH_GAPS[k] for k in summary.get('search_gaps', {}) if k in SEARCH_GAPS]
        if gaps and not summary.get('temporary_provider'):
            return 'PROVIDER_INCOMPLETE', 'Incomplete evidence. ' + '. '.join(gaps) + '. ' + reason
        return None
    if not options:
        if reason == 'No matching placement found. Search by recording or release.':
            status = summary.get('acoustic_status')
            hint = {'too_short':'Audio is too short for fingerprint lookup.',
                    'disabled':'Acoustic lookup is disabled.',
                    'not_configured':'Acoustic lookup is not configured.',
                    'cooldown':'Acoustic lookup is cooling down.',
                    'unavailable':'Acoustic lookup was unavailable.'}.get(status)
            if hint:
                return 'PROVIDER_NO_CANDIDATES', 'No matching placement found. ' + hint + ' Search by recording or release.'
        return None
    if summary.get('profile')=='best_match':
        # The final gate inspected the actual winner. A different display
        # leader must never replace its reason, even if it ranks higher.
        stage = summary.get('replay_stage')
        if stage in ('profile','prerequisite'):
            code = reason_code(reason)
            if reason.startswith('Invalid source identifiers'):
                code = 'INVALID_SOURCE_IDENTIFIER'
            elif reason.startswith('Best match evidence changed'):
                code = 'BEST_MATCH_EVIDENCE_CHANGED'
            elif reason.startswith('Filename'):
                code = 'FILENAME_CONFLICT'
            elif code=='PLACEMENT_REQUIREMENTS':
                code = 'POLICY_REVIEW' if stage=='profile' else 'PLACEMENT_PREREQUISITE'
            detail = summary.get('best_match_review',{}).get('reason')
            return code, reason + ('. '+detail if detail and detail!=reason else '')
        result = summary.get('best_match_review')
        if result and not summary.get('catalog_agreement'):
            if result['status']=='recording':
                return 'RECORDING_SUPPORTED', result['reason']
            if result['status']=='incomplete':
                return 'PROVIDER_INCOMPLETE', result['reason']
            if reason_code(reason)=='PLACEMENT_REQUIREMENTS':
                return (checks(leader(options))['failed'] or ['PLACEMENT_PREREQUISITE'])[0], result['reason']
    if 'placements fit the evidence' in reason:
        viable = [o for o in options if o.get('eligible') and o.get('recording_id')
                  and o.get('release_id') and not o.get('local_track_id')]
        if len(viable) < 2:
            return None
        recordings = {o['recording_id'] for o in viable}
        editions = {o['release_id'] for o in viable}
        if len(recordings) > 1:
            shared = all(o.get('acoustic_class') in ('Shared','Dominant') for o in viable)
            code = 'ACOUSTIC_SHARED' if shared else 'RECORDING_AMBIGUOUS'
            return code, f'{len(recordings)} recordings fit. Compare versions and durations before choosing an edition.'
        if len(editions) > 1:
            return 'EDITION_AMBIGUOUS', (
                f'One recording fits {len(editions)} editions. Compare the release date, country and tracklist.')
        return 'ALBUM_ASSIGNMENT_AMBIGUOUS', 'One recording fits several positions. Compare disc and track numbers.'
    if reason not in ('No placement meets all tag, identifier, duration and release requirements',
                      'The placement needs independent recording or edition evidence',
                      'Recording, edition or placement evidence needs comparison',
                      'No placement confirms all identifier values together. Compare the saved identifiers.'):
        return None
    item = leader(options)
    if not item.get('release_id') or item.get('manual_lookup') or item.get('review_only_tracklist'):
        return None
    issues = []
    def add(code, label):
        issues.append((code, label))
    if item.get('id_conflict'):
        add('IDENTIFIER_CONFLICT', 'MusicBrainz IDs point elsewhere')
    if item.get('totals_conflict'):
        add('TRACK_POSITION_CONFLICT', {'disc_conflict':('the disc count differs; whole-release count and flattened ordinal align (requires comparison)'
                if (item.get('layout_evidence') or {}).get('source_position_matches') else 'the disc count differs'),
            'track_conflict':'the track count differs',
            'conflicting_counts':'multiple embedded totals disagree',
            'whole_release':'the track count fits the whole release but the position lacks confirmation'
            }.get(item.get('total_scope'),'disc or track totals differ'))
    mismatch = set(item.get('mismatches') or [])
    if mismatch & {'tracknumber','discnumber'}:
        add('TRACK_POSITION_CONFLICT', 'disc or track number differs')
    if item.get('identifier_disagreement'):
        statuses = (item.get('identifiers') or {}).values()
        add('IDENTIFIER_CONFLICT', 'identifier values disagree' if 'different' in statuses
            else 'identifier evidence is incomplete')
    if item.get('version_conflict') or item.get('title_relation') == 'version difference':
        sources = [label for key,label in (('tag','embedded title'),('filename','filename'),
                   ('recording','recording title')) if key in (item.get('version_sources') or [])]
        if item.get('version_conflict'):
            sources.append('version tag')
        add('VERSION_CONFLICT','version differs' + (' in ' + ' and '.join(sources) if sources else ''))
    if item.get('recording_conflict'):
        add('ACOUSTIC_CONFLICT','fingerprint points to another recording')
    if item.get('outside_tolerance'):
        release = item.get('duration_source') == 'MusicBrainz release track'
        add('RELEASE_DURATION_MISMATCH' if release else 'RECORDING_DURATION_MISMATCH',
            ('release track' if release else 'recording') + ' duration exceeds tolerance')
    elif item.get('duration_delta_ms') is None:
        add('TIMING_MISSING','duration is missing')
    if 'album' in mismatch:
        add('ALBUM_TITLE_CONFLICT','album title differs')
    if item.get('assignment_tied'):
        add('ALBUM_ASSIGNMENT_AMBIGUOUS','album placement is tied')
    if item.get('assignment_waiting'):
        proof = summary.get('acoustic_comparison') or {}
        if (proof.get('track') == item.get('track_id') and proof.get('target') == item.get('recording_id')
                and proof.get('release') == item.get('release_id') and proof.get('issues')):
            detail = proof['issues'][0]
            code = reason_code(detail)
            add('ACOUSTIC_SHARED' if code == 'PLACEMENT_REQUIREMENTS' else code,detail.rstrip('.'))
            trial=proof.get('conditional_assignment') or {}
            if trial.get('status')=='consistent':
                add('ALBUM_ASSIGNMENT_WAITING',f"{trial['matched']} independent album positions fit if this recording is confirmed")
            timing=proof.get('duration_observations',{}).get(proof.get('target'),{}).get('reconciliation',{})
            if timing.get('result')=='release only':
                add('RECORDING_DURATION_MISMATCH','release-track timing fits but recording timing needs confirmation')
        if item.get('slot_check') == 'contested':
            add('ALBUM_ASSIGNMENT_AMBIGUOUS','another file also claims this position')
        elif item.get('slot_check') == 'incompatible':
            add('TAGGED_SLOT_UNSUPPORTED','the tagged position lacks independent support')
        add('ALBUM_ASSIGNMENT_WAITING','album placement awaits recording confirmation')
    if not issues and mismatch:
        add('SOURCE_CONFLICT','embedded fields differ (' + ', '.join(sorted(mismatch)) + ')')
    if issues:
        return issues[0][0], 'Leading suggestion — ' + '. '.join(label[:1].upper()+label[1:] for _,label in issues) + '.'
    if reason.startswith('The placement needs independent'):
        if item.get('acoustic_class') in ('Shared','Dominant') and not item.get('recording_match'):
            return 'ACOUSTIC_SHARED','Several recordings match the fingerprint. Confirm the recording and edition.'
        if item.get('acoustic_class') == 'Unavailable' and not item.get('recording_match'):
            return 'INSUFFICIENT_METADATA','No qualifying acoustic match or embedded recording ID. Compare the release and track.'
        return 'INSUFFICIENT_METADATA','The suggestion needs independent support. Compare recording and release IDs with the tracklist.'
    return None


def observation(data, reason, options, choice=None):
    group = data.get('album_context') or {}
    proof = group.get('acoustic_comparison') or {}
    diagnostic = group.get('diagnostics') or {}
    lead = choice or leader(options)
    facts = checks(lead) if lead else dict(failed=[],missing=[],waiting=[],advisory=[])
    if choice and choice.get('best_match'):
        facts['advisory'] = sorted(set(facts['advisory'] + facts['failed']))
        facts['failed'] = []
    primary = reason_code(reason)
    if choice:
        primary = 'AUTOMATIC'
    elif reason.startswith('Quality'):
        primary = 'QUALITY_REVIEW'
    elif group.get('temporary_provider') or proof.get('delayed'):
        primary = 'PROVIDER_INCOMPLETE'
    elif proof.get('over_budget'):
        primary = 'ACOUSTIC_TOO_MANY'
    elif (group.get('placement_code') in CODES and group.get('decision')
          and reason in (group['decision'], 'Existing permanent file: ' + group['decision'])):
        primary = group['placement_code']
    elif primary == 'PLACEMENT_REQUIREMENTS':
        primary = reason_code(diagnostic.get('category'))
        if primary == 'PLACEMENT_REQUIREMENTS':
            primary = (facts['failed'] or [primary])[0] if options or diagnostic.get('alternatives') else 'PROVIDER_NO_CANDIDATES'
    if not choice and not reason.startswith('Quality') and (proof.get('unknown_codes') or any(
            mid != proof.get('target') and hit.get('isrc') == 'Missing'
            for mid,hit in proof.get('rows', {}).items())):
        facts['missing'].append('COMPETITOR_ISRC_MISSING')
    issues = [reason_code(v) for v in proof.get('issues', [])] if not choice else []
    if reason.startswith('Quality'):
        facts = dict(failed=[],missing=[],waiting=[],advisory=[])
        issues = []
    facts['additional'] = sorted(set(facts['failed'] + issues) - {primary, 'PLACEMENT_REQUIREMENTS'})
    tags = data.get('tags') or {}
    requirements = {key:lead[key] for key in FLAGS if type(lead.get(key)) is bool}
    requirements.update({key:group[key] for key in ('context_limited','incomplete','second_pass')
                         if type(group.get(key)) is bool})
    if options:
        for field in ('barcode','isrc','label','catalognumber'):
            requirements['invalid_'+field] = field in (data.get('identifiers') or {}).get('invalid',[])
        requirements['profile_evaluated'] = bool(group.get('gate_input'))
        requirements['album_compared'] = bool(group.get('editions'))
        requirements['source_conflict'] = bool(group.get('conflicts'))
    if proof:
        requirements.update({'acoustic_' + k:proof[k] for k in ('resolved','over_budget','catalog_conflict','delayed')
                             if type(proof.get(k)) is bool})
    from .identification_evidence import dimensions
    from .provider_report import decision
    values = dict(schema=1, provider_evidence=decision(data,group,not choice and primary!='QUALITY_REVIEW'),
                  evidence_dimensions=dimensions(lead,group), pass_reason=group.get('pass_reason'),arrangement_editions=group.get('arrangement_editions'), arrangement_hits=group.get('arrangement_hits'),
                  shared_checks=group.get('shared_checks',{}),
                  assignment_differences=group.get('assignment_differences',[]),
                  rejected_inputs=[dict(job=i.get('job'),note=i.get('note'),provisional=i.get('provisional')) for r in group.get('editions') or []
                                   if r.get('rank')==1 for i in r.get('issues',[])],
                  territory_check=group.get('territory_check'),
                  manifest_differences=group.get('manifest_differences',[]),
                  edition_comparison=group.get('edition_comparison',{}),
                  remaster_checks=[dict(r['remaster_check'],edition=r.get('release'))
                      for r in group.get('editions',[]) if r.get('remaster_check')],
                  registration=group.get('registration',{}), search_gaps=group.get('search_gaps', {}),
                  album_search=group.get('album_search',{}), fallback=group.get('fallback', {}), positive_comparisons=group.get('positive_comparisons',{}), membership_reuse=group.get('membership_reuse',{}), targeted_discovery=group.get('targeted_discovery',{}), frontier_work=group.get('frontier_work',{}), frontier_defects=group.get('frontier_defects',{}), sparse_discovery=group.get('sparse_discovery',{}), evidence_graph=group.get('evidence_graph',{}), profile=group.get('profile'), checks=facts, requirements=requirements,
                  missing_fields=[k for k in FIELDS if not tags.get(k)],
                  alternatives=diagnostic.get('alternatives', len(options)), policy=group.get('limits'), second_pass=group.get('second_pass'),
                  comparison=proof, recording_competition=group.get('recording_competition',{}), acoustic=acoustid.evidence(data.get('acoustid'))['scores'],
                  provider=group.get('acoustic_status'), incomplete=group.get('incomplete'),
                  transient=bool(group.get('temporary_provider')), album=[
                      dict({key:report[key] for key in ('release','rank','coverage','margin','separation',
                       'matched','provisional_count','potential_positions','potential_coverage','missing_tagged_track','collisions','order_breaks','tied','competing','incomplete','isolated')
                       if key in report}, collision_evidence=(report.get('best_match_inputs') or {}).get('collision_evidence',[])) for report in group.get('editions') or []],
                  family=(data.get('technical') or {}).get('format_family'),
                  lead={k:lead[k] for k in FLAGS+NUMBERS+('recording_id','release_id','track_id',
                        'evidence_recording_id','identifiers','matched_fields','mismatches','acoustic_class',
                        'slot_check','album_basis','version_sources','version_recording_title','version_evidence','remixer_evidence','mix_difference','duration_source','total_scope','remix_relation',
                        'title_relation','recording_fallback','type_alias','filename_conflicts','placement_timing','date_evidence','layout_evidence','text') if k in lead},
                  folder=data.get('original_folder'),
                  quality=(data.get('quality') or {}).get('lossless',{}).get('verdict') if
                          isinstance((data.get('quality') or {}).get('lossless'),dict) else None,
                  fields={k:tags[k] for k in FIELDS+('isrc',) if tags.get(k)})
    if not reason.startswith('Quality'):
        values['exceptions']=((choice or {}).get('best_match') or {}).get('exceptions',[])
        values['manifest_recovery']=group.get('manifest_recovery')
        gaps = group.get('search_gaps') or {}
        values['search_stop']=group.get('search_stop') or (
            'provider_wait' if group.get('temporary_provider') or group.get('provider_wait') else
            'fallback_limit' if 'fallback_limit' in gaps else 'sparse_limit' if 'sparse_limit' in gaps else
            'incomplete' if gaps or group.get('incomplete') else 'accepted' if choice else
            'no_candidates' if not options else 'unresolved')
        values['copy_comparison']=group.get('copy_comparison',{})
        hint=group.get('supported_recording') or group.get('provisional_recording') or {}
        values['recording_state']=('accepted' if choice else 'supported' if group.get('supported_recording')
                                   else 'provisional' if hint else 'unresolved')
        values['recording_hint']=hint.get('recording') if not choice else choice.get('recording_id')
        if choice and choice.get('best_match'):
            selected = choice.get('recording_id')
            report = next((v for v in group.get('editions',[]) if v.get('release')==choice.get('release_id')), {})
            members = (report.get('best_match_inputs') or {}).get('release_hits',[])
            if members and selected in members:
                values['rival_decisions'] = {mid:('different_slot_code_timing' if mid in members
                    else 'outside_selected_release') for mid in values['acoustic'] if mid!=selected}
        values['edition_state']=('unresolved' if not choice else 'inferred'
                if (choice.get('best_match') or {}).get('inferred') or (choice.get('best_match') or {}).get('edition_inferred')
                else 'explicit' if choice.get('edition_match') else 'accepted')
    if group.get('match_trace') and not reason.startswith('Quality'):
        values['match_trace'] = group['match_trace']
    if group.get('replay_policy') and not reason.startswith('Quality'):
        # A passed profile followed by a rejected registration is still a review.
        stage = group.get('replay_stage', 'upstream')
        if not choice and stage == 'passed':
            stage = 'downstream'
        values['replay'] = dict(version=1, stage=stage, settings=group['replay_policy'],
                                gates=group.get('gate_input'), placement=group.get('replay_position'))
    return dict(diagnostic=values, diagnostic_code=primary, diagnostic_engine=group.get('engine'))


def bind_review(review, job, local=None):
    """Pin the exact input at preparation, including deferred and automatic cases."""
    from .models import Evidence
    data = job.result.get('analysis') or {}
    policy = local.payload.get('identification_policy') if local else job.result.get('identification_policy')
    original = job.evidence_set.filter(kind='audio_analysis_v2').order_by('-pk').first()
    if original and original.payload.get('sha256') != data.get('sha256'):
        original = None
    # The audio observation precedes comparison. Reuse identical fields, and
    # keep only the subsequent changes and a list of the exact keys in use.
    base = original.payload if original else {}
    extra = {k:v for k,v in data.items() if k not in base or base[k]!=v}
    album = bool(local and 'album_context' in extra and 'album_context' in local.payload
                 and extra['album_context']==local.payload['album_context'])
    if album:
        extra.pop('album_context')
    saved = Evidence.objects.create(job=job,kind='review_analysis',payload={
        'review':str(review.pk), 'attempt':job.attempts, 'policy':policy,
        'base':original.pk if original else None, 'keys':list(data), 'extra':extra,
        'local':local.pk if local else None, 'album_from_local':album})
    # A staff return opens before the first worker attempt, without a local
    # comparison yet. Its protected source still needs an identity decision.
    purpose = 'identity' if local or review.diagnostic_code=='MANUAL_RETURN' else 'quality'
    review.diagnostic = {**(review.diagnostic or {}), 'review_evidence':{
        'attempt':job.attempts, 'record':saved.pk, 'purpose':purpose}}
    review.save(update_fields=['diagnostic'])


def review_inputs(review, *, preloaded=None):
    """Never borrow an earlier or later attempt's job result for history."""
    reference = (review.diagnostic or {}).get('review_evidence')
    unknown = ({}, {}, None, None)
    if reference is None and review.state=='pending' and review.job.state=='review':
        # Legacy active decisions still use the job checkpoint. Its unrelated
        # local evidence rows cannot be attributed to this case with certainty.
        result = review.job.result
        return result.get('analysis') or {}, {}, result.get('identification_policy'), None
    def valid_id(pk):
        return type(pk) is int and 0 < pk < 2**63
    if not isinstance(reference,dict) or not valid_id(reference.get('record')):
        return unknown
    evidence = review.job.evidence_set
    if preloaded is None:
        data = evidence.filter(kind='review_analysis',pk=reference['record']).values_list('payload',flat=True).first()
    else:
        entry = preloaded.get(reference['record'])
        if not entry or entry.job_id!=review.job_id or entry.kind!='review_analysis':
            return unknown
        data = entry.payload
    attempt = reference.get('attempt')
    initial_return = (type(attempt) is int and attempt==0 and review.diagnostic_code=='MANUAL_RETURN'
                      and reference.get('purpose')=='identity')
    if (not isinstance(data,dict) or data.get('review')!=str(review.pk)
            or not (valid_id(attempt) or initial_return)
            or type(data.get('attempt')) is not int or data['attempt']!=attempt
            or not isinstance(data.get('extra'),dict) or not isinstance(data.get('keys'),list)):
        return unknown
    ids = {k:data[k] for k in ('base','local') if data.get(k) is not None}
    if not all(valid_id(pk) for pk in ids.values()):
        return unknown
    saved = evidence.in_bulk(ids.values()) if preloaded is None else preloaded
    parts = {}
    for key,kind in (('base','audio_analysis_v2'),('local','local_identity')):
        entry = saved.get(ids.get(key))
        if key in ids and (not entry or entry.job_id!=review.job_id or entry.kind!=kind
                           or not isinstance(entry.payload,dict)):
            return unknown
        parts[key] = entry.payload if entry else {}
    if initial_return and parts['base'].get('return_source_checkpoint') is not True:
        return unknown
    inputs = {**parts['base'], **data['extra']}
    if data.get('album_from_local'):
        if 'album_context' not in parts['local']:
            return unknown
        inputs['album_context'] = parts['local']['album_context']
    if any(not isinstance(key,str) or key not in inputs for key in data['keys']):
        return unknown
    return {k:inputs[k] for k in data['keys']}, parts['local'], data.get('policy'), data['attempt']


def position(option):
    link = option.get('provider_link') or option
    if link.get('release_id') and link.get('track_id'):
        return ('provider', link['release_id'], link['track_id'])
    if option.get('local_track_id'):
        return ('local', option['local_track_id'])
    return None


RANK_LABELS = {
    'top': 'First', 'second': 'Second', 'lower': 'Below second',
    'manual_search': 'Manual search only', 'manual_unranked': 'Manually created placement',
    'unknown': 'Unavailable',
}


def agreement(selected, ranked):
    """Compare one approval with distinct original placements, never with search order."""
    if selected.get('method') == 'manual_local':
        return 'manual_unranked'
    key = position(selected)
    if not key:
        return 'unknown'
    seen = set()
    for candidate in ranked:
        if candidate.get('manual_lookup') or candidate.get('method') in ('manual_catalog','manual_local'):
            continue
        other = position(candidate)
        if not other or other in seen:
            continue
        if key == other:
            return 'top' if not seen else 'second' if len(seen) == 1 else 'lower'
        # Once there are two different predecessors every later match is
        # lower. Further duplicate suppression cannot change that result.
        if len(seen)<2:
            seen.add(other)
    return 'manual_search' if selected.get('manual_lookup') or selected.get('method')=='manual_catalog' else 'unknown'



# Guidance reads the saved decision only. Never infer approval from a recommendation.
REVIEW_STEPS = {
    'TRACK_POSITION_CONFLICT': ('Check the disc and track', 'Compare the printed numbering and track totals with the full edition. Check for a compilation or a different disc before choosing a placement.'),
    'ALBUM_TITLE_CONFLICT': ('Check the album', 'Compare the original album title and release date. A match for the song on another album does not establish this edition.'),
    'EDITION_AMBIGUOUS': ('Compare editions', 'Compare track order, date, country and release identifiers. Inspect neighboring tracks for evidence that separates the editions.'),
    'VERSION_CONFLICT': ('Identify the recording version', 'Compare the mix, remixer, live or remaster credits and play the source. Keep distinct versions separate.'),
    'COMPETITOR_DURATION_MISSING': ('Missing recording duration', 'Inspect the untimed competitor. A release track length cannot substitute for its recording duration.'),
    'RECORDING_DURATION_MISMATCH': ('Check the recording length', 'Compare the measured audio with the recording and release track separately. Check for a different edit or mix.'),
    'DURATION_ADVANTAGE_LOW': ('Compare competing recordings', 'Several lengths are too close to distinguish the recordings. Look for version credits or independent identifiers.'),
    'SOURCE_CONFLICT': ('Resolve conflicting source evidence', 'Check embedded identifiers against the source and the intended edition before selecting a track.'),
    'INSUFFICIENT_METADATA': ('More evidence needed', 'Look for a release identifier or compare the full track list with neighboring files.'),
    'ACOUSTIC_SHARED': ('Shared fingerprint', 'Compare all matching recordings and their versions. A shared fingerprint alone cannot select one.'),
    'ACOUSTIC_CONFLICT': ('Check conflicting audio', 'Play the source and compare the acoustic matches with the tagged artist and title.'),
    'PROVIDER_NO_CANDIDATES': ('No matching placement', 'Search by release ID or use manual identification if the edition is absent from the provider.'),
    'PROVIDER_INCOMPLETE': ('Incomplete search', 'Inspect the search limits and missing release data before retrying.'),
}


def review_step(review):
    if review.state != 'pending' or review.job.step != 'identity_review':
        return None
    facts = review.diagnostic if isinstance(review.diagnostic, dict) else {}
    def mapping(value):
        return value if isinstance(value, dict) else {}
    gaps = mapping(facts.get('search_gaps'))
    code = review.diagnostic_code
    heading, action = REVIEW_STEPS.get(code, ('Compare the evidence',
        'Inspect candidate differences and missing evidence before choosing a placement.'))
    if facts.get('transient') is True:
        heading, action = 'Earlier provider interruption', 'Check provider health before retrying this file.'
    elif code == 'PROVIDER_INCOMPLETE':
        if 'tracklist_shape' in gaps:
            heading, action = 'Incomplete track list', 'Inspect the release track list. Repeating the same search may return the same invalid data.'
        elif 'sparse_advisory' in gaps:
            heading, action = 'Suggestions only', 'Check the original album, version and position against each suggestion. These results need manual comparison.'
    proof = mapping(facts.get('comparison'))
    if not proof.get('competition_version'):
        proof = mapping(facts.get('recording_competition'))
    trial = mapping(proof.get('conditional_assignment'))
    sparse = mapping(facts.get('sparse_discovery'))
    extra = mapping(facts.get('checks')).get('additional')
    return dict(heading=heading, action=action,
                differences=[label for k,(label,_) in REVIEW_STEPS.items()
                             if isinstance(extra,list) and k in extra and k != code],
                gaps=[label for key,label in SEARCH_GAPS.items() if key in gaps],
                peers=trial.get('independent') if trial.get('status')=='consistent' else None,
                album_pages=sparse.get('album_pages'), cached=sparse.get('album_cache_hits'),
                groups=sparse.get('release_groups'), scoped=sparse.get('artist_scoped'),
                extended=sparse.get('extended_editions'),
                pages=sparse.get('artist_pages'), editions=sparse.get('new_editions'),
                candidates=sparse.get('new_candidates'), engine=review.diagnostic_engine)
