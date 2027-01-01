"""Reconstruct direct worker decisions without following dependencies to other jobs."""
from uuid import UUID
from django.db.models import Q
from . import placement_proof
from . import acoustid, identification_wait, identifiers
from .decision_checks import recording_conflict
from .models import Evidence, IdentificationOutcome, Review

DIRECT = ('Tagged slot, exact ISRCs and recording timing','Recording resolved by release slot and ISRC set')
UNIQUE = ('Embedded IDs','Complete metadata')
LEGACY_TIMING = 'Tagged slot, exact ISRC set and comparative recording duration'
ROUTES = {DIRECT[0]:'direct_timing', DIRECT[1]:'direct_disjoint',
          UNIQUE[0]:'embedded_ids', UNIQUE[1]:'complete_metadata',
          LEGACY_TIMING:'direct_timing', 'Album consensus':'album_consensus',
          'Release ID and position':'release_position','Disc and position':'disc_position',
          'Recording and edition':'recording_edition','Recording and metadata':'recording_metadata',
          'Recording and release evidence':'recording_release',
          'Country-only edition tie':'country_tie','Equivalent editions in one country':'domestic_tie',
          'Tagged recording and independent album tracks':'album_assisted',
          'Short track with exact provider placement':'short_exact',
          'Tagged recording with distinct competing edition slot':'slot_disjoint',
          'Tagged recording with distinct slots and competitor timing':'slot_mixed',
          'Corroborated remix name and competitor timing':'remix_timing',
          'Corroborated album credit member':'album_member',
          'Corroborated structured version wording':'structured_version',
          'Best match':'best_match'}
CODES = frozenset(ROUTES.values()) | {'other','manual'}
DIRECT_CODES = ('direct_timing','direct_disjoint')


def classify(label, saved=None):
    """Only exact historical labels are translated. A conflicting code fails closed."""
    known = ROUTES.get(label) if isinstance(label,str) else None
    if saved is None:
        return known or 'unknown'
    if not isinstance(saved,str) or saved not in CODES or (known and known!=saved) or (not known and saved!='other'):
        return 'invalid'
    return saved


def worker_route(choice):
    if placement_proof.best_match(choice):
        return 'best_match'
    if choice.get('shared_resolution') and choice.get('remix_exception'):
        return 'remix_timing'
    if choice.get('shared_resolution'):
        return {'timing':'direct_timing','disjoint':'direct_disjoint',
                'album':'album_assisted','slot_disjoint':'slot_disjoint','slot_mixed':'slot_mixed'}.get(choice.get('shared_basis'),'other')
    if choice.get('consensus_jobs'):
        return 'album_consensus'
    return ROUTES.get(choice.get('route'),'other')


REASONS = {
    'unknown_route':'Unrecognized historical placement route',
    'invalid_route':'Stored route code and decision disagree',
    'wrong_slot':'Stored decision belongs to a different release or track',
    'not_eligible':'The original placement did not pass automatic checks',
    'snapshot_mismatch':'First outcome and placement event disagree',
    'weak_audio':'Original recording was not a qualifying top acoustic hit',
    'changed_hits':'Qualifying recordings differ from the saved observation',
    'missing_ids':'Recording, release or track identity is unconfirmed',
    'missing_proof':'Original shared recording comparison unavailable',
    'different_basis':'Saved comparison used a different resolution rule',
    'changed_slots':'Current or historical competing release positions differ',
    'missing_rows':'Competitor evidence is incomplete',
    'target_conflict':'Target credit, title or ISRCs disagree',
    'duration_changed':'Original duration difference cannot be reproduced',
    'timing_failed':'The original timing comparison does not pass',
    'codes_overlap':'Competing ISRCs were not disjoint',
    'catalog_codes':'Catalog ISRCs disagree',
    'catalog_mapping':'Catalog identity mapping is missing or ambiguous',
    'retained_quality':'Retained audio no longer qualifies',
    'ambiguous_event':'Multiple saved placement decisions',
    'missing_audio':'Original acoustic response unavailable',
}
STATES = tuple(REASONS) + ('no_history','protected','missing_decision','different_source','dependent',
          'incomplete_proof','catalog_mismatch','retention_missing','accepted')
ORIGINS = ('first_snapshot','automatic_event','recovered_event')


