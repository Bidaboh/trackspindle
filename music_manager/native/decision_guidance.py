"""Describe recorded checks. No counterfactual here is placement authority."""
from .diagnostics import CODES, SEARCH_GAPS

EVIDENCE = {
    'ALBUM_ASSIGNMENT_AMBIGUOUS':'independent_album_positions',
    'EDITION_AMBIGUOUS':'distinguishing_release_id_or_layout',
    'RECORDING_SUPPORTED':'confirmed_edition_and_slot',
    'TRACK_POSITION_CONFLICT':'consistent_disc_track_and_totals',
    'VERSION_CONFLICT':'matching_performance_and_mix',
    'IDENTIFIER_CONFLICT':'reconciled_provider_identifiers',
    'INVALID_SOURCE_IDENTIFIER':'valid_source_identifiers',
    'PROVIDER_INCOMPLETE':'complete_current_provider_comparison',
    'PROVIDER_NO_CANDIDATES':'verified_release_tracklist',
    'ACOUSTIC_SHARED':'distinguishable_competing_recordings',
    'ACOUSTIC_TOO_MANY':'complete_recording_competition',
    'ACOUSTIC_CONFLICT':'consistent_fingerprint_and_recording',
    'COMPETITOR_DURATION_MISSING':'timing_for_untimed_rival',
    'COMPETITOR_ISRC_MISSING':'independent_rival_identifier',
    'RECORDING_ARTIST_CONFLICT':'corroborated_artist_credits',
    'TIMING_MISSING':'measured_provider_duration',
    'RELEASE_DURATION_MISMATCH':'matching_release_track_duration',
    'RECORDING_DURATION_MISMATCH':'matching_recording_duration',
    'PLACEMENT_PREREQUISITE':'complete_placement_proof',
    'FILENAME_CONFLICT':'consistent_filename_and_tags',
    'CATALOG_CONFLICT':'consistent_existing_catalog_identity',
    'MANUAL_RETURN':'explicit_staff_placement',
    'QUALITY_REVIEW':'quality_decision',
}


def guidance(primary, facts):
    checks=facts.get('checks')
    gaps=facts.get('search_gaps')
    ordered=[]
    def add(code,kind,need):
        if not any(row['code']==code for row in ordered):
            ordered.append(dict(code=code,kind=kind,evidence_needed=need))
    if primary!='AUTOMATIC':
        if primary in CODES:
            add(primary,'primary',EVIDENCE.get(primary,'review_decision_evidence'))
        if isinstance(gaps,dict):
            for code,label in SEARCH_GAPS.items():
                if gaps.get(code):
                    add(code,'search',label)
        if isinstance(checks,dict):
            for kind in ('failed','waiting','missing','additional'):
                values=checks.get(kind)
                for code in values if isinstance(values,list) else ():
                    if isinstance(code,str) and code in CODES:
                        add(code,kind,EVIDENCE.get(code,'review_decision_evidence'))
    return ordered


def next_check(step,audio,item):
    """Explain the recorded stop without predicting an unobserved outcome."""
    if step in ('proposed','lower_preference','shorter_layout','contender','unknown'):
        return None
    if audio=='outside_tolerance':
        delta=item.get('timing_ms')
        limit=item.get('duration_limit_ms')
        if type(delta) is int and type(limit) is int and delta>limit>=0:
            return dict(check='verify_source_and_release_timing',excess_ms=delta-limit)
    checks={
        'support_or_rank':'corroborate_top_acoustic_recording_and_edition',
        'comparison_scope':'complete_bound_competitor_set',
        'target_duration_conflict':'reconcile_recording_duration_observations',
        'incomplete_or_unsupported':'verify_target_credit_codes_and_competitor_details',
        'uncoded_rival':'obtain_rival_identifier_or_excluding_duration',
        'album_rival':'compare_rival_title_code_and_album_membership',
        'same_release_rival':'distinguish_same_release_performances_and_slots',
        'close_rival':'independent_recording_version_and_timing',
        'target_metadata':'corroborate_target_title_artist_and_code',
        'rival_metadata':'confirm_rival_details_and_release_membership',
        'release_timing':'verify_release_track_duration',
        'source_differences':'reconcile_listed_source_fields',
        'version':'confirm_matching_mix_or_performance',
        'position':'resolve_occupied_slot' if item.get('occupied') is True else 'independent_track_assignment',
        'title_or_artist':'corroborate_title_and_structured_credit',
        'corroboration':'independent_album_peers_or_direct_identifiers',
        'totals_conflict':'verify_original_and_expanded_tracklists',
        'code_conflict':'compare_identifier_values_and_track_totals',
    }
    return dict(check=checks.get(audio,checks.get(step,step)))
