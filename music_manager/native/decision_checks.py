"""Pure decision checks. No discovery, database access or registration."""
from math import isfinite

# Worker comparison budget only; historical witness replay keeps its original limit.
MAX_SHARED_RECORDINGS = 12


def recording_conflict(proof):
    """Keep contradictory observations disqualifying, including in older saved proofs."""
    fields = ('detail_status','duration_lookup','duration_observations','variants','browse_audit')
    if not isinstance(proof,dict) or any(not isinstance(proof.get(k,{}),dict) for k in fields):
        return True
    if any('conflict' in proof.get(k,{}).values() for k in ('detail_status','duration_lookup')):
        return True
    for observation in proof.get('duration_observations',{}).values():
        if not isinstance(observation,dict):
            return True
        nested = observation.get('release_observations',[])
        if (observation.get('verification') in ('metadata_conflict','duration_conflict')
                or observation.get('release_agreement') is False or not isinstance(nested,list)
                or any(not isinstance(row,dict) or not row.get('metadata_match')
                       or not row.get('duration_match') for row in nested)):
            return True
        separate = observation.get('independent_recording_ms')
        if separate is not None and separate != observation.get('recording_ms'):
            return True
    return (any(not isinstance(v,dict) or v.get('status')=='conflict'
                for v in proof.get('variants',{}).values())
            or any(not isinstance(v,dict) or v.get('conflict')
                   for v in proof.get('browse_audit',{}).values()))


def timing_supported(proof, *, maximum=250, advantage=1000):
    """Same inclusive boundaries for registration and historical comparisons."""
    if recording_conflict(proof):
        return False
    rows = proof['rows']
    target = proof['target']
    chosen = rows[target]
    return (chosen['delta'] <= maximum and chosen['isrc'] == 'Exact'
            and all(mid not in proof['slots'] and (
                row['isrc'] == 'Disjoint' or
                (row['isrc'] == 'Missing' and row['delta'] - chosen['delta'] >= advantage))
                for mid, row in rows.items() if mid != target))


def mixed_competitor_timing(proof):
    """Same ordinary timing limits; separately prove each distinct edition slot."""
    rows = proof.get('rows', {})
    target = proof.get('target')
    chosen = rows.get(target, {})
    slots = proof.get('slots', {})
    if (recording_conflict(proof) or not 2 <= len(rows) <= MAX_SHARED_RECORDINGS
            or set(rows) != set(proof.get('detail_status', {}))
            or any(v != 'complete' for v in proof['detail_status'].values())
            or proof.get('delayed') or proof.get('over_budget') or proof.get('catalog_conflict')
            or chosen.get('isrc') != 'Exact' or chosen.get('artist_match') is not True
            or chosen.get('title_match') != 'same' or proof.get('title_equivalence')
            or not measured(chosen.get('delta'))
            or chosen['delta'] > 250 or len(slots.get(target, [])) != 1):
        return False
    missing = excluded = False
    for mid,row in rows.items():
        if mid == target:
            continue
        if not measured(row.get('delta')):
            return False
        if mid in slots:
            if (row.get('isrc') != 'Disjoint' or row.get('slot_excluded') is not True
                    or len(slots[mid]) != 1 or slots[mid][0] == slots[target][0]):
                return False
            excluded = True
        elif row.get('isrc') == 'Missing':
            if row['delta'] - chosen['delta'] < 1000:
                return False
            missing = True
        elif row.get('isrc') != 'Disjoint':
            return False
    return missing and excluded


def measured(value):
    return type(value) in (float, int) and isfinite(value) and value >= 0


def timing_change(proof, expected, maximum, advantage):
    """Only the timing subcheck. Missing competitors must never disappear."""
    rows = proof.get('rows') or {}
    target = proof.get('target')
    if not target or not isinstance(rows, dict) or not isinstance(proof.get('slots'), dict):
        return 'Unavailable'
    if (recording_conflict(proof) or not expected or set(expected) != set(rows) or target not in rows
            or not 2 <= len(rows) <= MAX_SHARED_RECORDINGS or proof.get('delayed') or proof.get('over_budget')
            or any(not isinstance(r, dict) or not measured(r.get('delta'))
                   or r.get('isrc') not in ('Exact','Missing','Disjoint','Invalid','Overlapping')
                   for r in rows.values())):
        return 'Incomplete comparison'
    if not any(k != target and r['isrc'] == 'Missing' for k, r in rows.items()):
        return 'Outside timing scenario'
    before = timing_supported(proof)
    after = timing_supported(proof, maximum=maximum, advantage=advantage)
    if before == after:
        return 'Still passes timing' if before else 'Still fails timing'
    return 'New timing pass' if after else 'New timing failure'


