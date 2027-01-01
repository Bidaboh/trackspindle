"""Installation policy for worker identification and prospective review actions."""

METHODS = {
    'IDENTIFY_WATCH': (True, 'Flag new evidence for pending identities', 'Mark affected pending identities when related evidence becomes available. No media changes.'),
    'IDENTIFY_WATCH_PROVIDER': (True, 'Watch provider recovery', 'Flag cases affected by a temporary outage when the provider returns.'),
    'IDENTIFY_WATCH_ALBUM': (True, 'Watch related albums', 'Flag relevant new album placements and local editions. With automatic reconsideration enabled, Best match can also recheck a pending position after album completion or a matching copy after edition regrouping. A new comparison can retain a file automatically.'),
    'IDENTIFY_WATCH_RULES': (True, 'Watch approved suggestions', 'Flag new scoped suggestions and recording links.'),
    'IDENTIFY_WATCH_RETRY': (False, 'Automatically reconsider pending identities', 'Opt in to ordinary processing of changed pending identities. Can result in automatic placement and normal media retention. At most one automatic retry per source job. Approvals and dismissals stay protected.'),
    'IDENTIFY_CATALOG': (True, 'Search established placements', 'Compare known tracklists, including confirmed local editions. Automatic matches require independent recording and edition support.'),
    'IDENTIFY_SECTIONS': (True, 'Compare audio sections', 'With local similarity enabled, compare short tracks or the start, middle and end. Extra decoding takes time. Edge silence affects suggestions only.'),
    'IDENTIFY_SEARCH_EFFORT': ('standard', 'Release search effort', 'For broad MusicBrainz fallback searches, Standard budgets 64 release comparisons and Thorough budgets 192. Best match can stop earlier when a broad search stops finding plausible placements. A small final set can finish in one extra pass. Exhaustive allows up to 48 continuations within 90 minutes. Unresolved placements go to review. Longer searches use more provider time. This setting leaves your identification profile unchanged.'),
    'IDENTIFY_SECOND_PASS': (True, 'Reconsider after related tracks', 'When nearby jobs are still processing, allow one extra identification pass before opening a review. Wait up to five minutes of scheduled delay. Standard MusicBrainz discovery and folder hints must be enabled for sibling waits. Best match can also resume a progressing release search without folder hints, subject to the selected search effort.'),
    'IDENTIFY_PROFILE': ('balanced', 'Identification profile', 'Balanced uses independent album evidence to resolve some shared recordings and minor edition or credit differences. Permissive widens suggestions only. Best match starts with Balanced and can automatically resolve minor differences, including a compatible edition when the original release is uncertain. Matching copies count once. Best match can compare identical audio against an occupied position and use the surrounding tracklist to distinguish editions, remasters and score credits. Exact IDs, unique audio and supporting tracks can correct a one-place numbering error. Unresolved performances or competing recordings at the same position still need review. After import, Best match can regroup inferred placements into a more complete edition with the same recordings and positions. Use Send back to review on the file page to correct a placement. Strict requires corroboration, filename agreement and a clear lead. Review everything requires human identity and quality decisions. Custom adds the limits below.'),
    'IDENTIFY_SIDECARS': (True, 'Local disc and playlist hints', 'Read bounded CUE, playlist and extraction log evidence beside the original file. Never open referenced files.'),
    'IDENTIFY_REQUIRE_RECORDING': (False, 'Custom · require recording support', 'Require independent recording evidence even if edition and position agree.'),
    'IDENTIFY_REQUIRE_EDITION': (False, 'Custom · require edition support', 'Require edition evidence even when the audio matches.'),
    'IDENTIFY_REQUIRE_POSITION': (False, 'Custom · require position support', 'Require position evidence beyond a suggested assignment.'),
    'IDENTIFY_CORROBORATION': (0, 'Custom · minimum evidence families', '0–3. Count independently supported recording, edition and position. Extra restrictions only.'),
    'IDENTIFY_COVERAGE': (0, 'Custom · minimum tracklist coverage (%)', '0–100. Zero allows incomplete albums without a coverage requirement. Positive values require a compared tracklist.'),
    'IDENTIFY_MARGIN': (0, 'Custom · minimum lead (points)', '0–50. Require separation from both another assignment and a competing edition with equal matched coverage. Zero adds no minimum.'),
    'IDENTIFY_GROUP_MS': (2000, 'Custom · tracklist tolerance (ms)', '0–10000. Only for joint comparisons. The separate automatic duration limit still applies.'),
    'IDENTIFY_EXACT_BYTES': (True, 'Exact file matches', 'Allow automatic placement for identical bytes with a single unconflicted catalog placement. Disabled matches still guard against conflicting editions.'),
    'IDENTIFY_EXACT_PCM': (True, 'Exact decoded audio', 'Allow a unique exact PCM match with independent edition tags and compatible duration. Conflicts still require review.'),
    'IDENTIFY_LOCAL_ACOUSTIC': (True, 'Similar recordings in this library', 'Compare local acoustic fingerprints for review suggestions. Similarity alone never selects an edition.'),
    'IDENTIFY_LOCAL_SIMILARITY': (88, 'Minimum local similarity (%)', '88–100. Raise this to show fewer near matches. The fingerprint index and exact audio checks stay intact.'),
    'IDENTIFY_MUSICBRAINZ': ('standard', 'Automatic MusicBrainz lookup', 'Control background searches and placement. Manual searches and explicitly approved release checks remain available.'),
    'IDENTIFY_FILENAME_HINTS': (True, 'Filename and folder hints', 'Use filenames and parent folders to fill search gaps and flag differences during discovery. Original evidence stays available.'),
    'IDENTIFY_ACOUSTID': (True, 'AcoustID lookup', 'Allow background fingerprint requests with your configured credential. Turning this off also excludes saved AcoustID hits from automatic discovery.'),
    'IDENTIFY_ACOUSTID_MIN': (80, 'Minimum AcoustID score (%)', '50–100. Only recording hits at or above this score can seed MusicBrainz discovery. This score does not establish a release.'),
    'IDENTIFY_DURATION_MS': (2000, 'Maximum duration difference (ms)', '0–5000. Above 2000 ms only corroborated provider IDs can use the extra tolerance. Exact PCM and text matches stay capped at 2000 ms. Identical bytes are unaffected. With a limit of at least 2000 ms, Best match can accept an MP3 up to 2500 ms apart when recording, release and track IDs, album codes and other tracks agree.'),
    'IDENTIFY_FILENAME_REVIEW': (False, 'Require review for filename conflicts', 'When filename hints are enabled, send automatic MusicBrainz matches with filename discrepancies to review.'),
}
ACTIONS = {
    'IDENTITY_REVIEW_ACTION': ('review', 'Unresolved identity', 'When discovery has one valid MusicBrainz release, optionally include every track on it for comparison. A person still chooses the placement.'),
    'QUALITY_REVIEW_ACTION': ('review', 'Quality reviews', 'Apply to identified raw audio with a validated scan that would otherwise need quality review. Playback only allows Jellyfin retention and never grants lossless eligibility.'),
    'QUALITY_SUSPICIOUS_ACTION': ('inherit', 'Suspicious audio', 'Override the quality action for a validated SUSPICIOUS verdict.'),
    'QUALITY_TRANSCODED_ACTION': ('inherit', 'Transcoded audio', 'Override the quality action for a validated TRANSCODED verdict.'),
    'QUALITY_TECHNICAL_ACTION': ('inherit', 'Below lossless technical requirements', 'Override the quality action when validated audio falls short of the sample rate or effective precision requirement.'),
}
FIELDS = {**METHODS, **ACTIONS}
RANGES = {'IDENTIFY_CORROBORATION': (0,3), 'IDENTIFY_COVERAGE': (0,100),
          'IDENTIFY_MARGIN': (0,50), 'IDENTIFY_GROUP_MS': (0,10000), 'IDENTIFY_LOCAL_SIMILARITY': (88, 100), 'IDENTIFY_ACOUSTID_MIN': (50, 100),
          'IDENTIFY_DURATION_MS': (0, 5000)}
