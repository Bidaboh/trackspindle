"""Versioned, source-bound decision evidence; no provider or database I/O.

This contract describes the decision inputs, not an alternate acceptance policy.
Only the ordinary live gates and locked catalog checks may authorize placement.
"""
import hashlib
import json

VERSION = 1
ENGINE = 83
AXES = ('recording', 'edition', 'position')
STATES = ('supported', 'text only', 'suggested', 'missing', 'different', 'unknown')
SCOPES = ('recording_audio', 'recording_comparison', 'recording_claim',
          'edition_claim', 'edition_equivalence', 'position_claim',
          'position_assignment', 'catalog_mapping', 'album_dependencies',
          'recording_name_equivalence','distinct_slot_comparison')
DEPENDENCIES = ('consensus_jobs', 'collision_peers', 'retained_anchors',
                'country_peers', 'catalog_basis')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def dimensions(choice, summary):
    """Separate positive claims from proof and expose unresolved dimensions."""
    if not choice:
        return dict(states={key:'unknown' for key in AXES}, scopes=[], dependent=False, recording_basis='unknown')
    assessment = choice.get('assessment') or {}
    states = {key:assessment.get(key) if assessment.get(key) in STATES else 'unknown'
              for key in AXES}
    proof = summary.get('acoustic_comparison') or {}
    scopes = []
    if choice.get('method') in ('exact_bytes','exact_pcm') or choice.get('unique_acoustic'):
        scopes.append('recording_audio')
    if (choice.get('shared_resolution') and proof.get('resolved')
            and proof.get('target') == choice.get('recording_id')
            and proof.get('track') == choice.get('track_id')
            and proof.get('release') == choice.get('release_id')):
        scopes.append('recording_comparison')
    if choice.get('remix_exception') or choice.get('structured_version_exception'):
        scopes.append('recording_name_equivalence')
    if choice.get('shared_basis') in ('slot_disjoint','slot_mixed'):
        scopes.append('distinct_slot_comparison')
    if choice.get('recording_match') or choice.get('identifiers',{}).get('isrc') == 'match':
        scopes.append('recording_claim')
    if choice.get('edition_match') or any(choice.get('identifiers',{}).get(k)=='match'
                                          for k in ('barcode','Disc ID','Sector table')):
        scopes.append('edition_claim')
    if choice.get('country_peers'):
        scopes.append('edition_equivalence')
    if choice.get('placement_match'):
        scopes.append('position_claim')
    if choice.get('joint_assignment'):
        scopes.append('position_assignment')
    if choice.get('local_track_id') or choice.get('catalog_basis'):
        scopes.append('catalog_mapping')
    if choice.get('consensus_jobs') or choice.get('retained_anchors') or choice.get('collision_peers') or summary.get('comparison_peer_jobs'):
        scopes.append('album_dependencies')
    dependent = bool(choice.get('best_match') or choice.get('copy_proof')
                     or any(choice.get(k) for k in DEPENDENCIES)
                     or any(choice.get(k) for k in ('provisional_assignment','short_track_exact',
                                                   'album_supported','context_only','manual_lookup',
                                                   'recording_fallback','arrangement_suggestion','remix_exception','dateless_exact'))
                     or choice.get('shared_basis') in ('slot_disjoint','slot_mixed')
                     or summary.get('frontier_exclusions') or summary.get('frontier_comparisons')
                     or choice.get('structured_version_exception') or choice.get('release_event_date')
                     or choice.get('album_member_exception') or choice.get('album_hint_colon'))
    basis = ('comparison' if 'recording_comparison' in scopes else
             'audio' if 'recording_audio' in scopes else
             'claim' if 'recording_claim' in scopes else 'unknown')
    return dict(states=states, scopes=scopes, dependent=dependent, recording_basis=basis)