def score_trial(score, tied, minimum):
    """Deliberately naive counterexample, never a worker selection path."""
    if not measured(score):
        return 'Unknown score'
    if score < minimum:
        return 'Below threshold'
    return 'Tied leaders' if tied else 'Proposed leader'



GATE_VERSION = 2
GATE_FIELDS = (
    'local_track_id','title_relation','version_conflict','assessment','explicit_ids','placement_match','edition_match',
    'track_id','release_id','credit_exception','incomplete_artist_ids','album_member_exception','album_hint_colon',
    'domestic_equivalent','whole_release_total','short_track_exact','single_without_hit','remix_exception',
    'structured_version_exception','isrc_set_match','isrc_corroborated','explicit_recording','acoustic_class',
    'shared_resolution','acoustic_block',
)
REPORT_FIELDS = ('release','focus','incomplete','tied','competing','rank','isolated','collisions',
                 'order_breaks','coverage','margin','separation','country_resolved','excluded_by')


def profile_inputs(facts):
    """Reject incomplete projections instead of treating absent exceptions as false."""
    if not isinstance(facts, dict) or facts.get('version') != GATE_VERSION:
        return None
    try:
        option, source, summary = facts['option'], facts['data'], facts['summary']
        if (not set(GATE_FIELDS) <= option.keys()
                or not {'recording','edition','position'} <= option['assessment'].keys()
                or not isinstance(summary['editions'], list)):
            return None
        for report in summary['editions']:
            if report != {'release':'other','incomplete':True} and not set(REPORT_FIELDS) <= report.keys():
                return None
        flags = (option['structured_version_exception'],option['filename_conflicts'],
                 source['filename']['conflicts'],source['identifiers']['invalid'],
                 source['disc_evidence']['incomplete'],source['disc_evidence']['skipped'],
                 summary['incomplete'],summary['conflicts'],summary['context_limited'])
        if not all(type(flag) is bool for flag in flags):
            return None
    except (KeyError, AttributeError, TypeError):
        return None
    return dict(option=option, data=source, summary=summary)


def profile_trial(snapshot, legacy, profile, automatic):
    """Replay a fixed proposal only. Never interpret a missing gate as permission."""
    from . import identification_policy as policy
    if profile=='best_match':
        return 'Unavailable', 'Use the Best match preview in Reviews to compare actual candidates.', None
    if snapshot is None:
        if not legacy:
            return 'Unavailable', 'No saved profile inputs.', None
        # Old gates have no original policy. Do not supply invented settings.
        return 'Unavailable', 'Historical profile inputs lack the original settings or decision stage.', None
    if not isinstance(snapshot, dict) or snapshot.get('version') != 1:
        return 'Unavailable', 'Unsupported snapshot version.', None
    stage = snapshot.get('stage')
    if stage in ('upstream', 'prerequisite', 'downstream') and not automatic:
        return 'Outside profile check', {
            'upstream':'No proposal reached this check.',
            'prerequisite':'An earlier catalog or identity check blocked this placement.',
            'downstream':'The proposal passed this check but was later rejected.',
        }[stage], None
    if stage != ('passed' if automatic else 'profile'):
        return 'Unavailable', 'Decision stage is inconsistent.', None
    settings = snapshot.get('settings')
    gates = profile_inputs(snapshot.get('gates'))
    if gates is None:
        return 'Unavailable', 'This history lacks complete versioned profile inputs.', None
    placement = snapshot.get('placement')
    if (not isinstance(settings, dict) or not isinstance(gates, dict)
            or not isinstance(placement, (tuple,list)) or not placement
            or placement[0] not in ('local','provider')
            or len(placement) != (2 if placement[0]=='local' else 3)
            or not all(isinstance(v,str) and v for v in placement)):
        return 'Unavailable', 'Incomplete saved proposal.', None
    try:
        for k in ('IDENTIFY_FILENAME_HINTS','IDENTIFY_FILENAME_REVIEW','IDENTIFY_REQUIRE_RECORDING',
                  'IDENTIFY_REQUIRE_EDITION','IDENTIFY_REQUIRE_POSITION'):
            if type(settings[k]) is not bool:
                raise ValueError
        for k in ('IDENTIFY_COVERAGE','IDENTIFY_MARGIN','IDENTIFY_CORROBORATION',
                  'IDENTIFY_DURATION_MS','IDENTIFY_GROUP_MS'):
            low, high = policy.RANGES[k]
            if type(settings[k]) is not int or not low <= settings[k] <= high:
                raise ValueError
        if settings['IDENTIFY_PROFILE'] not in policy.CHOICES['IDENTIFY_PROFILE']:
            raise ValueError
        original = policy.review_reason(settings, **gates)
        proposed = policy.review_reason({**settings,'IDENTIFY_PROFILE':profile}, **gates)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return 'Unavailable', 'Incomplete or incompatible profile evidence.', None
    if bool(original) == automatic:
        return 'Baseline differs', 'Current rules cannot reproduce the recorded profile outcome.', None
    if proposed:
        return ('Success would be held' if automatic else 'Still held'), proposed, None
    if automatic:
        return 'Success retained', 'Same saved proposal passes this profile.', tuple(placement)
    return 'New profile pass', original, tuple(placement)


