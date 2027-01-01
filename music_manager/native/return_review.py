"""Revoke file placements. Expected tracks and historical decisions are immutable."""
from contextlib import ExitStack
import uuid

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from . import (association_guard, configuration, diagnostics, discovery, identification_policy,
               identity, local_identity, metadata, retention, review_withdrawal)
from .identification_evidence import digest
from .models import (AlbumObservation, Control, Edition, Event, Evidence, FileOperation,
                     Job, Location, PlacementReturn, Review, ReviewCandidate, ReviewDecision, Track)


class ReturnReviewError(ValueError):
    pass


SYSTEM = object()  # Private sentinel, never a staff account or a nullable actor argument.
ROLES = ('pre-share', 'jellyfin', 'raw')
STALE = 'The source, album or publication changed. Review the impact again.'


def _selection(track_id, location_id, scope, config):
    rows = Location.objects.filter(present=True, asset__isnull=False, track__isnull=False,
                                   role__in=ROLES)
    roots = Q()
    for role in ROLES:
        roots |= Q(role=role,root=str(retention.role_root(config,role)))
    rows = rows.filter(roots)
    options = rows.filter(track_id=track_id).select_related('asset')
    if location_id:
        options = options.filter(pk=location_id)
    source = min(options, key=lambda loc: (ROLES.index(loc.role), str(loc.pk)), default=None)
    if not source:
        raise ReturnReviewError('No current original, pre-share or Jellyfin source for this placement.')
    # Do not use a title, PCM collision, or recording-wide association as authority.
    # A verified re-tag of the selected original is in scope only on its own track.
    if scope == 'placement':
        tracks = [source.track_id]
    elif scope == 'identification':
        from .models import MetadataCopy
        direct = MetadataCopy.objects.filter(track_id=track_id, output_id=source.asset_id)
        parents = set(direct.values_list('source_id', flat=True))
        if len(parents) > 1:
            raise ReturnReviewError('This copy has multiple possible originals. Select an original file instead.')
        base = parents or {source.asset_id}
        derived = MetadataCopy.objects.filter(source_id__in=base).values('track_id')
        tracks = rows.filter(Q(asset_id__in=base | {source.asset_id}) |
                             Q(track_id__in=derived)).values('track_id')
    else:
        raise ReturnReviewError('Select a placement or identification.')
    candidates = list(rows.filter(track_id__in=tracks).order_by('track_id','pk'))
    assets = {loc.asset_id for loc in candidates}
    linked = metadata.equivalent_ids(source.asset_id, source.track_id, assets)
    if scope == 'identification':
        linked |= base
    allowed = {}
    for tid in {loc.track_id for loc in candidates}:
        allowed[tid] = linked if tid == source.track_id else (
            {source.asset_id} | metadata.equivalent_ids(next(iter(base)), tid, assets))
    return source, [loc for loc in candidates if loc.asset_id in allowed[loc.track_id]]


def _plan(track_id, location_id, scope, actor, config):
    from .accounts import maintenance_pending
    if maintenance_pending() or (actor is not SYSTEM and (not actor.is_active or not actor.is_staff)):
        raise ReturnReviewError('Staff access is required and maintenance must finish first.')
    if not config['MEDIA_WRITE_ENABLED']:
        raise ReturnReviewError('Enable media writes to protect the source and withdraw published copies.')
    source, locations = _selection(track_id, location_id, scope, config)
    ids = [loc.pk for loc in locations]
    tids = {loc.track_id for loc in locations}
    if (Job.objects.filter(location_id__in=ids, generation=F('location__generation'),
                           state__in=['queued','running','review']).exists() or
            FileOperation.objects.filter(details__track__in=[str(t) for t in tids],
                                         state__in=['pending','conflict']).exists()):
        raise ReturnReviewError('Finish the active source, review or file operation before changing this placement.')
    tracks = list(Track.objects.select_related('edition__album_artist','recording__artist')
                  .filter(pk__in=tids).order_by('edition_id','disc','position'))
    selected = next((v for v in tracks if v.pk == source.track_id), None)
    if not selected:
        raise ReturnReviewError(STALE)
    editions = {t.edition_id:t.edition for t in tracks}
    albums = []
    for edition in editions.values():
        impact = review_withdrawal.preview(edition, config, ids)
        count = Track.objects.filter(edition=edition).count()
        albums.append(dict(impact, edition=edition, total=count,
                           retained=count-len(set(impact['missing']) | set(impact['conflicts']))))
    revision = digest(['automatic' if actor is SYSTEM else str(actor.pk),scope,str(source.pk),
        [[str(loc.pk),str(loc.track_id),loc.role,loc.root,loc.relative_path,loc.generation,
          loc.signature,str(loc.asset_id),loc.managed] for loc in locations],
        [[str(t.pk),str(t.recording_id),str(t.edition_id),t.title,t.disc,t.position,
          t.provenance.get('preferred_pre_share_asset'),t.provenance.get('preferred_by'),
          t.edition.title,t.edition.roster_revision,str(t.edition.album_artist_id),
          t.edition.album_artist_credit,t.edition.date,t.edition.country,
          t.edition.album_artist.name if t.edition.album_artist_id else ''] for t in tracks],
        [[a['revision'],a['total'],a['blocked']] for a in albums],
        [str(retention.role_root(config, role)) for role in (*ROLES,'share')]])
    return dict(revision=revision, track=selected, source=source, placements=tracks,
                albums=albums, locations=locations)


