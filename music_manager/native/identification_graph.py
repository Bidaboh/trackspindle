"""Append-only candidate observations attached to reusable, source-scoped propositions.

This is an evidence layer, not a second evaluator. A candidate assessment is
not a verified fact, an independent vote, or a permission to register.
"""
from uuid import UUID
from django.db import transaction
from . import queue
from .identification_evidence import ENGINE, digest, dimensions
from .models import Evidence, IdentificationHypothesis as Hypothesis, IdentificationEvidenceLink as Link


def uuid(value):
    try:
        return str(UUID(str(value))) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def propositions(option):
    local = bool(option.get('local_track_id'))
    namespace = 'catalog' if local else 'musicbrainz'
    recording = uuid(option.get('recording_uuid' if local else 'recording_id'))
    edition = uuid(option.get('edition_uuid' if local else 'release_id'))
    track = uuid(option.get('local_track_id' if local else 'track_id'))
    if recording:
        yield 'recording',namespace,{'id':recording}
    if edition:
        yield 'edition',namespace,{'id':edition}
    if recording and edition and track:
        # Never collapse two placements sharing a recording or a release.
        yield 'position',namespace,{'track':track,'edition':edition,'recording':recording}


def candidate_observation(option, summary):
    axes = dimensions(option,summary)
    return dict(axes=axes, facts={k:option[k] for k in (
        'method','disc','position','title_relation','original_title_relation','identifiers',
        'recording_match','edition_match','placement_match','recording_conflict','version_conflict',
        'id_conflict','code_conflict','placement_conflict','explicit_recording_conflict',
        'duration_delta_ms','provider_recording_delta_ms','release_track_delta_ms',
        'duration_source','acoustic_class','unique_acoustic','joint_assignment',
        'assignment_margin','assignment_tied','recording_fallback','context_only',
        'review_only_tracklist','arrangement_suggestion','sparse_suggestion','artist_browse','provisional_assignment',
        'eligible','automatic_block','manifest_key','route_code','mismatches',
        'placement_timing','version_evidence','structured_version_proof','structured_version_exception','release_event_date','date_evidence','layout_evidence') if k in option})


def persist(job, data, options, summary):
    observations = []
    supported=set()
    for option in options:
        nodes = list(propositions(option))
        if nodes:
            payload = candidate_observation(option,summary)
            states = payload['axes']['states']
            supported.update(digest([axis,namespace,identity]) for axis,namespace,identity in nodes
                if states[axis]=='supported')
            observations.append((payload,[(axis,namespace,identity,
                'assessment_'+states[axis].replace(' ','_')) for axis,namespace,identity in nodes]))
    competition = summary.get('acoustic_comparison') or {}
    if not competition.get('competition_version'):
        competition = summary.get('recording_competition') or {}
    if competition.get('competition_version'):
        for mid in competition.get('expected',[]):
            identifier = uuid(mid)
            if not identifier:
                continue
            hit = (competition.get('rows') or {}).get(mid)
            payload = dict(recording_observation=dict(
                purpose=competition.get('purpose'),claim_scope=competition.get('claim_scope'),
                detail_status=(competition.get('detail_status') or {}).get(mid,'unexamined'),
                comparison=hit or (competition.get('untimed_metadata') or {}).get(mid), measurement=(competition.get('duration_observations') or {}).get(mid),
                adjudication=(competition.get('adjudication') or {}).get(mid),
                variant=(competition.get('variants') or {}).get(mid),
                conditional_assignment=competition.get('conditional_assignment') if mid==competition.get('target') else None,
                exact_catalog=competition.get('exact_catalog') if mid==competition.get('target') else None,
                duration_lookup=(competition.get('duration_lookup') or {}).get(mid),
                membership_recovery=(competition.get('membership_recovery') or {}).get(mid),
                browse_acquisition=(competition.get('browse_audit') or {}).get(mid)))
            observations.append((payload,[('recording','musicbrainz',{'id':identifier},
                'recording_observation' if hit else 'recording_unresolved')]))
    for mid,observation in (summary.get('membership_observations') or {}).items():
        if uuid(mid):
            observations.append((dict(membership_observation=observation),
                [('recording','musicbrainz',{'id':uuid(mid)},'membership_observation')]))
    edition_proof = summary.get('edition_comparison') or {}
    reference=uuid(edition_proof.get('reference'))
    if reference:
        for alternative in edition_proof.get('alternatives',[]):
            rid=uuid(alternative.get('release'))
            if rid and rid!=reference:
                observations.append((dict(edition_observation=alternative),
                    [('edition','musicbrainz',{'id':reference},'edition_reference'),
                     ('edition','musicbrainz',{'id':rid},'edition_comparison')]))
    for rid, reason in (summary.get('frontier_defects') or {}).items():
        if uuid(rid):
            observations.append((dict(manifest_defect=reason),
                [('edition','musicbrainz',{'id':uuid(rid)},'manifest_unresolved')]))
    for rid, certificate in (summary.get('frontier_exclusions') or {}).items():
        if uuid(rid):
            observations.append((dict(exclusion=certificate),
                [('edition','musicbrainz',{'id':uuid(rid)},'negative_manifest')]))
    for rid,certificate in (summary.get('frontier_comparisons') or {}).items():
        if uuid(rid):
            observations.append((dict(comparison_certificate=certificate),
                [('edition','musicbrainz',{'id':uuid(rid)},'positive_comparison')]))
    counts = dict(recording=0,edition=0,position=0,observations=0,links=0,
        recording_unresolved=0,edition_unresolved=0,position_unresolved=0)
    if not observations:
        return counts
    source = data['sha256']
    seen = set()
    for start in range(0,len(observations),200):
        batch = observations[start:start+200]
        definitions = {}
        for payload,nodes in batch:
            for axis,namespace,identity,relation in nodes:
                key = digest([axis,namespace,identity])
                definitions[key] = (axis,namespace,identity)
        with transaction.atomic():
            row = queue.owned(job)
            Hypothesis.objects.bulk_create([Hypothesis(job=row,source_sha256=source,axis=axis,
                namespace=namespace,key=key,identity=identity) for key,(axis,namespace,identity)
                in definitions.items()],ignore_conflicts=True)
            found = {node.key:node for node in Hypothesis.objects.filter(
                job=row,source_sha256=source,key__in=definitions)}
            events = Evidence.objects.bulk_create([Evidence(job=row,kind='identification_graph_v1',
                payload=dict(version=1,engine=ENGINE,attempt=row.attempts,source_sha256=source,**payload))
                for payload,nodes in batch])
            edges = []
            for event,(payload,nodes) in zip(events,batch):
                for axis,namespace,identity,relation in nodes:
                    key = digest([axis,namespace,identity])
                    node = found[key]
                    if node.axis != axis or node.namespace != namespace or node.identity != identity:
                        raise ValueError('Identification hypothesis key collision')
                    edges.append(Link(hypothesis=node,evidence=event,relation=relation))
                    if key not in seen:
                        counts[axis] += 1
                        if key not in supported:
                            counts[axis+'_unresolved'] += 1
                        seen.add(key)
            Link.objects.bulk_create(edges)
        counts['observations'] += len(events)
        counts['links'] += len(edges)
    return counts