def acoustic_requirement(status):
    """What if every first automatic decision required a completed acoustic lookup?"""
    if status == 'complete':
        return 'Retained by lookup rule'
    if status in ('too_short','disabled','cooldown','unavailable','not_configured'):
        return 'Held by lookup rule'
    return 'Unknown lookup status'


def combined_trial(facts, timing, profile, *, album_screen=False):
    """Screen one saved proposal. Never infer a new assignment or a catalog check."""
    def mapping(value):
        return value if isinstance(value, dict) else {}

    lead = mapping(facts.get('lead'))
    proof = mapping(facts.get('comparison'))
    required = mapping(facts.get('requirements'))
    if facts.get('transient') or facts.get('incomplete') or facts.get('search_gaps'):
        return 'Search incomplete'
    if not lead:
        return 'No saved proposal'
    if required.get('context_limited') or required.get('source_conflict'):
        return 'Source or album evidence limited'
    if lead.get('totals_conflict'):
        return {'whole_release':'Album count needs corroboration', 'disc_conflict':'Disc count differs',
                'track_conflict':'Track count differs'}.get(lead.get('total_scope'),'Unclassified count difference')
    if (lead.get('version_conflict') or lead.get('title_relation') == 'version difference') and not lead.get('remix_exception'):
        return 'Version unresolved'
    if proof.get('over_budget'):
        return 'Too many recordings'
    if not proof.get('target'):
        if facts.get('territory_check') and facts.get('territory_check') != 'equivalent':
            return 'Edition comparison unresolved'
        if lead.get('acoustic_class') == 'Unavailable' and not lead.get('single_without_hit'):
            return 'No acoustic support'
        return 'Outside shared comparison'
    if profile=='best_match':
        return 'Requires a new placement comparison'
    if profile not in ('balanced', 'permissive'):
        return 'Profile requires review'
    if any(not proof.get(key) or proof[key] != lead.get(field) for key,field in
           (('target','recording_id'), ('release','release_id'), ('track','track_id'))):
        return 'No linked placement'
    if recording_conflict(proof):
        return 'Incomplete or conflicting evidence'
    if proof.get('resolved'):
        return 'Already resolved recording'
    if lead.get('slot_check') != 'unopposed':
        return 'Position contested or unknown'
    if (facts.get('incomplete') is not False or required.get('source_conflict') is not False
            or proof.get('catalog_conflict') is not False or proof.get('delayed')
            or mapping(facts.get('replay')).get('version') != 1):
        return 'Incomplete or conflicting evidence'
    target = proof['target']
    if not isinstance(target, str):
        return 'Recording details incomplete'
    row = mapping(mapping(proof.get('rows')).get(target))
    slots = mapping(proof.get('slots')).get(target)
    if (not row or not isinstance(slots,list) or len(slots) != 1
            or slots[0] != [lead.get('disc'),lead.get('position')]):
        return 'Recording details incomplete'
    if row.get('artist_match') is not True or row.get('title_match') != 'same':
        return 'Recording credit or title differs'
    settings = mapping(mapping(facts.get('replay')).get('settings'))
    limit = settings.get('IDENTIFY_DURATION_MS')
    if (not measured(limit) or not measured(row.get('delta')) or row['delta'] > min(limit,1000)
            or settings.get('IDENTIFY_ACOUSTID') is not True or not measured(settings.get('IDENTIFY_ACOUSTID_MIN'))
            or facts.get('provider') != 'complete'
            or not album_screen and timing not in ('Still passes timing','New timing pass')):
        return 'Recording comparison still blocked'
    codes = mapping(lead.get('identifiers'))
    fields = lead.get('matched_fields')
    if (not all(lead.get(k) is True for k in ('eligible','isrc_set_match','recording_match',
                                              'placement_match','edition_match','explicit_recording'))
            or any(lead.get(k) for k in ('id_conflict','code_conflict','recording_conflict','mismatches',
                'incomplete_artist_ids','manual_lookup','context_only','filename_conflicts','type_alias',
                'recording_fallback','outside_tolerance','assignment_tied','conflicting_tags','remix_exception'))
            or codes.get('musicbrainz_artistid') != 'match' or codes.get('isrc') != 'match'
            or any(v != 'match' for v in codes.values())
            or lead.get('duration_source') != 'MusicBrainz release track'
            or not measured(lead.get('duration_delta_ms')) or lead['duration_delta_ms'] > 1000
            or not isinstance(fields,list) or not all(k in fields for k in
               ('artist','title','album','albumartist','date','discnumber','tracknumber','releasecountry'))):
        return 'Placement support incomplete'
    return 'Would recheck assignment'