def preview(*, track_id, location_id=None, scope='placement', actor):
    return _plan(track_id, location_id, scope, actor, configuration.effective())


def _open(plan, held, analysis, config, actor, scope, reason, review_id):
    from .models import BestMatchPlacement
    original = plan['track']
    # Record the exact inferred placement lineage before staff approval can
    # retire it. Never infer a connection from a matching title or folder.
    origin = BestMatchPlacement.objects.filter(track=original,
        asset_id=plan['source'].asset_id).values_list('job_id',flat=True).first()
    details = {'review': str(review_id), 'track': str(original.pk), 'scope': scope,
               'placements':[str(t.pk) for t in plan['placements']],
               'source':str(plan['source'].pk)}
    policy = identification_policy.snapshot(config)
    job = Job.objects.create(kind='raw', location=held, generation=held.generation,
        signature=held.signature, state='review', step='identity_review', progress=75,
        finished_at=timezone.now(), result={'analysis':analysis, 'asset_id':str(held.asset_id),
            'review_id':str(review_id), 'manual_return':details, 'identification_policy':policy})
    options = [local_identity.candidate(track, analysis, 'manual_catalog') for track in
               [original]+[t for t in plan['placements'] if t.pk != original.pk]]
    identification_policy.assess_local(options, analysis, config)
    for option in options:
        option.update(manual_lookup=True, eligible=False)
    label = ('Best Match is reconciling an inferred edition.' if actor is SYSTEM else
             'Returned by staff. Confirm the previous placement or choose a different one.')
    facts = diagnostics.observation(analysis, label, options)
    facts['diagnostic_code'] = 'MANUAL_RETURN'
    review = Review.objects.create(pk=review_id, job=job, held_location=held,
                                   state='pending', reason=label, **facts)
    Evidence.objects.create(job=job,kind='audio_analysis_v2',payload=analysis)
    diagnostics.bind_review(review, job)
    ReviewCandidate.objects.bulk_create([ReviewCandidate(review=review,evidence=o,score=o['score'])
                                          for o in options])
    ReviewDecision.objects.create(review=review, actor=None if actor is SYSTEM else actor, decision={
        'action':'return_to_review', 'prior_best_match':str(origin) if origin else None, **details, 'reason':reason, 'previous':options})
    return review