QUALITY = {'review': 'Send to review', 'playback_only': 'Approve playback only'}
CHOICES = {
    'IDENTIFY_SEARCH_EFFORT': {'standard':'Standard','thorough':'Thorough','exhaustive':'Exhaustive'},
    'IDENTIFY_PROFILE': {'strict':'Strict','balanced':'Balanced','permissive':'Permissive',
                         'best_match':'Best match','review':'Review everything','custom':'Custom'},
    'IDENTIFY_MUSICBRAINZ': {'standard': 'Standard discovery and matching',
        'ids': 'Only look up embedded release IDs', 'suggest': 'Search for suggestions only',
        'off': 'Disable background MusicBrainz lookup'},
    'IDENTITY_REVIEW_ACTION': {'review': 'Review matching candidates', 'expand': 'Include the full release tracklist'},
    'QUALITY_REVIEW_ACTION': QUALITY,
    **{k: {'inherit': 'Use quality review setting', **QUALITY} for k in ACTIONS if ACTIONS[k][0] == 'inherit'},
}


def snapshot(config):
    return {k: config.get(k, spec[0]) for k, spec in FIELDS.items()}


def playback_rule(config, analysis, asset):
    """Return a reason-specific rule only for the actual validated source."""
    if config.get('IDENTIFY_PROFILE') == 'review':
        return None
    if (not analysis or analysis.get('sha256') != asset.sha256 or analysis.get('scanner_error')
            or asset.quality.get('publication_derivative')):
        return None
    basis = (analysis.get('quality') or {}).get('lossless') or {}
    verdict = basis.get('verdict')
    if (basis != asset.quality.get('lossless') or basis.get('scan_validated') is not True
            or basis.get('album_eligible') is not False
            or (analysis.get('scanner') or {}).get('transcode_verdict') != verdict):
        return None
    if verdict in ('SUSPICIOUS', 'TRANSCODED'):
        key = 'QUALITY_' + verdict + '_ACTION'
    elif verdict in ('GENUINE', 'INCONCLUSIVE') and basis.get('eligibility_reason') in (
            'BELOW_SAMPLE_RATE_MINIMUM', 'INSUFFICIENT_EFFECTIVE_PRECISION'):
        key = 'QUALITY_TECHNICAL_ACTION'
    else:
        return None
    rule = key if config.get(key, 'inherit') != 'inherit' else 'QUALITY_REVIEW_ACTION'
    if config.get(rule) == 'playback_only':
        return {'rule': rule, 'verdict': verdict, 'reason': basis.get('eligibility_reason'),
                'action': 'playback_only'}
    return None