def annotate(snapshot):
    """Project vote eligibility twice, including under the peer job locks."""
    jobs = [entry['job_id'] for entry in snapshot]
    if not jobs:
        return
    protected = set(identification_wait.protected_decisions().filter(
        review__job_id__in=jobs).values_list('review__job_id',flat=True).distinct())
    protected.update(IdentificationOutcome.objects.filter(job_id__in=jobs,revised=True)
                     .values_list('job_id',flat=True))
    protected.update(Review.objects.filter(job_id__in=jobs,state='dismissed')
                     .values_list('job_id',flat=True).distinct())
    dependent = placement_proof.dependent_jobs(jobs)
    # Immutable history still matters if staff later approve a different
    # source and that copy no longer has an active dependency marker.
    events = Evidence.objects.filter(job_id__in=jobs,kind='identity').annotate(
        inferred=Q(payload__selected__has_key='best_match') |
                 Q(payload__selected__route_code='best_match') | Q(payload__selected__route='Best match'))
    committed, inferred_jobs, repeated = set(), set(), set()
    for job, inferred in events.values_list('job_id', 'inferred'):
        if job in committed:
            repeated.add(job)
        committed.add(job)
        if inferred:
            dependent.add(job)
            inferred_jobs.add(job)
    originals = placement_proof.original_raw_jobs(inferred_jobs - protected - repeated)
    # Prior placement is a veto only. Never replay its consensus or votes.
    eligible = (committed - protected - dependent - repeated)
    bindings = {job:[release,recording,track] for job,release,recording,track in
        events.filter(Q(job_id__in=eligible) | Q(job_id__in=originals,
            payload__selected__best_match__exceptions__contains=['remaster_family']))
        .values_list('job_id','payload__selected__release_id','payload__selected__recording_id',
                     'payload__selected__track_id')}
    for entry in snapshot:
        peer = entry['evidence']
        job = entry['job_id']
        succeeded = entry.pop('job__state') == 'succeeded'
        dismissed = entry.pop('job__step') == 'review_dismissed'
        if job in dependent:
            peer['dependent_placement'] = True
            if job in originals and not dismissed:
                peer['original_raw'] = True
                if job in bindings and succeeded:
                    peer['remaster_bound']=bindings[job]
        if dismissed or job in protected or job in dependent:
            peer['vote_history'] = 'protected'
        elif succeeded or job in committed:
            peer['vote_history'] = 'confirmed' if peer.get('confirmed') else 'committed'
            if succeeded and job in eligible and job in bindings and all(bindings[job]):
                peer['committed_slot']=bindings[job]
        else:
            peer['vote_history'] = 'fresh'


def permits_vote(peer, *, shared=False, anchor=None):
    """Shared replay must pass its full history check before lending a vote."""
    if peer.get('dependent_placement'):
        return False
    state = peer.get('vote_history')
    if anchor:
        return bool(shared and state in ('confirmed','committed') and anchor.get('track')==peer.get('track'))
    return state=='fresh' or state=='confirmed' and not shared