def confirm(*, track_id, actor, revision, location_id=None, scope='placement', reason='', correction=None, authorizer=None):
    from . import return_source, reviews
    from . import automatic_edition, edition_reconciliation
    automatic = actor is SYSTEM
    if automatic and (not isinstance(correction,edition_reconciliation.Correction) or not correction.automatic
                      or scope!='placement' or location_id is not None):
        raise ReturnReviewError(STALE)
    config = configuration.effective()
    review_id = uuid.uuid4()
    try:
        initial = _plan(track_id, location_id, scope, actor, config)
        if revision != initial['revision'] or any(a['blocked'] for a in initial['albums']):
            raise ReturnReviewError(STALE)
        with ExitStack() as stack:
            stack.enter_context(retention.resource_lock('native-discovery-settings'))
            editions = {a['edition'].pk for a in initial['albums']}
            tracks = {t.pk for t in initial['placements']}
            if correction:
                editions.add(correction.destination.edition_id)
                tracks.add(correction.destination.pk)
            for edition_id in sorted(editions):
                stack.enter_context(retention.resource_lock('native-edition:'+str(edition_id)))
            if automatic:
                automatic_edition.verify_peers(correction,config)
            prepared = stack.enter_context(return_source.protect(initial['source'],config,review_id))
            analysis = return_source.analysis(prepared)
            with transaction.atomic(durable=True):
                association_guard.fence(decision=True)
                control = Control.objects.select_for_update().get(pk=1)
                if automatic:
                    if (not automatic_edition.allowed(config,control) or config!=configuration.effective()
                            or (authorizer is not None and not reviews.staff_current(authorizer,config))):
                        raise ReturnReviewError(STALE)
                elif control.review_sweeping or not reviews.staff_current(actor,config):
                    raise ReturnReviewError('Review access, inventory or settings changed. Reopen the preview.')
                identity.lock_key('native-catalog-identity')
                ids = [loc.pk for loc in initial['locations']]
                list(Location.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
                list(Edition.objects.select_for_update().filter(
                    pk__in=editions).order_by('pk'))
                list(Track.objects.select_for_update().filter(
                    pk__in=tracks).order_by('pk'))
                plan = _plan(track_id, location_id, scope, actor, config)
                if revision != plan['revision']:
                    raise ReturnReviewError(STALE)
                if correction:
                    correction.recheck(plan, config)
                held = return_source.confirm(prepared)
                review = _open(plan, held, analysis, config, actor, scope, reason[:1000], review_id)
                return_source.receipt(prepared, review.job)
                PlacementReturn.objects.bulk_create([PlacementReturn(review=review,track_id=loc.track_id,
                    location=loc,generation=loc.generation,asset_id=loc.asset_id) for loc in plan['locations']])
                # Retire mutable hints only. Keep accepted-job evidence and the expected roster.
                AlbumObservation.objects.filter(job__location_id__in=ids,
                    job__generation=F('job__location__generation')).delete()
                if Location.objects.filter(pk__in=ids).update(track=None,updated_at=timezone.now()) != len(ids):
                    raise ReturnReviewError(STALE)
                # A preference for a detached source is no longer an active
                # duplicate decision. Preserve it in the event for inspection.
                preferences = {}
                removed = {(loc.track_id,str(loc.asset_id)) for loc in plan['locations']}
                for track in plan['placements']:
                    preferred = track.provenance.get('preferred_pre_share_asset')
                    if (track.pk,preferred) in removed:
                        preferences[str(track.pk)] = dict(asset=preferred,actor=track.provenance.pop('preferred_by',None))
                        track.provenance.pop('preferred_pre_share_asset')
                        track.manual_fields = [k for k in track.manual_fields if k!='preferred_pre_share_asset']
                        track.save(update_fields=['provenance','manual_fields'])
                withdrawals = []
                for a in plan['albums']:
                    ed = a['edition']
                    work = review_withdrawal.enqueue(ed,config,'system' if automatic else actor.pk,review.pk,a['profiles'],
                        affected_tracks=[t.pk for t in plan['placements'] if t.edition_id==ed.pk])
                    if work:
                        withdrawals.append(str(work))
                Event.objects.create(job=review.job,kind='placement_returned',
                    message='Best Match protected an inferred placement for correction.' if automatic else 'Staff returned an accepted placement to review.',
                    data={**review.job.result['manual_return'],'actor':None if automatic else actor.pk,'requested_by':authorizer.pk if authorizer else None,'withdrawals':withdrawals,'previous_preferences':preferences})
                if correction:
                    correction.approve(review, None if automatic else actor, config)
                return review
    except ReturnReviewError:
        raise
    except (ValueError, OSError) as exc:
        raise ReturnReviewError('Could not safely preserve this source or change its placement. '
                                'Check the original file and pending album work, then reopen the preview.') from exc


def _restorable(approved):
    # A later explicit B → A correction may reverse an earlier A → B decision.
    # Never reopen an unrelated job merely because it shares a recording ID.
    from .models import MetadataCopy
    rows = PlacementReturn.objects.filter(review=approved,restored_at=None)
    originals = set(rows.values_list('asset_id',flat=True))
    parents = MetadataCopy.objects.filter(output_id__in=originals,track_id__in=rows.values('track_id'))
    linked = originals | set(parents.values_list('source_id',flat=True))
    return PlacementReturn.objects.filter(
        Q(review=approved) | Q(review__state='resolved',asset_id__in=linked),restored_at=None)


def prepare_restore(job, approved, config):
    """Hash surviving copies outside registration. A missing raw original is optional."""
    from .reviews import source_record, file_stamp
    details = job.result.get('manual_return')
    if not details:
        return {}
    if not approved or str(approved.pk) != details['review']:
        raise identity.SelectedPlacementError('Returned placements need explicit approval')
    verified = {}
    rows = _restorable(approved).select_related('location','asset')
    for entry in rows:
        loc = entry.location
        if (loc.track_id or not loc.present or loc.asset_id != entry.asset_id or
                loc.generation != entry.generation):
            continue
        try:
            path = discovery.checked_path(loc,config)
            stat = path.lstat()
            if (discovery.observation_matches(stat,loc.signature,loc.portable_signature)
                    and retention.digest(path) == entry.asset.sha256
                    and file_stamp(path.lstat()) == file_stamp(stat)):
                verified[entry.pk] = (source_record(loc), path, file_stamp(stat))
        except (ValueError, OSError):
            continue
    return verified


def disputed(asset, track):
    return PlacementReturn.objects.filter(asset=asset,track=track,restored_at=None)


def register(job, approved, asset, track, verified):
    """Only an explicit decision on this hold can restore disputed copies."""
    from .reviews import source_record, file_stamp
    details = job.result.get('manual_return')
    active = disputed(asset,track)
    if not details:
        if active.exists():
            raise identity.SelectedPlacementError('Placement has been returned to review')
        return
    if (not approved or str(approved.pk) != details['review'] or
            active.exclude(review=approved).exclude(review__state='resolved').exists()):
        raise identity.SelectedPlacementError('Resolve the returned placement first')
    automatic = approved.reviewdecision_set.filter(actor__isnull=True,decision__action='approve',
        decision__edition_reconciliation__automatic=True).values_list('decision__edition_reconciliation',flat=True).first()
    if automatic:
        from .automatic_edition import check_registration
        check_registration(approved,track,configuration.effective(),automatic)
    if approved.reviewdecision_set.filter(decision__has_key='edition_reconciliation').exists():
        from .edition_reconciliation import available
        if not available(track):
            raise identity.SelectedPlacementError('The destination position is now occupied, disputed or busy.')
    returns = _restorable(approved)
    if not returns.filter(review=approved,asset=asset).exists():
        raise identity.SelectedPlacementError('Original audio or review changed')
    restored = {}
    for entry in returns.filter(track=track).select_related('location').select_for_update().order_by('location_id'):
        loc = entry.location
        if entry.pk not in verified:
            # Keep the old name detached. The held audio is still eligible for
            # normal guarded retention if its original has gone away.
            continue
        record, path, stamp = verified[entry.pk]
        try:
            if source_record(loc) != record or file_stamp(path.lstat()) != stamp:
                raise identity.SelectedPlacementError('The retained copy changed')
        except OSError as exc:
            raise identity.SelectedPlacementError('The retained copy disappeared') from exc
        loc.track = track
        loc.save(update_fields=['track','updated_at'])
        restored[str(loc.pk)] = [str(entry.asset_id),entry.generation,entry.pk]
    # A corrected placement must not resurrect a rejected position on rescan.
    previous = set(returns.filter(review=approved).values_list('track__edition_id',flat=True))
    returns.filter(track=track).update(restored_at=timezone.now())
    Edition.objects.filter(pk__in=previous | {track.edition_id}).update(publication_dirty=True)
    Event.objects.create(job=job, kind='placement_resolved',
        message='Best Match confirmed the same recording and position.' if automatic else 'Staff confirmed a placement for the returned song.',
        data={'review':str(approved.pk),'track':str(track.pk),'restored':list(restored)})
    return restored


def restored_copy(job, old):
    # An explicit correction may restore a prior original through a verified
    # metadata copy on a different track. No cross-track equivalence is inferred
    # for other jobs. The caller has just verified the actual old file digest.
    stamp = (job.result.get('restored_copies') or {}).get(str(old.pk))
    binding = job.result.get('staff_placement') or {}
    if (not stamp or stamp[:2] != [str(old.asset_id),old.generation]
            or str(old.track_id)!=binding.get('track') or binding.get('asset')!=job.result.get('asset_id')):
        return False
    return PlacementReturn.objects.filter(pk=stamp[2],location=old,track_id=old.track_id,
        generation=old.generation,asset_id=old.asset_id,restored_at__isnull=False).exists()