def limits(config):
    profile = config.get('IDENTIFY_PROFILE','balanced')
    duration = config.get('IDENTIFY_DURATION_MS',2000)
    if profile == 'custom':
        return dict(families=config.get('IDENTIFY_CORROBORATION',0),
                    coverage=config.get('IDENTIFY_COVERAGE',0), lead=config.get('IDENTIFY_MARGIN',0),
                    tolerance=config.get('IDENTIFY_GROUP_MS',2000))
    strict = profile=='strict'
    return dict(families=2 if strict else 0, coverage=0, lead=2 if strict else 0,
                tolerance=min(duration,1000) if strict else max(duration,5000) if profile=='permissive' else duration)


def assess_local(options, data, policy):
    """Use saved source evidence for catalog suggestions and worker proposals alike."""
    from . import identification_routes, identifiers, matching
    if not options:
        return
    codes = identifiers.claims(data['tags'])
    hits = identification_routes.recording_hits(policy, data)
    hints = (data.get('filename') or {}) if policy.get('IDENTIFY_FILENAME_HINTS', True) else {}
    tolerance = min(2000, policy.get('IDENTIFY_DURATION_MS', 2000))
    hint_names = {'tracknumber':'track', 'discnumber':'disc', 'date':'year'}
    for option in options:
        option['invalid_identifiers'] = codes['invalid']
        # Catalog facts describe agreement only. local_block still requires provider
        # evidence for any multi-valued identifier, including an exact local set.
        option['code_conflict'] = bool(set(codes['multiple']) - {'isrc'})
        recording = option.get('evidence_recording_id')
        option['recording_conflict'] = bool(recording and hits and recording not in hits)
        if hits and not recording:
            option.setdefault('identifiers', {})['AcoustID recording'] = 'missing'
        delta = option.get('duration_delta_ms')
        option['outside_tolerance'] = bool(not option.get('exact_bytes') and
                                           delta is not None and delta > tolerance)
        recording_title = option.get('version_recording_title','')
        relation, sources = matching.compare_titles(data['tags'], hints, option['text']['title'], recording_title)
        option['title_relation'] = relation
        from .version_evidence import observe
        option['version_evidence'] = observe(data['tags'],hints,option['text']['title'],recording_title,option['text'].get('album',''))
        if sources or option.get('version_conflict'):
            option['version_sources'] = sources
        if hints:
            option['filename_conflicts'] = [
                key for key, value in option['text'].items()
                if matching.compare_tag(key, hints.get(hint_names.get(key, key)+'_hint'), value) is False]
        assess(option, data)
    from .catalog_agreement import annotate_placements
    annotate_placements(options, data, policy)
    compare_facts(options, codes)