def decisions(peers, config, audit, lock, traces):
    # Query only peers of this edition and disc. Review retries retain the original
    # first outcome, so use the single committed placement event for a recovery.
    first = IdentificationOutcome.objects.filter(job_id__in=peers, revised=False,
        job__state='succeeded', job__identityprogress__outcome__in=('Automatic','Recovered'))
    if lock:
        from .models import IdentityProgress
        locked = list(IdentityProgress.objects.filter(job_id__in=peers).order_by('job_id')
                      .select_for_update(skip_locked=True).values_list('job_id',flat=True))
        first = first.filter(job_id__in=locked).select_for_update(of=('self',),skip_locked=True)
    records = {str(row[0]):row[1:] for row in first.order_by('job_id').values_list(
        'job_id','job__identityprogress__outcome','initial_track','route','diagnostic__comparison',
        'diagnostic__fields__albumartist','job__result__analysis__sha256','job__result__track_id',
        'job__result__analysis__tags__albumartist','job__result__analysis__tags__album',
        *('job__result__analysis__tags__'+k for k in identifiers.PEER_ROLES))}
    if not records:
        return {}
    protected = set(map(str,identification_wait.protected_decisions().filter(
        review__job_id__in=records).values_list('review__job_id',flat=True)))
    events = {}
    for job,pk,choice,proof,audio,engine in Evidence.objects.filter(job_id__in=records,kind='identity').values_list(
            'job_id','pk','payload__selected','payload__local__album_context__acoustic_comparison',
            'payload__local__acoustid','payload__local__album_context__engine'):
        key = str(job)
        events[key] = None if key in events else (pk,choice,proof,audio,engine)
    result = {}
    for job,record in records.items():
        state,initial,route,snapshot,credit,digest,current,artist,album,*claims = record
        peer = peers[job]
        audit[job] = 'protected'
        if (job in protected or peer.get('vote_history') not in ('confirmed','committed')
                or (initial and str(initial)!=current)):
            continue
        try:
            tid = UUID(str(current))
        except ValueError:
            continue
        audit[job] = 'different_source'
        if not all(v is None or isinstance(v,list) for v in claims):
            continue
        tags = {k:v or [] for k,v in zip(identifiers.PEER_ROLES,claims)}
        # The family projection may also contain negative claims from copies.
        # The original worker's own claims must all still be present.
        if (not digest or digest!=peer['file'] or tags['musicbrainz_albumid']!=[peer['tag_release']]
                or tags['musicbrainz_releasetrackid']!=[peer['track']] or not peer.get('peer_ids')
                or any(set(values)-set(peer['peer_ids'][key]) for key,values in identifiers.peer_ids(tags).items())
                or not isinstance(artist,list) or len(artist)!=1 or not isinstance(artist[0],str)
                or not isinstance(album,list) or len(album)!=1 or not isinstance(album[0],str)
                or not album[0].strip() or not artist[0].strip() or credit and credit!=artist):
            continue
        audit[job] = 'ambiguous_event' if job in events else 'missing_decision'
        event = events.get(job)
        if not event:
            continue
        pk,choice,proof,audio,engine = event
        audit[job] = 'missing_audio'
        if (not isinstance(choice,dict) or not isinstance(audio,dict) or not isinstance(audio.get('matches'),list)
                or any(not isinstance(m,dict) for m in audio['matches'])):
            continue
        if placement_proof.best_match(choice) or peer.get('dependent_placement'):
            audit[job]='dependent'
            continue
        label = choice.get('route')
        code = classify(label,choice.get('route_code'))
        traces[job] = dict(route_code=code,legacy_timing=label==LEGACY_TIMING,
                           engine=engine if type(engine) is int else None)
        if code in ('invalid','unknown'):
            audit[job] = code+'_route'
            continue
        origin = 'recovered_event' if state=='Recovered' else 'automatic_event'
        if state=='Automatic':
            if not initial or (label!=route and classify(route)!=code) or snapshot and snapshot!=proof:
                audit[job]='snapshot_mismatch'
                continue
            if snapshot:
                origin = 'first_snapshot'
        if (choice.get('release_id')!=peer['tag_release'] or choice.get('track_id')!=peer['track']
                or str(choice.get('disc'))!=peer.get('tag_disc')
                or str(choice.get('position'))!=peer.get('tag_position')):
            audit[job]='wrong_slot'
            continue
        if (choice.get('eligible') is not True or choice.get('automatic_block')
                or choice.get('acoustic_block') or choice.get('id_conflict') or choice.get('recording_conflict')
                or choice.get('outside_tolerance') or choice.get('assignment_tied')):
            audit[job]='not_eligible'
            continue
        if (code not in DIRECT_CODES+('embedded_ids','complete_metadata')
                or any(choice.get(k) for k in ('album_supported','album_basis','consensus_jobs',
                    'retained_anchors','manual_lookup','recording_fallback','context_only','country_peers',
                    'remix_exception','version_conflict','catalog_basis','collision_peers','local_track_id'))
                or choice.get('shared_basis')=='album'
                or isinstance(proof,dict) and (proof.get('witnesses') or proof.get('album_basis'))):
            audit[job]='dependent'
            continue
        hits = acoustid.competition(audio,config)
        rid = choice.get('recording_id')
        if audio.get('status')!='complete' or not isinstance(rid,str) or rid not in hits['top']:
            audit[job]='weak_audio'
            continue
        if set(hits['hits'])!=set(peer.get('acoustic_ids') or []):
            audit[job]='changed_hits'
            continue
        if not all(choice.get(k) is True for k in ('recording_match','placement_match','edition_match')):
            audit[job]='missing_ids'
            continue
        if type(engine) is int and engine >= 63:
            from .identification_evidence import VERSION, independent_history
            contract = choice.get('decision_evidence')
            if (not isinstance(contract,dict) or contract.get('version')!=VERSION
                    or contract.get('route')!=code or contract.get('dependency_counts')!={}):
                audit[job]='dependent'
                continue
            if code not in DIRECT_CODES and not independent_history(choice):
                audit[job]='dependent'
                continue
        if code in DIRECT_CODES:
            if recording_conflict(proof):
                audit[job]='incomplete_proof'
                continue
            if isinstance(proof,dict) and any(row.get('duration_source') in ('recording_browse','relationship_recording_detail')
                    for row in proof.get('rows',{}).values()):
                audit[job]='dependent'
                continue
            if not choice.get('joint_assignment') or choice.get('album_rank')!=1:
                audit[job]='not_eligible'
                continue
            if not choice.get('shared_resolution') or not isinstance(proof,dict) or proof.get('target')!=rid:
                audit[job]='missing_proof'
                continue
            if hits['best']<.95:
                audit[job]='weak_audio'
                continue
            if choice.get('shared_basis')!=proof.get('basis') or code!='direct_'+str(proof.get('basis')):
                audit[job]='different_basis'
                continue
        elif choice.get('shared_resolution') or choice.get('provisional_assignment') or set(hits['hits'])!={rid}:
            audit[job]='different_basis'
            continue
        audit[job] = 'retention_missing'
        result[job] = (tid,code,artist,proof,origin,pk,album[0])
    return result