def album_timing(proof, release_delta):
    """Only for a separately corroborated album. Never used by the ordinary timing rule."""
    if recording_conflict(proof):
        return ''
    rows = proof['rows']
    target = proof['target']
    chosen = rows[target]
    if (not measured(release_delta) or release_delta > 1000 or not 2 <= len(rows) <= 5
            or chosen['isrc'] != 'Exact' or chosen['title_match'] != 'same'
            or not chosen['artist_match'] or not measured(chosen['delta'])
            or chosen['delta'] > 1000 or len(proof['slots'].get(target, [])) != 1):
        return ''
    gaps = []
    for mid, row in rows.items():
        if mid == target:
            continue
        if (mid in proof['slots'] or row['isrc'] not in ('Disjoint','Missing')
                or not measured(row.get('delta'))):
            return ''
        if row['isrc'] == 'Missing':
            gaps.append(row['delta']-chosen['delta'])
    if gaps and chosen['delta'] == 0 and min(gaps) >= 500:
        return 'exact_recording'
    if gaps and release_delta <= 250 and min(gaps) >= 1000:
        return 'release_duration'
    return ''


def recommended_trial(facts, timing, baseline):
    """Screen held proposals using only linked, saved evidence. No new peer votes."""
    from .matching import title_relation
    if baseline not in ('Recording comparison still blocked','Recording credit or title differs'):
        return baseline
    proof = facts['comparison']
    lead = facts['lead']
    row = proof['rows'][proof['target']]
    if (row.get('artist_match') is not True or facts.get('provider') != 'complete'
            or not isinstance(facts['replay'].get('settings'),dict)
            or facts['replay']['settings'].get('IDENTIFY_MUSICBRAINZ') != 'standard'):
        return baseline
    if baseline == 'Recording credit or title differs':
        fields = facts.get('fields')
        titles = fields.get('title') if isinstance(fields,dict) else None
        if (row.get('title_match') != 'different' or not isinstance(titles,list) or len(titles)!=1
                or not isinstance(row.get('title'),str) or not isinstance(titles[0],str)
                or title_relation(titles[0],row['title']) != 'same'):
            return baseline
        changed = {**proof['rows'],proof['target']:{**row,'title_match':'same'}}
        trial = combined_trial({**facts,'comparison':{**proof,'rows':changed}},timing,'balanced')
        return 'Recheck title spelling and assignment' if trial=='Would recheck assignment' else trial
    if timing != 'Still fails timing' or not album_timing(proof, lead.get('duration_delta_ms')):
        return baseline
    if not isinstance(lead.get('identifiers'),dict) or any(lead['identifiers'].get(k)!='match' for k in
           ('barcode','musicbrainz_albumartistid','musicbrainz_releasegroupid')):
        return 'Placement support incomplete'
    if combined_trial(facts,timing,'balanced',album_screen=True) != 'Would recheck assignment':
        return baseline
    if measured(proof.get('peer_count')) and proof['peer_count'] < 2:
        return 'Insufficient independent album tracks'
    return 'Recheck independent album tracks'