def facts_current(choice, current, data):
    """An explicit decision accepts the comparison that was actually shown."""
    from .identifiers import claims
    codes = claims(data['tags'])
    compare_facts([current], codes)
    saved = choice.get('compared_facts', {})
    fresh = current['compared_facts'].copy()
    # Older comparisons never captured a track override. They remain usable
    # only while no such selection exists. Keep all prior recording checks.
    if 'track_isrc' not in saved and fresh['track_isrc'][2] is None:
        fresh.pop('track_isrc')
        if 'isrc' not in saved and 'isrc' not in codes and 'isrc' not in codes['multiple']:
            fresh.pop('isrc')
    return saved == fresh


def _track_isrc_rows(track_ids):
    """Bind the selected track fact and its precedence over recording facts."""
    from django.db.models import Exists, OuterRef
    from .models import MetadataFact
    from .identification_evidence import digest
    ids = list({pk for pk in track_ids if pk})
    selected = MetadataFact.objects.filter(selected=True, field='isrc')
    protected = selected.filter(recording_id=OuterRef('track__recording_id'), manual=True)
    for start in range(0, len(ids), 500):
        rows = selected.filter(track_id__in=ids[start:start+500]).annotate(
            recording_manual=Exists(protected)).values_list(
                'track_id', 'values', 'pk', 'manual', 'rights', 'recording_manual')
        for track, values, pk, manual, rights, recording_manual in rows:
            yield str(track), [pk, digest(values), manual, rights, recording_manual and not manual], values


def track_isrc_stamps(track_ids):
    return {track:stamp for track, stamp, _ in _track_isrc_rows(track_ids)}


def compare_track_isrc(options, codes, *, key='local_track_id'):
    """Keep placement overrides separate from evidence for the recording."""
    from . import identifiers
    from .metadata_fields import safe_display
    selected = {track:(stamp, values) for track, stamp, values in
                _track_isrc_rows(o.get(key) for o in options)}
    wanted = identifiers.claimed(codes, 'isrc')
    for option in options:
        if not option.get(key):
            continue
        track = str(option[key])
        stamp, values = selected.get(track, (None, []))
        option.setdefault('compared_facts', {})['track_isrc'] = ['track_id', track, stamp]
        manual = bool(stamp and stamp[2])
        superseded = bool(stamp and stamp[4])
        allowed = bool(stamp and stamp[3] == 'allowed')
        effective = allowed and not superseded
        relation = ('Missing' if stamp is None else 'Invalid' if 'isrc' in codes.get('invalid', [])
                    else identifiers.recording_codes(wanted, values) if wanted else 'No source')
        option['track_isrc'] = dict(values=[safe_display(v) or 'Withheld' for v in values],
            relation=relation, manual=manual, allowed=allowed, superseded=superseded, effective=effective)
        option['track_isrc_conflict'] = effective and relation != 'No source' and relation != 'Exact'
        if option['track_isrc_conflict'] and 'assessment' in option:
            option['assessment']['recording'] = 'different'