def bind(choice, data, summary):
    """Bind the exact live hypothesis and consumed evidence to the source."""
    dependencies = {key:choice.get(key) for key in DEPENDENCIES if choice.get(key)}
    report = next((r for r in summary.get('editions', [])
                   if r.get('release') == choice.get('release_id')), None)
    if report:
        report = {k:report.get(k) for k in ('release','focus','rank','margin','separation',
                   'distinct_separation','coverage','collisions','order_breaks','tied','competing',
                   'isolated','incomplete','excluded_by','country_resolved','positions',
                   'protected_jobs','witnesses')}
        report['positions'] = [{k:v for k,v in p.items() if k not in ('name','input')}
                               for p in report['positions'] or []]
    route = choice.get('route_code')
    # Hash only inputs relevant to the selected placement, not mutable
    # review rankings, display annotations or unrelated provider results.
    selected = {key:choice.get(key) for key in (
        'recording_id','recording_uuid','release_id','track_id','local_track_id',
        'disc','position','text','manifest_key','route_code','shared_basis',
        'short_track_exact','assessment','identifiers','identifier_values',
        'duration_delta_ms','recording_delta_ms','provider_recording_delta_ms','release_track_delta_ms',
        'remix_exception','remix_relation','version_recording_title','version_sources','dateless_exact',
        'joint_assignment','assignment_margin',
        'assignment_tied','eligible','version_conflict','recording_conflict',
        'id_conflict','code_conflict','acoustic_block','automatic_block')}
    if choice.get('best_match'):
        selected.update(best_match=choice['best_match'], best_match_comparison=choice['best_match_comparison'],
                        best_match_manifests=choice['best_match_manifests'], technical=data.get('technical'),
                        path_claims=data.get('filename'), compared_fields=choice.get('matched_fields'),
                        differences=choice.get('mismatches'), version=choice.get('version_evidence'))
    if 'catalog_proof' in choice:
        # An empty lookup is material to revalidation, but it did not lend
        # an independent recording vote or create a placement dependency.
        selected['catalog_proof'] = choice['catalog_proof']
        selected['catalog_basis'] = choice.get('catalog_basis')
    if choice.get('structured_version_exception'):
        selected['structured_version'] = {k:choice.get(k) for k in (
            'structured_version_exception','structured_version_proof','structured_high_confidence')}
    if choice.get('release_event_date'):
        selected['release_event_date']=choice.get('date_evidence')
    if choice.get('album_member_exception') or choice.get('album_hint_colon'):
        selected['album_comparison'] = {k:choice.get(k) for k in (
            'album_member_exception','album_member','album_hint_colon','description_field',
            'original_mismatches','unique_acoustic','filename_conflicts')}
        selected['path_claims'] = data.get('filename')
    if choice.get('comparison_certificates'):
        selected['comparison_certificates'] = choice['comparison_certificates']
    if summary.get('discovery_inputs'):
        selected['discovery_inputs'] = summary['discovery_inputs']
    if summary.get('assignment_revision'):
        selected['assignment_revision'] = summary['assignment_revision']
    return dict(version=VERSION, route=route, **dimensions(choice,summary),
                dependency_counts={key:len(value) for key,value in dependencies.items()},
                acoustic_complete=(data.get('acoustid') or {}).get('status')=='complete',
                binding=digest(dict(source=data.get('sha256'), selected=selected,
                    claims=data.get('tags'), acoustic=data.get('acoustid'),
                    policy=summary.get('replay_policy'), dependencies=dependencies,
                    comparison=summary.get('acoustic_comparison') if choice.get('shared_resolution') else None,
                    assignment=report, **({'frontier_exclusions':summary['frontier_exclusions']}
                                         if summary.get('frontier_exclusions') else {}),
                    **({'membership_inputs':summary['membership_inputs']}
                       if summary.get('membership_inputs') else {}),
                    **({'frontier_comparisons':summary['frontier_comparisons'],
                        'comparison_peer_jobs':summary.get('comparison_peer_jobs',[])}
                       if summary.get('frontier_comparisons') else {}))))


def matches(choice, data, summary):
    saved = choice.get('decision_evidence')
    return isinstance(saved,dict) and saved == bind(choice,data,summary)


def independent_history(choice):
    """Additional deny-only guard for v1+ evidence; old history uses legacy replay."""
    saved = choice.get('decision_evidence')
    return (not choice.get('best_match') and isinstance(saved,dict) and saved.get('version') == VERSION
            and saved.get('dependent') is False and saved.get('route') == choice.get('route_code')
            and saved.get('dependency_counts') == {}
            and saved.get('acoustic_complete') is True
            and 'recording_audio' in saved.get('scopes',[]))