def compare_facts(options, codes):
    from . import identifiers
    from .identification_evidence import digest
    # Selected catalog facts describe the review. They cannot supply extra
    # corroboration to an automatic profile or replace the locked catalog checks.
    from .models import MetadataFact
    from .metadata_fields import safe_display
    for key, subject, column in (('recording_uuid', 'recording_id', 'isrc'),
                                 ('edition_uuid', 'edition_id', 'barcode'),
                                 ('edition_uuid', 'edition_id', 'label'),
                                 ('edition_uuid', 'edition_id', 'catalognumber')):
        if column != 'isrc' and column not in codes and column not in codes['multiple']:
            continue
        ids = list({o[key] for o in options})
        facts = {}
        comparisons = {}
        revisions = {}
        protected = set()
        for start in range(0, len(ids), 500):
            rows = MetadataFact.objects.filter(selected=True, field=column,
                **{subject+'__in': ids[start:start+500]}).values_list(subject, 'values', 'manual', 'pk', 'rights')
            for pk, values, manual, fact_id, rights in rows:
                revisions[str(pk)] = [fact_id, digest(values), manual, rights]
                if column == 'isrc':
                    relation = identifiers.recording_codes(identifiers.claimed(codes, column), values)
                    comparisons.setdefault(str(pk), set()).add(relation)
                    if manual:
                        protected.add(str(pk))
                known = {identifiers.canonical(column, v) for v in values or []} - {''}
                if column == 'barcode':
                    known = {v.zfill(13) for v in known}
                previous = facts.get(str(pk), (set(), []))[1] if column == 'isrc' else []
                facts[str(pk)] = (known, list(dict.fromkeys(previous + [safe_display(v) or 'Withheld' for v in values or []])))
        for option in options:
            # Bind absence as well. A newly selected code can contradict a
            # previously missing one without changing the track or its title.
            option.setdefault('compared_facts', {})[column] = [subject, option[key], revisions.get(option[key])]
            known, saved = facts.get(option[key], (set(), []))
            if column == 'isrc':
                option.setdefault('identifier_values', {})[column] = saved
                option['catalog_isrc_manual'] = option[key] in protected
                if column not in codes and column not in codes['multiple']:
                    continue
            if column == 'isrc' and column in codes['multiple']:
                results = comparisons.get(option[key], {'Missing'})
                relation = next(iter(results)) if len(results) == 1 else 'Inconsistent'
                if column in codes['invalid']:
                    relation = 'Invalid'
                option['catalog_isrc'] = relation
                option['catalog_isrc_state'] = identifiers.recording_evidence(relation)
                status = {'Exact':'match', 'Missing':'missing', 'Disjoint':'different',
                          'Overlapping':'partial', 'Inconsistent':'different'}.get(relation, 'unverified')
                if status in ('partial', 'unverified'):
                    option['code_conflict'] = True
            elif column in codes['multiple']:
                # Selected catalog facts have no authoritative label pairing.
                status = 'unverified'
            else:
                status = 'missing' if not known else 'match' if codes[column] in known else 'different'
            if status != 'match':
                option.setdefault('identifier_values', {})[column] = saved
            option.setdefault('identifiers', {})[column] = status
            if status == 'different':
                option['code_conflict'] = True
                option.setdefault('assessment', {})['recording' if column == 'isrc' else 'edition'] = 'different'
    compare_track_isrc(options, codes)


def assess(option, data):
    tags = data['tags']
    fields = set(option.get('matched_fields',[]))
    if option.get('local_track_id'):
        fields = set(tags)-set(option.get('conflicts',[]))
    codes = option.get('identifiers',{})
    # Catalog facts are separate from provider corroboration, even if reassessed.
    provider = not option.get('local_track_id')
    sound = (option.get('method') in ('exact_pcm','exact_bytes') or option.get('recording_match')
             or option.get('unique_acoustic') or (provider and codes.get('isrc')=='match'))
    edition = bool(option.get('consensus_jobs')) or option.get('edition_match') or (provider and any(
        codes.get(k)=='match' for k in ('barcode','Disc ID','Sector table'))) or all(k in fields and tags.get(k) for k in ('album','albumartist','date'))
    position = option.get('placement_match') or (option.get('single_medium') and 'tracknumber' in fields) or all(k in fields and tags.get(k) for k in ('discnumber','tracknumber'))
    result = {'recording':'supported' if sound else 'text only' if tags.get('title') and 'title' in fields else 'missing',
              'edition':'supported' if edition else 'missing',
              'position':'supported' if position else 'suggested' if option.get('joint_assignment') else 'missing'}
    conflicts = set(option.get('mismatches',[]))
    if ('title' in conflicts or codes.get('isrc')=='different' or option.get('recording_conflict')
            or option.get('track_isrc_conflict')
            or option.get('version_conflict') or option.get('title_relation') == 'version difference'):
        result['recording']='different'
    if conflicts.intersection(('album','albumartist','date','releasecountry')) or any(
            v=='different' for k,v in codes.items() if k!='isrc'):
        result['edition']='different'
    if conflicts.intersection(('tracknumber','discnumber')) or option.get('totals_conflict'):
        result['position']='different'
    option['assessment']=result
    return result


def source_path_conflict(option, data):
    fields = data['filename']['conflicts']
    # Profile previews store a boolean after applying this candidate's evidence.
    if option.get('folder_year_match') == 'original' and isinstance(fields, list):
        return bool(set(fields) - {'date'})
    return bool(fields)


BALANCED_PROFILES = ('balanced', 'permissive', 'best_match')


def review_reason(policy, option, data, summary):
    profile = policy['IDENTIFY_PROFILE']
    if profile=='review':
        return 'Review everything requires a manual placement'
    if option.get('domestic_equivalent') and profile not in BALANCED_PROFILES:
        return 'This profile requires review of equivalent editions in the same country'
    if (option.get('whole_release_total') or option.get('single_without_hit') or option.get('short_track_exact')) and profile not in BALANCED_PROFILES:
        return 'This profile requires review of the corroborated placement'
    if (option.get('remix_exception') or option.get('structured_version_exception')) and profile not in BALANCED_PROFILES:
        return 'This profile requires matching remix descriptions'
    if option.get('isrc_set_match'):
        if profile not in BALANCED_PROFILES:
            return 'This profile requires review of multiple ISRCs'
        if not (option.get('isrc_corroborated') or option.get('shared_resolution') or option.get('short_track_exact')):
            if option.get('acoustic_block'):
                return option['acoustic_block']
            if option.get('explicit_recording') is False:
                return 'The ISRC sets match but the embedded recording ID is missing or ambiguous.'
            if option.get('acoustic_class') in ('Shared', 'Dominant'):
                return 'Multiple recordings qualify acoustically. Independent evidence did not resolve every alternative.'
            if option.get('acoustic_class') == 'Unavailable':
                return 'The ISRC sets match but no qualifying acoustic recording is available.'
            return 'The ISRC sets match. Confirm the recording ID and unique acoustic match.'
    if (not option.get('local_track_id') and option.get('acoustic_class') in ('Shared','Dominant')
            and not option.get('shared_resolution')):
        return option.get('acoustic_block') or 'Multiple acoustic recordings qualify. Compare the unresolved alternatives.'
    if (option.get('album_member_exception') or option.get('album_hint_colon')) and profile not in BALANCED_PROFILES:
        return 'This profile requires matching album credits and descriptions'
    if option.get('credit_exception') == 'partial' and profile not in BALANCED_PROFILES:
        return 'This profile requires complete track artist credits'
    if profile == 'strict' and option.get('incomplete_artist_ids'):
        return 'Strict identification requires complete track artist identifiers'
    if summary.get('context_limited') and not (option.get('placement_match') and option.get('edition_match')
            or option.get('local_track_id') and profile!='strict'):
        return 'Album evidence window incomplete'
    if summary.get('incomplete') and (profile=='strict' or not option.get('local_track_id')):
        return 'Incomplete identification evidence. Inspect available alternatives.'
    if summary.get('conflicts'):
        return 'Conflicting source or duplicate placement evidence'
    if option.get('version_conflict'):
        return 'Embedded version differs from the proposed recording'
    if option.get('title_relation')=='version difference':
        return 'Conflicting version descriptions'
    if policy['IDENTIFY_FILENAME_HINTS'] and (profile=='strict' or
            (not option.get('local_track_id') and policy['IDENTIFY_FILENAME_REVIEW'])):
        if source_path_conflict(option, data) or option.get('filename_conflicts'):
            return 'Filename or folder claims differ'
    if profile=='custom':
        for family in ('recording','edition','position'):
            if policy.get('IDENTIFY_REQUIRE_'+family.upper()) and option['assessment'].get(family)!='supported':
                return 'Custom profile requires independent '+family+' evidence'
    thresholds = limits(policy)
    if list(option['assessment'].values()).count('supported') < thresholds['families']:
        return 'Insufficient independent evidence under the selected profile'
    if profile=='strict' and (data['identifiers']['invalid'] or data['disc_evidence']['incomplete']
            or data['disc_evidence']['skipped']):
        return 'Strict identification requires valid and complete source evidence'
    reports = summary.get('editions',[])
    if reports:
        report = next((r for r in reports if r['release']==option.get('release_id')),None)
        if not report or report.get('incomplete') or report['focus']!=option.get('track_id') or report['tied'] or report.get('excluded_by') or (report['competing'] and not report.get('country_resolved')):
            return 'Tracklist evidence is unresolved or differs from the proposed placement'
        if len(reports)>1 and report['rank']!=1:
            return 'A competing edition ranks higher in the album comparison'
        if (report['collisions'] or report['order_breaks']) and not report.get('isolated') or summary['conflicts']:
            return 'Conflicting album positions need review'
        if report['coverage'] < thresholds['coverage']:
            return 'Tracklist coverage is below the selected minimum'
        separation = report.get('distinct_separation', report['separation'])
        if report['margin'] < thresholds['lead'] or (
                separation is not None and separation < thresholds['lead']):
            return 'Too little separation between competing placements'
    elif thresholds['coverage'] or thresholds['lead'] and profile=='custom':
        return 'This profile requires a measured tracklist comparison'
    return ''

