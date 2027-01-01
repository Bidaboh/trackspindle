"""Durable evidence, conservative identity and recoverable initial retention."""
import logging
import hashlib
import os
import stat
from pathlib import Path
from mutagen import MutagenError
from django.db import transaction,connections
from django.utils import timezone
from . import search_metrics
from . import catalog_agreement, album_consensus, identification_wait, identification_stats, disc_evidence, album_context, identification_policy, identifiers
from . import measurement_cache, provider_slots, identity_progress, catalog_search, section_audio, audio, acoustic, pcm, identity, queue, retention, local_identity, acoustid, upgrades, metadata, worker_runtime
from .discovery import checked_path, invalidate_external, observation_matches, signature
from .models import Control, MaintenanceEvent, AudioAsset, Evidence, Location, Review, ReviewCandidate, FileOperation, Track, Edition, Event

log = logging.getLogger(__name__)


class AnalysisSource:
    """Bind a worker's reads to one physical observation or verified recovery copy."""

    def __init__(self,job,path):
        self.path=path
        self.expected=(job.result.get('analysis') or {}).get('sha256')
        if not self.expected and job.result.get('asset_id'):
            self.expected=AudioAsset.objects.get(pk=job.result['asset_id']).sha256
        loc=job.location
        self.original=path==Path(loc.root)/loc.relative_path
        info=path.lstat()
        self.pinned=signature(info)
        if self.original:
            self.current(job,loc)
            if not observation_matches(info,job.signature,loc.portable_signature):
                raise ValueError('Source changed since discovery. Wait for the replacement to stabilize.')
        elif job.kind=='adopt' or not self.expected:
            raise ValueError('Recovery source has no verified original digest')
        self.check(info)

    def check(self,opened=None):
        info=self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or signature(info)!=self.pinned or
                self.path.resolve(strict=True)!=self.path or
                (opened is not None and (not stat.S_ISREG(opened.st_mode) or signature(opened)!=self.pinned))):
            raise ValueError('Source changed during processing. Wait for discovery before retrying.')

    def current(self,job,loc,asset=None):
        # A verified hold can outlive its original. Never associate its
        # evidence with a different generation discovered at the old name.
        current=loc.present and loc.generation==job.generation and loc.signature==job.signature
        if loc.role=='hold':
            # A returned placement uses its protected copy as the job's own
            # source. It is never a catalog placement, even after approval.
            if not current or (asset and loc.asset_id!=asset.pk) or loc.track_id:
                raise ValueError('The protected review source has changed')
            return False
        if not self.original:
            return current and self.original_present and asset is not None and loc.asset_id==asset.pk
        if not current:
            raise ValueError('Source observation is no longer current')
        return True

    def before_association(self,job,config):
        self.check()
        self.original_present=False
        if not self.original:
            # Keep the original raw placement when a held copy won selection
            # and the same raw observation is still present.
            loc=job.location
            try:
                self.original_present=observation_matches(
                    checked_path(loc,config).stat(),job.signature,loc.portable_signature)
            except (OSError,ValueError):
                pass

    def checkpoint(self,job,progress,result,*,prior_acoustid=None):
        self.check()
        if self.expected and result['analysis']['sha256']!=self.expected:
            raise ValueError('Reanalysis does not match the recorded source')
        with transaction.atomic():
            row=queue.owned(job)
            if self.original:
                self.current(row,Location.objects.select_for_update().get(pk=row.location_id))
            if prior_acoustid:
                Evidence.objects.create(job=row,kind='acoustid_history',
                    payload={'sha256':result['analysis']['sha256'],'observation':prior_acoustid})
            queue.checkpoint(job,'audio_analyzed',progress,result)


def release_completed_stages(row, config):
    """Housekeeping cannot reverse a committed attempt or spend its token."""
    for role in ('pre-share','jellyfin'):
        try:
            record=metadata.record_for(row,role)
            if not record or record.get('role')!=role:
                continue
            reason='A redundant copy could not be verified or released.'
            try:
                metadata.release_record(row,config,record)
            except Exception as exc:
                reason='Cleanup was interrupted ('+type(exc).__name__+').'
            # A missing proof or changed stage also leaves the journal recorded.
            # Keep it eligible for the normal explicit recovery flow.
            with retention.claim_guard(row,completed=True):
                journal=MaintenanceEvent.objects.select_for_update().filter(
                    pk=record['journal'],kind='metadata_stage',state='recorded',
                    details__job=str(row.pk),details__asset=record['asset'],details__role=role).first()
                if journal:
                    journal.details={**journal.details,'cleanup_deferred':reason}
                    journal.save(update_fields=['details','updated_at'])
                    Event.objects.create(job=row,kind='metadata_cleanup_deferred',message=reason,
                                         data={'maintenance':journal.pk,'role':role})
        except Exception:
            # Even a database outage here leaves the original committed journal.
            log.exception('Deferred %s stage cleanup after successful job %s',role,row.pk)

@transaction.atomic
def persist_analysis(job,data,source):
    from .association_guard import fence
    fence()
    row=queue.owned(job)
    asset,created=AudioAsset.objects.get_or_create(sha256=data['sha256'],defaults={'size':data['size']})
    asset=AudioAsset.objects.select_for_update().get(pk=asset.pk)
    # Preserve previously eligible evidence for identical bytes after a failed
    # scan or a legacy checkpoint that did not establish eligibility. A valid
    # new INCONCLUSIVE report also cannot erase earlier GENUINE evidence.
    # All attempts still retain their own actual scanner evidence below.
    previous_eligible=upgrades.eligible_lossless(asset)
    previous_marker=upgrades.lossless_marker(asset)
    incoming=data['quality'].get('lossless',{})
    report=data.get('scanner') or {}
    unavailable=bool(data.get('scanner_error')) or not report or not report.get('transcode_verdict')
    preserve=previous_eligible and (
        unavailable or (incoming.get('verdict')=='INCONCLUSIVE' and
                        (upgrades.verified_genuine(asset) or incoming.get('scan_validated') is not True)))
    # Returning a file reuses its catalog measurements. That checkpoint
    # cannot overwrite a later screening or newly measured precision.
    if data.get('return_source_checkpoint'):
        data.update(technical=asset.technical,quality=asset.quality)
    else:
        if not asset.quality.get('publication_derivative') and (created or not preserve):
            asset.technical={**data['technical'],**({'local_measurements':asset.technical['local_measurements']} if 'local_measurements' in asset.technical else {})};asset.quality=data['quality']
        asset.pcm_sha256=pcm.key(data.get('canonical_pcm')) or asset.pcm_sha256
        asset.save(update_fields=['technical','quality','pcm_sha256'])
    current_eligible=upgrades.eligible_lossless(asset)
    if (previous_eligible or current_eligible) and (
            previous_eligible!=current_eligible or previous_marker!=upgrades.lossless_marker(asset)):
        # A previously observed pre-share asset may have changed eligibility
        # even if retention reuses its existing location. Request ordinary
        # edition reevaluation; do not rewrite files or force publication.
        editions=Location.objects.filter(asset=asset,role='pre-share',present=True,track__isnull=False).values('track__edition_id')
        Edition.objects.filter(pk__in=editions).update(publication_dirty=True)
        invalidate_external(editions)
    if preserve:
        data['retention_quality_basis']={'reason':'previously eligible identical bytes',
                                         'lossless':dict(asset.quality['lossless'])}
    else:
        data.pop('retention_quality_basis',None)
    section_audio.store(asset,data.get('sections'))
    acoustic.store(asset,data.get('fingerprint'))
    loc=Location.objects.select_for_update().get(pk=row.location_id)
    if source.current(row,loc,asset):
        loc.asset=asset;loc.observed_tags=data['tags'];loc.save(update_fields=['asset','observed_tags','updated_at'])
    Evidence.objects.create(job=row,kind='audio_analysis_v2',payload=data)
    return asset

def hold_relative(job,review,asset):
    return f'.review-hold/{review.pk}/{asset.sha256}{Path(job.location.relative_path).suffix.lower()}'


def reconcile_review_hold(job,config,path,asset):
    """Complete an interrupted hold for its original review before replacing it."""
    if job.kind!='raw' or job.attempts<=1:
        return
    operations=FileOperation.objects.filter(job=job,details__role='hold')
    for op in operations.filter(state__in=['pending','conflict']).order_by('pk'):
        owner=next((r for r in Review.objects.filter(job=job,state__in=['preparing','retrying'])
                    if op.details.get('relative')==hold_relative(job,r,asset)),None)
        if (not owner or op.state!='pending' or op.expected_sha256!=asset.sha256 or
                op.details.get('asset')!=str(asset.pk) or op.details.get('kind')!='hardlink' or
                op.details.get('track') is not None or not config['MEDIA_WRITE_ENABLED']):
            raise ValueError('Reconcile the existing review hold before changing the review.')
        with retention.resource_lock('native-destination:'+op.destination):
            location=retention.execute(job,op,config,source_override=path)
            with retention.claim_guard(job):
                Review.objects.filter(pk=owner.pk,job=job).update(held_location=location,updated_at=timezone.now())
    # The hardlink transaction may have committed immediately before restart,
    # leaving only its review reference unfinished.
    for owner in Review.objects.filter(job=job,state__in=['preparing','retrying'],held_location=None):
        relative=hold_relative(job,owner,asset)
        receipt=operations.filter(state='done',details__relative=relative,details__asset=str(asset.pk),
                                  expected_sha256=asset.sha256).order_by('-created_at').first()
        if not receipt:
            continue
        location=Location.objects.get(path_key=receipt.resource_key,asset=asset,role='hold',relative_path=relative)
        if not verified_source(checked_path(location,config),asset.sha256):
            raise ValueError('Recorded review hold changed. Inspect the held audio before retrying.')
        with retention.claim_guard(job):
            Review.objects.filter(pk=owner.pk,job=job).update(held_location=location,updated_at=timezone.now())


def quality_binding(row,asset,track):
    if (row.kind!='raw' or row.result.get('asset_id')!=str(asset.pk) or
            row.result.get('track_id')!=str(track.pk) or
            (row.result.get('analysis') or {}).get('sha256')!=asset.sha256):
        raise ValueError('Quality review no longer matches the source and placement.')
    return {'purpose':'quality','asset':str(asset.pk),'track':str(track.pk),'sha256':asset.sha256}


def placement(track):
    return {'track':str(track.pk),'edition':str(track.edition_id),'recording':str(track.recording_id),
            'disc':track.disc,'position':track.position}


class StaffPlacementChanged(identity.SelectedPlacementError):
    """An automatic result cannot replace a prior decision for the same bytes."""


def approved_placement(asset,track,decision_id):
    return {**placement(track),'asset':str(asset.pk),'sha256':asset.sha256,'decision':decision_id}


def reopen_placement(job):
    """Detach only this original raw observation. Keep its former ID as history."""
    from .models import ReviewDecision
    result=job.result
    if job.kind!='raw' or not result.get('track_id') or not result.get('asset_id'):
        return
    prior={'track':result['track_id'],'asset':result['asset_id'],
           'sha256':(result.get('analysis') or {}).get('sha256')}
    # Pre-binding cases lack an immutable internal placement. An old staff
    # choice may be preserved only with the corresponding identity evidence.
    if 'staff_placement' not in result:
        approval=(ReviewDecision.objects.filter(review__job=job,decision__action='approve',
                  actor__isnull=False).order_by('-pk').first())
        if approval:
            selected=(Evidence.objects.filter(job=job,kind='identity').order_by('-pk')
                      .values_list('payload__selected',flat=True).first())
            track=Track.objects.filter(pk=prior['track']).first()
            if track and selected and approval.decision.get('candidate')==selected:
                result['staff_placement']={**placement(track),**prior,'decision':approval.pk}
            else:
                result['staff_placement']={'decision':approval.pk,'unbound':True}
    Location.objects.filter(pk=job.location_id,role='raw',generation=job.generation,
        signature=job.signature,asset_id=prior['asset'],track_id=prior['track']).update(
        track=None,updated_at=timezone.now())
    result['prior_placement']=prior
    result.pop('track_id')
    return prior


def playback_binding(review,job,asset,track):
    """One staff decision for one reviewed source and displayed placement."""
    from .identification_evidence import digest
    source=quality_binding(job,asset,track)
    if (review.job_id!=job.pk or job.result.get('review_id')!=str(review.pk)
            or (review.diagnostic or {}).get('preparation',source)!=source):
        raise ValueError('Quality review changed.')
    revision=digest([local_identity.text_for(track),str(track.edition.album_id),
        str(track.edition.album_artist_id),str(track.recording.artist_id),track.recording.title,
        track.edition.local_state,track.manual_fields,track.recording.manual_fields,track.edition.manual_fields])
    return {**source,**placement(track),'review':str(review.pk),'revision':revision}


def playback_current(job,asset,track,binding):
    from .models import ReviewDecision
    decision=(ReviewDecision.objects.select_related('review').filter(review__job=job,
        review__state='approved',actor__isnull=False,decision__action='playback_only')
        .order_by('-pk').first())
    if not decision or not isinstance(binding,dict) or decision.decision.get('binding')!=binding:
        return False
    try:
        return playback_binding(decision.review,job,asset,track)==binding
    except ValueError:
        return False


@transaction.atomic
def prepare_quality(job,asset,track):
    from .diagnostics import bind_review, observation
    row=queue.owned(job)
    binding=quality_binding(row,asset,track)
    reason='Quality uncertain or not eligible'
    preparing=Review.objects.select_for_update().filter(job=row,state='preparing')
    review=preparing.filter(reason=reason,diagnostic_code='QUALITY_REVIEW',
                            diagnostic__preparation=binding).order_by('-created_at','-pk').first()
    if review and ((review.diagnostic or {}).get('review_evidence',{}).get('attempt')!=row.attempts or
                   review.reviewcandidate_set.exists() or
                   (review.held_location_id and review.held_location.asset_id!=asset.pk)):
        review=None
    stale=preparing.exclude(pk=review.pk) if review else preparing
    stale.update(state='retrying',updated_at=timezone.now())
    if not review:
        facts=observation(row.result['analysis'],reason,[])
        facts['diagnostic']={**(facts.get('diagnostic') or {}),'preparation':binding}
        review=Review.objects.create(job=row,state='preparing',reason=reason,**facts)
        bind_review(review,row)
    return review


def suggestion_current(row,suggestion,options,local):
    from . import associations
    from .configuration import effective
    config=effective()
    if local.get('identification_policy')!=identification_policy.snapshot(config):
        return False
    return associations.current(suggestion,row.result.get('analysis') or {},config,
        existing={associations.target(o) for o in options},
        discover=not local.get('rejected_releases'))


@transaction.atomic
def save_candidates(job,options,reason,local,*,suggestion=None):
    from . import associations
    if suggestion:
        Control.objects.select_for_update().get(pk=1)
    row=queue.owned(job)
    def key(e):return ('local',e['local_track_id']) if e.get('local_track_id') else ('provider',e.get('release_id'),e.get('track_id'))
    fresh={key(o):o for o in options}
    endorsement=None
    if suggestion and suggestion_current(row,suggestion,options,local):
        if suggestion.extra:
            fresh[key(suggestion.extra)]=suggestion.extra
        for name,option in fresh.items():
            if associations.target(option)==suggestion.placement:
                fresh[name]={**option,'association':suggestion.proof}
        # Keep the original evidence for a possible rule change during hold
        # creation. Never rewrite an old candidate, decision or snapshot.
        endorsement=(suggestion,options,local)
        if 'album_context' in local:
            analysis=row.result['analysis']
            summary={**local['album_context'],'focus':
                'A saved rule suggests a placement. Compare its credit, disc and position before approval.'}
            summary['diagnostics']=identification_stats.diagnose(analysis,list(fresh.values()),reason,summary)
            local={**local,'album_context':summary}
            row.result={**row.result,'analysis':{**analysis,'album_context':summary}}
    preparing=Review.objects.filter(job=row,state='preparing')
    if local.get('rejected_releases'):
        # A previous approval of now-invalid provider evidence remains in
        # history, but cannot be automatically selected on a later retry.
        Review.objects.filter(job=row,state='approved').update(state='retrying')
    review=preparing.order_by('-created_at','-pk').first()
    existing={key(c.evidence):c.evidence for c in review.reviewcandidate_set.all()} if review else {}
    snapshot=Evidence.objects.create(job=row,kind='local_identity',payload=local)
    if (not review or review.diagnostic_code=='QUALITY_REVIEW' or review.reason!=reason or existing!=fresh
            or (review.diagnostic or {}).get('review_evidence',{}).get('attempt')!=row.attempts):
        # Preserve the old candidate/decision history and held source. A
        # rejected or changed release must not remain selectable in the new
        # review just because an earlier read-only attempt prepared it.
        preparing.update(state='retrying',updated_at=timezone.now())
        from .diagnostics import bind_review, observation
        facts = observation(row.result.get('analysis') or {}, reason, list(fresh.values()))
        review=Review.objects.create(job=row,state='preparing',reason=reason, **facts)
        bind_review(review,row,snapshot)
        ReviewCandidate.objects.bulk_create([ReviewCandidate(review=review,evidence=o,score=o['score']) for o in fresh.values()])
    # This object is passed directly to review_source. A resumed attempt
    # always prepares a fresh suggestion against its own evidence.
    review.endorsement=endorsement
    review.suggestion_context=local.get('album_context') if endorsement else None
    return review

def verified_source(path,expected):
    if not path.is_symlink() and path.is_file() and retention.digest(path)==expected:
        return path
    return None

class SourceChanged(ValueError):
    """Positive evidence that the current source differs from the job."""

@worker_runtime.decorate('Locate and check original source', lambda _: 'Source located')
def source_for(job,config,*,require_digest=False,verify=verified_source,audit=None,observe=None):
    # Workers need the verified path. Playback uses the same selection and
    # fallbacks but keeps the descriptor used to verify the winning candidate.
    # A sweep must also know about uncertainty hidden by fallback attempts.
    expected=(job.result.get('analysis') or {}).get('sha256')
    asset_id=job.result.get('asset_id')
    if not expected and asset_id:
        expected=AudioAsset.objects.filter(pk=asset_id).values_list('sha256',flat=True).first()
    if require_digest and not expected:
        raise ValueError('No recorded source digest for review')
    def checked(path,record):
        # Staff actions retain the exact location or operation that supplied
        # the verified file, including fallback to a permanent copy or stage.
        return observe(path,expected,record) if observe else verify(path,expected)
    review=Review.objects.filter(job=job,state__in=['approved','preparing','pending','retrying'],held_location__isnull=False).select_related('held_location').order_by('-created_at').first()
    if job.kind!='adopt' and review and expected:
        loc=review.held_location
        if audit:audit.observe('hold',loc.root,loc.relative_path)
        try:
            root=retention.role_root(config,'hold')
            if str(root)==loc.root:
                path=checked(retention.safe_path(root,loc.relative_path),loc)
                if path:return path
        except (OSError,ValueError) as exc:
            if audit:audit.failed(exc)
    # Prefer a retained copy of the same identified track to transient raw.
    prior=job.result.get('prior_placement') or {}
    track_id=job.result.get('track_id')
    if not track_id and prior.get('sha256')==expected and prior.get('asset')==asset_id:
        track_id=prior.get('track')
    if job.kind!='adopt' and expected and track_id:
        rows=Location.objects.filter(track_id=track_id,asset__sha256=expected,
            role__in=['pre-share','jellyfin'],present=True).order_by('pk')
        # Playback returns its connection before hashing. Materialize one
        # page at a time so no named cursor survives that handoff.
        page=list(rows[:64])
        while page:
            for loc in page:
                if audit:audit.observe(loc.role,loc.root,loc.relative_path)
                try:
                    path=checked(checked_path(loc,config),loc)
                    if path:return path
                except (OSError,ValueError) as exc:
                    if audit:audit.failed(exc)
            if len(page)<64:break
            page=list(rows.filter(pk__gt=page[-1].pk)[:64])
    loc=Location.objects.get(pk=job.location_id)
    if audit:audit.observe(loc.role,loc.root,loc.relative_path)
    try:
        if audit and loc.generation!=job.generation:
            raise SourceChanged('Source generation changed')
        if loc.generation!=job.generation or not loc.present:
            raise FileNotFoundError('Source no longer current')
        path=checked_path(loc,config)
        if loc.signature!=job.signature or not observation_matches(path.stat(),loc.signature,loc.portable_signature):
            raise SourceChanged('Source changed since discovery')
        if expected:
            path=checked(path,loc)
            if not path:
                raise SourceChanged('Source content changed')
        return path
    except (OSError,ValueError) as exc:
        if audit:audit.failed(exc)
        if job.kind=='adopt':raise
        # A link can complete before its database commit. Use only a recorded
        # matching destination, including a pending pre-share/Jellyfin link.
        for op in FileOperation.objects.filter(job=job,state__in=['pending','done']).order_by('-created_at'):
            d=op.details
            if d.get('role') not in ('hold','pre-share','jellyfin') or not expected or op.expected_sha256!=expected:
                continue
            if audit:audit.observe(d['role'],d.get('root'),d.get('relative'))
            try:
                root=retention.role_root(config,d['role'])
                if str(root)!=d['root']:continue
                path=retention.safe_path(root,d['relative'])
                if str(path)==op.destination:
                    verified=checked(path,op)
                    if verified:return verified
                elif audit:
                    audit.failed(ValueError('Recorded destination differs'))
                if d.get('kind')=='track_upgrade':
                    if audit and d.get('workspace'):
                        audit.observe('pre-share',str(retention.role_root(config,'pre-share')),'.mm-work')
                    staged=upgrades.intent_paths(op,config)[2]
                    verified=checked(staged,op)
                    if verified:return verified
            except (OSError,ValueError,KeyError) as exc:
                if audit:audit.failed(exc)
        raise

def finish(job,state,step,extra=None):
    with transaction.atomic():
        row=queue.owned(job)
        row.step=step;row.progress=100
        if extra:
            row.result={**row.result,**extra}
        queue.finish_locked(row,state)

def review_source(job,config,review,asset,path,*,automatic=None,defer=False,quality_track=None):
    held=None
    root=retention.role_root(config,'hold')
    if path and path.is_relative_to(root):
        held=Location.objects.filter(role='hold',root=str(root),asset=asset,
            relative_path=str(path.relative_to(root)),review__job=job,
            review__state__in=['retrying','approved','preparing']).first()
    if held:
        if not verified_source(checked_path(held,config),asset.sha256):
            raise ValueError('Held source changed before review.')
    elif job.kind!='adopt' and config['REVIEW_RETENTION']=='hold' and config['MEDIA_WRITE_ENABLED']:
        held=retention.retain(job,path,'hold',hold_relative(job,review,asset),asset,config)
    elif job.kind!='adopt' and config['REVIEW_RETENTION']=='hold':
        # The identity review may not have a current accepted placement.
        # Do not route its later retry through the retained-track shortcut.
        step='retention_disabled' if quality_track else 'review_hold_disabled'
        return finish(job,'blocked',step,{'asset_id':str(asset.pk),'review_id':str(review.pk)})
    if held:
        with retention.claim_guard(job):
            if not Review.objects.filter(pk=review.pk,job=job,state='preparing').update(
                    held_location=held,updated_at=timezone.now()):
                raise ValueError('Review changed while protecting the source.')
    # Apply an opt-in decision only after ordinary source protection succeeds.
    # All source I/O remains outside the database transaction.
    if automatic:
        path = source_for(job,config,require_digest=True)
    endorsement=getattr(review,'endorsement',None)
    with transaction.atomic():
        raw_only = job.kind == 'raw' and held is None
        if automatic or endorsement or raw_only:
            from .configuration import effective
            control=Control.objects.select_for_update().get(pk=1)
        if automatic:
            if (control.review_sweeping or control.paused or effective()!=config
                    or MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()):
                automatic=None
        row=queue.owned(job)
        current=Review.objects.select_for_update().get(pk=review.pk,job=row,state='preparing')
        if raw_only and not current.held_location_id:
            from .discovery import exclusion_patterns, excluded_path
            latest = effective()
            source = row.location
            if (not source or source.root != latest['RAW_FILES_DIRECTORY_PATH']
                    or source.generation != row.generation or not source.present
                    or excluded_path(source.relative_path, exclusion_patterns(latest['DISCOVERY_EXCLUDE_GLOBS']))):
                row.step = 'review_source_missing'
                queue.finish_locked(row, 'blocked', 'Raw review source is excluded or changed. '
                                    'Check discovery settings and the source before retrying.')
                return
        if quality_track and (current.diagnostic or {}).get('preparation')!=quality_binding(row,asset,quality_track):
            raise ValueError('Quality review changed while protecting the source.')
        if endorsement and not suggestion_current(row,*endorsement):
            # The source is already protected. Retire the old preparation
            # and carry its hold over to an unendorsed review.
            _,options,local=endorsement
            replacement=save_candidates(job,options,current.reason,local)
            if current.held_location_id:
                replacement.held_location_id=current.held_location_id
                replacement.save(update_fields=['held_location','updated_at'])
            current=replacement
            endorsement=None
        Review.objects.filter(job=row,state__in=['retrying','approved','preparing']).exclude(pk=current.pk).update(
            state='resolved',updated_at=timezone.now())
        row.result={**row.result,'asset_id':str(asset.pk),'review_id':str(current.pk),
                    'identification_policy':identification_policy.snapshot(config)}
        if row.result.get('manual_return') and not quality_track:
            # A once-approved candidate may have changed during registration.
            # Keep the same hold and audit trail on the replacement review.
            from .models import PlacementReturn
            prior = row.result['manual_return']
            if (current.held_location_id != row.location_id or
                    not PlacementReturn.objects.filter(review_id=prior['review'],review__job=row,
                        restored_at=None).update(review=current)):
                raise ValueError('The returned source or manual review changed.')
            row.result['manual_return'] = {**prior,'review':str(current.pk)}
            current.diagnostic_code='MANUAL_RETURN'
            current.save(update_fields=['diagnostic_code'])
            defer=False
        if not quality_track and not row.result.get('manual_return') and identification_wait.retry_provider(
                row,current,config,row.result.get('analysis',{})):
            return
        if not quality_track and not row.result.get('manual_return') and identification_wait.defer_frontier(
                row,current,config,row.result.get('analysis',{})):
            return
        stop = (row.result.get('analysis',{}).get('album_context') or {}).get('search_stop')
        if stop and not quality_track and current.diagnostic:
            current.diagnostic['search_stop']=stop
            current.save(update_fields=['diagnostic'])
        if defer and not quality_track and 'album_wait' not in row.result:
            return identification_wait.defer(row,current)
        if automatic and quality_track:
            decision={**automatic,'review':str(current.pk),'asset':str(asset.pk),'track':str(row.result['track_id'])}
            current.state='approved'
            current.reason='Quality review · automatic playback only · '+automatic['verdict']
            current.save(update_fields=['state','reason','updated_at'])
            Event.objects.create(job=row,kind='review_decision',message='Automatic playback only under '+automatic['rule'],
                                 data={**decision,'origin':'policy'})
            Evidence.objects.create(job=row,kind='automatic_review',payload=decision)
            queue.checkpoint(job,'retaining',85,{**row.result,'source':str(path),'automatic_playback_only':decision})
            return path
        if quality_track:
            row.result.pop('manual_playback_only',None)
            row.result.pop('automatic_playback_only',None)
        if endorsement:
            if review.suggestion_context:
                row.result['analysis']={**row.result['analysis'],'album_context':review.suggestion_context}
            Event.objects.create(job=row,kind='association_used',message='Scoped suggestion available',
                data={**endorsement[0].proof,'review':str(current.pk)})
        current.state='pending'
        current.save(update_fields=['state','updated_at'])
        row.step='quality_review' if quality_track else 'identity_review'
        if row.step=='identity_review':
            identification_stats.record(row)
            identity_progress.record(row,review=current)
        row.progress=100
        queue.finish_locked(row,'review')

def select_analysis_source(job, config, data):
    """Verify a resumed checkpoint once, pinning the actual selected descriptor."""
    if not data or data.get('version') != 2 or not data.get('sha256'):
        return AnalysisSource(job, source_for(job, config))
    selected = None

    def verify(path, expected):
        nonlocal selected
        # A pending upgrade may have a stage but no installed destination yet.
        # Let source_for try that verified fallback for an absent candidate.
        if path.is_symlink() or not path.is_file():
            return None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                return None
            with worker_runtime.timing('Verify file contents'):
                if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                    return None
            source = AnalysisSource(job, path)
            source.check(before)
            after = os.fstat(stream.fileno())
            source.check(after)
            if before.st_ctime_ns != after.st_ctime_ns:
                raise SourceChanged('Source changed during checkpoint verification')
            selected = source
            return path

    path = source_for(job, config, require_digest=True, verify=verify)
    if selected is None or selected.path != path or selected.expected != data['sha256']:
        raise SourceChanged('Checkpoint source was not verified')
    selected.check()
    return selected


def process(job,config):
    if job.kind=='enrich_artist':
        from . import enrichment
        return enrichment.process_artist(job,config)
    if job.kind=='enrich':
        from . import enrichment
        return enrichment.process(job,config)
    if job.kind=='metadata_update':
        from . import metadata_update
        return metadata_update.process(job,config)
    if job.kind=='publish':
        from . import publication
        return publication.process(job,config)
    if job.step in ('retaining','retention_disabled','existing_version_conflict','quality_conflict','equal_lossy_quality','competing_versions','destination_conflict','better_version_exists','existing_playback_version','partial_retention','metadata_required','adopted_version_protected','pending_track_operation') and job.result.get('track_id') and job.result.get('source'):
        track=Track.objects.select_related('edition__album_artist').get(pk=job.result['track_id'])
        asset=AudioAsset.objects.get(pk=job.result['asset_id'])
        if job.kind=='adopt':raise ValueError('Adoption cannot resume a media retention step')
        try:path=source_for(job,config,require_digest=True)
        except (OSError,ValueError):
            if not (job.result.get('metadata_copies') or job.result.get('metadata_copy')):raise
            path=None  # Allow immutable operations to recover without the original.
        reconcile_review_hold(job,config,path,asset)
        return retain_track(job,config,asset,track,path)
    if identification_wait.still_waiting(job,config):
        return
    job.result.pop('waiting_provider',None)
    job.result.pop('provider_poll',None)
    data=job.result.get('analysis')
    source=select_analysis_source(job,config,data)
    path=source.path
    if not data or data.get('version')!=2:
        queue.checkpoint(job,'analyzing_audio',10,{k:v for k,v in job.result.items()
            if k in ('asset_id','prior_disc','membership_resume','prior_placement','staff_placement','manual_return')})
        connections.close_all()
        data=audio.analyze(path,config,check_source=source.check,reuse=job.attempts==1)
        source.checkpoint(job,55,{**job.result,'analysis':data})
        # The checkpoint can wait on locks. Recheck the bytes across that boundary.
        if retention.digest(path)!=data['sha256']:
            raise ValueError('Source changed since analysis')
    elif not data.get('sha256'):
        raise SourceChanged('Audio checkpoint has no digest')
    # Existing version-2 audio/scanner checkpoints stay valid. Read only
    # newly supported embedded fields from the same verified source.
    if data.get('identification_metadata_version')!=1:
        from . import tag_adapter
        media, _, family = tag_adapter.read_normalized_tags(path)
        extended = tag_adapter.identification_tags(media,family)
        tags = dict(data['tags'])
        for key in ('copyright','phonographiccopyright','remixer','producer','publisher'):
            if key in extended:
                tags[key] = tag_adapter._dedupe(tags.get(key,[])+extended[key])
        if retention.digest(path)!=data['sha256']:
            raise ValueError('Source changed during embedded metadata refresh')
        data = {**data,'tags':tags,'identification_metadata_version':1}
    if job.kind == 'raw':
        from .musicbrainz_policy import raw_pass
        with raw_pass():
            return identify_source(job, config, source, data)
    return identify_source(job, config, source, data)


@search_metrics.observe
def identify_source(job, config, source, data):
    path=source.path
    # Use the observed original name, not an opaque held-file name.
    from .path_hints import filename
    original = '' if job.location.role == 'hold' else job.location.relative_path
    data = {**data, 'filename': filename(original, data['tags'])}
    from .discovery import identification_scope
    data['original_folder']=identification_scope(job.location.role,job.location.root,original)
    approved=Review.objects.filter(job=job,state='approved').first()
    if not approved:
        data.pop('album_context', None)
    data['identifiers'] = identifiers.claims(data['tags'])
    previous_disc = data.get('disc_evidence',{})
    saved=job.result.get('prior_disc') or {}
    if saved.get('sha256')==data['sha256'] and not previous_disc:
        previous_disc=saved.get('disc') or {}
    disc = disc_evidence.collect(job,config,path,data['tags'])
    if disc.get('held') and not previous_disc:
        previous_disc=Evidence.objects.filter(job=job,kind='audio_analysis_v2',
            payload__sha256=data['sha256'],payload__disc_evidence__isnull=False
        ).order_by('-pk').values_list('payload__disc_evidence',flat=True).first() or {}
    if (disc.get('held') and previous_disc.get('enabled') is True
            and previous_disc.get('ids')==disc['ids']):
        disc = {**previous_disc, 'held':True, 'historical':True}
    data['disc_evidence'] = disc
    policy = identification_policy.snapshot(config)
    duration=data['technical'].get('duration_ms')
    sections_enabled=policy['IDENTIFY_LOCAL_ACOUSTIC'] and policy['IDENTIFY_SECTIONS']
    saved_sections=data.pop('sections',None)
    attempts=data.pop('section_attempts',0)
    if sections_enabled:
        measured=section_audio.measurements(saved_sections,duration)
        if measured:
            data['sections']=measured
        elif not approved:
            # At most one acquisition per ordinary pass. Reconsideration starts
            # a new budget and never carries old match or conflict annotations.
            attempts=attempts if type(attempts) is int and attempts>=0 else 0
            if attempts<=config['PROCESSING_MAX_RETRIES']:
                family = data['technical'].get('format_family')
                key = (measurement_cache.source_key(path, data['sha256'], data['size'], family, 'ffmpeg')
                       if job.attempts == 1 else None)
                section_key = ('sections', key, duration, section_audio.ALGORITHM) if key else None
                measured = section_audio.measurements(measurement_cache.read(section_key), duration)
                if measured is None:
                    before = path.lstat()
                    measured=worker_runtime.run('Fingerprint audio sections',section_audio.analyze,
                        path,duration,result=lambda v:v['status'])
                    if retention.digest(path)!=data['sha256']:
                        raise ValueError('Source changed during section analysis')
                    clean = section_audio.measurements(measured, duration)
                    source.check(before)
                    if (key and clean and clean.get('parts') and before.st_ctime_ns == path.lstat().st_ctime_ns
                            and key == measurement_cache.source_key(path, data['sha256'], data['size'], family, 'ffmpeg')):
                        measurement_cache.remember(section_key, clean)
                elif retention.digest(path) != data['sha256']:
                    raise ValueError('Source changed before section reuse')
                data['sections']=measured
                if measured.get('transient'):
                    data['section_attempts']=attempts+1
            else:
                data['section_attempts']=attempts
                data['sections']={'status':'Section analysis retry limit reached','transient':True}
    search_metrics.start()
    prior=data.get('acoustid')
    if not policy['IDENTIFY_ACOUSTID']:
        data.pop('acoustid',None)
    elif (not isinstance(prior,dict) or prior.get('status') not in ('complete','too_short','not_configured')
          or not acoustid.current(data)):
        data.pop('acoustid',None)
        if not approved:
            data['acoustid']=worker_runtime.run('AcoustID recording lookup',acoustid.collect,
                config,path,duration,data['sha256'],size=data.get('size'),family=data['technical'].get('format_family'),
                reuse=job.attempts==1,check_source=source.check,result=lambda _: 'Lookup returned')
    source.checkpoint(job,60,{**job.result,'analysis':data},
                      prior_acoustid=prior if prior!=data.get('acoustid') else None)
    source.before_association(job,config)
    # Serialize the short evidence commit with the first installation of
    # either these exact bytes or a tag-only copy derived from them.
    with retention.screening_guard(data['sha256']):
        asset=worker_runtime.run('Save audio evidence',persist_analysis,job,data,source,result=lambda _: 'Evidence saved')
    reconcile_review_hold(job,config,path,asset)
    acoustic_matches=[]
    fingerprint_search={}
    if policy['IDENTIFY_LOCAL_ACOUSTIC']:
        matches=worker_runtime.run('Compare acoustic fingerprints',acoustic.candidates,
            data.get('fingerprint'),asset.pk,audit=fingerprint_search,result=lambda v:f'{len(v)} matches')
        if sections_enabled:
            matches=section_audio.combine(data.get('sections'),asset.pk,matches,audit=fingerprint_search)
        if data.get('sections'):
            data['sections']['conflicts']=[v for v in matches if v.get('conflicting')]
        acoustic_matches=[v for v in matches if not v.get('conflicting') and v['similarity'] >= policy['IDENTIFY_LOCAL_SIMILARITY']/100]
    exact=worker_runtime.run('Compare local recording evidence',local_identity.matches,asset,data,job.location_id,acoustic_matches,result=lambda v:f'{len(v)} matches')
    local_search=dict(exact_placements=len(catalog_agreement.exact_rows(exact)),
                      exact_overflow=any(v.get('exact_overflow') for v in exact),
                      acoustic_overflow=any(v.get('acoustic_overflow') for v in exact))
    local_search['fingerprints']=fingerprint_search
    local_choice=local_identity.choose(exact,data)
    if not approved and not local_choice:
        local_choice=catalog_agreement.local(exact,data,policy)
    known=[]
    if policy['IDENTIFY_CATALOG'] and not approved and not local_choice:
        known,local_choice=worker_runtime.run('Search catalog',catalog_search.find,data,policy,exact,summary=local_search)
    # Keep raw audio matches for provenance and exact-audio safeguards.
    # Use the catalog row for overlapping suggestions throughout the decision.
    by_track = {option['local_track_id']: option for option in exact}
    by_track.update((option['local_track_id'], option) for option in known)
    local_options = list(by_track.values())
    proposals = local_options
    if local_choice and local_choice not in local_options:
        proposals = local_options + [local_choice]
    identification_policy.assess_local(proposals, data, policy)
    if (local_choice and local_choice['method'] in ('exact_bytes','exact_pcm')
            and not local_identity.exact_enabled(local_choice,policy)):
        local_choice = None
    if local_choice and not approved and catalog_agreement.local_block(local_choice,data,policy):
        local_choice=None
    rejected_releases=[]
    context = None
    if not approved:
        context = worker_runtime.run('Collect album evidence',album_context.collect,job,asset,data,exact,policy)
        context[1]['local_search']=local_search
        if (not local_choice and job.kind=='raw' and policy['IDENTIFY_PROFILE']=='best_match'
                and not job.result.get('manual_return') and not job.result.get('staff_placement')
                and not context[1].get('conflicts')):
            from . import accepted_copy
            audit={}
            local_choice=accepted_copy.propose(asset,data,policy,config,exact,audit)
            if audit:
                context[1]['copy_comparison']=audit
        if job.result.get('membership_resume'):
            context[1]['membership_resume']=job.result['membership_resume']
    if approved:
        decision=approved.reviewdecision_set.order_by('-created_at','-pk').first()
        if not decision or not decision.decision.get('candidate'):
            raise ValueError('Approved identity candidate missing; reopen review')
        choice=decision.decision['candidate']
        options=[choice];reason=''
    elif local_choice:
        choice=local_choice
        options=list(local_options);reason=''
    else:
        try:
            # This one scheduling opportunity precedes any MusicBrainz request
            # on a fresh, checkpointed raw pass. Never interrupt a continuation.
            initial = (job.kind == 'raw' and job.attempts == 1 and source.original
                       and job.step == 'audio_analyzed' and not job.result.get('membership_resume')
                       and not (data.get('sections') or {}).get('transient')
                       and (data.get('acoustid') or {}).get('status') not in ('unavailable','cooldown')
                       and not (data.get('acoustid') or {}).get('transient'))
            with provider_slots.initial_lookup(initial):
                options,choice,reason=worker_runtime.run('Search MusicBrainz placements',identity.candidates,config,data,rejections=rejected_releases,context=context,frontier_job=job,result=lambda v:f'{len(v[0])} candidates')
        except provider_slots.YieldSlot:
            source.check()
            return identification_wait.yield_before_lookup(job)
        except (OSError,ValueError,identity.release_pages.DiscoveryError) as exc:
            if isinstance(exc, identity.providers.ProviderWait):
                # Preserve the normal source hold before deferring an unresolved placement.
                # A subsequent inherited pause in the same pass must not
                # erase an earlier request this worker actually sent.
                prior_wait=context[1].get('provider_wait') or {}
                wait=exc.details()
                if prior_wait.get('provider')==exc.provider and prior_wait.get('requested'):
                    wait['requested']=True
                context[1].update(shared_cooldown=not wait['requested'],provider_wait=wait)
            identity.search_gap(context[1], 'lookup_failure' if isinstance(exc,OSError)
                                else identity.discovery_gap(exc))
            temporary=isinstance(exc,OSError) and (not hasattr(exc,'code') or exc.code in identity.providers.TRANSIENT)
            if temporary:
                context[1]['temporary_provider']='musicbrainz'
            elif not exact and not known and not isinstance(exc,(
                    identity.providers.InvalidResponse, identity.release_pages.DiscoveryError)):
                raise
            options,choice,reason=[],None,'Provider evidence is incomplete. Retry the lookup or review available placements.'
            Evidence.objects.create(job=job,kind='provider_incomplete',payload={'error':str(exc)[:1000]})
        # Compare the existing exact-audio reference against every proposed
        # recording without treating its placement as an independent vote.
        for key in ('acoustic_comparison','recording_competition'):
            comparison=context[1].get(key) or {}
            if comparison.get('competition_version') and comparison.get('target') and not comparison.get('resolved'):
                reference=catalog_agreement.recording(exact)
                if reference and reference!=comparison['target']:
                    comparison['exact_catalog']='conflicts'
                elif reference and catalog_agreement.authorized(catalog_agreement.exact_rows(exact),data,policy,reference,resolved=True):
                    comparison['exact_catalog']='agrees'
                else:
                    comparison['exact_catalog']='unavailable'
        # A common recording alone cannot authorize an edition.
        if choice and not catalog_agreement.reconcile(exact,choice,data,policy):
            context[1]['catalog_agreement']='Recording or placement could not be reconciled'
            reason=choice.get('catalog_block') or 'Local exact audio and provider placement need comparison'
            choice['automatic_block'] = reason
            choice=None
        options=local_options+options
    if context:
        summary=context[1]
        summary['provider_retries']=job.result.get('provider_retries',0)
        summary['second_pass']='album_wait' in job.result
        summary['profile']=policy['IDENTIFY_PROFILE']
        summary['limits']=identification_policy.limits(policy)
        # Capture only the identification settings, never credentials or provider responses.
        summary['replay_policy'] = {k:v for k,v in policy.items() if k in identification_policy.METHODS}
        if choice:
            if choice not in options:
                options.append(choice)
            if 'assessment' not in choice:
                identification_policy.assess(choice,data)
            if choice.get('catalog_basis'):
                summary['catalog_agreement']=choice.get('catalog_agreement','Exact audio and embedded edition agree')
            summary['assessment']=choice['assessment']
            summary['gate_input']=identification_stats.gate_input(choice,data,summary)
            summary['profile_preview']=identification_stats.compare_profiles(policy,summary['gate_input'])
            block=catalog_agreement.final_reason(choice,data,policy,summary,observe=True)
            if block:
                choice['automatic_block'] = block
                choice=None
                reason=block
        if choice:
            from .witness_history import worker_route
            choice['catalog_proof']=catalog_agreement.catalog_proof(exact,choice)
            choice['route_code'] = worker_route(choice)
            summary['route']=choice.get('route') or choice.get('method')
        summary['acoustic_status']=(data.get('acoustid',{}).get('status','unavailable')
                                    if policy['IDENTIFY_ACOUSTID'] else 'disabled')
        if not choice:
            from .accepted_copy import recording_hint
            recording_hint(options,summary,data,policy)
        from .diagnostics import placement_explanation, shared_checks
        summary["shared_checks"] = shared_checks(options,summary)
        explanation = placement_explanation(options,summary,reason) if not choice else None
        if explanation:
            summary['placement_code'], reason = explanation
        if not choice:
            if local_search['exact_overflow']:
                reason+=' More exact audio placements exist. Search by track ID before choosing an edition.'
            if local_search.get('catalog_overflow'):
                reason+=' Catalog search found more than 32 placements. Narrow the search by track ID.'
        summary['diagnostics']=identification_stats.diagnose(data,options,reason,summary)
        from .identification_evidence import ENGINE
        summary['engine']=ENGINE
        summary['acoustic_minimum'] = policy['IDENTIFY_ACOUSTID_MIN']
        summary['acoustic_enabled'] = policy['IDENTIFY_ACOUSTID']
        identity.edition_evidence.describe(options,data,summary)
        summary['matching_assets']=[hit['asset_id'] for hit in acoustic_matches[:64]]
        summary['recording_support']=max((v.get('distinct_audio',0) for v in exact),default=0)
        summary['focus']=reason if explanation else identification_stats.focus(options,summary,reason)
        summary['special']=identification_stats.special(data)
        search_metrics.comparisons(summary)
        summary['attempt']=job.attempts
        from .identification_graph import persist
        summary['evidence_graph'] = persist(job,data,options,summary)
        summary['decision']=reason if not choice or choice.get('best_match') else 'Independent placement requirements met'
        if choice:
            from .identification_evidence import bind
            choice['decision_evidence'] = bind(choice,data,summary)
    if data.get('sections'):
        data['sections']['matches']=[hit for hit in acoustic_matches if hit.get('section_scores')]
    local={'byte_asset':str(asset.pk),'pcm_matches':list(AudioAsset.objects.filter(pcm_sha256=asset.pcm_sha256).exclude(pk=asset.pk).values_list('pk',flat=True)[:64]) if asset.pcm_sha256 else [],
           'acoustic_matches':acoustic_matches}
    local['pcm_matches']=[str(v) for v in local['pcm_matches']]
    if context:
        local['album_context']=context[1]
        data['album_context']=context[1]
        continuation = context[1].get('membership_resume')
        result = {**job.result,'analysis':data}
        if isinstance(continuation,dict):
            result['membership_resume'] = continuation
        else:
            result.pop('membership_resume',None)
        source.checkpoint(job,70,result)
    local['identification_policy']=policy
    local['catalog_matches']=exact
    local['local_search']=local_search
    local['acoustid']=data.get('acoustid',{})
    local['filename']=data.get('filename',{})
    if choice:
        if not choice.get('local_track_id'):
            release_id=choice['release_id']
            rejected_reason=None
            try:
                if approved and not identity.review_bound(config, data, choice):
                    raise identity.SelectedPlacementError('Reviewed provider evidence unavailable')
                release=identity.release_detail(config,release_id)
                if release is None:
                    rejected_reason='Release not found'
                else:
                    if choice.get('manifest_key') != identity.manifest_key(release):
                        raise identity.SelectedPlacementError('Release details changed')
                    expected_manifests = {release_id:choice['manifest_key']}
                    if approved:
                        # Waiting for staff may outlive the old cache. Require
                        # the identical reviewed content and a new live certificate.
                        selected_certificates = identity.release_certificates(config, expected_manifests)
                        if not selected_certificates:
                            raise identity.SelectedPlacementError('Approved release is no longer current')
                        local['reviewed_release_certificates'] = selected_certificates
                    else:
                        selected_certificates = choice.get('comparison_certificates') or {}
                        expected_manifests = {**(choice.get('country_peers') or {}),
                                              **choice.get('best_match_manifests',{}), **expected_manifests}
                    if context and choice.get('country_peers'):
                        for peer, expected in choice['country_peers'].items():
                            if peer == release_id:
                                continue
                            cached = identity.release_detail(config,peer,cache_only=True)
                            if not cached or identity.manifest_key(cached) != expected:
                                raise identity.SelectedPlacementError('Country alternatives changed')
                    if context and choice.get('short_track_exact'):
                        if identity.routes.short_track_slot(config,data,release)!=choice['track_id']:
                            raise identity.SelectedPlacementError('Short-track evidence changed')
            except identity.ReleaseEvidenceError as exc:
                rejected_reason=str(exc)
            except identity.providers.InvalidResponse:
                rejected_reason='Invalid or mismatched provider response'
            except identity.SelectedPlacementError:
                rejected_reason='Selected placement changed or disappeared'
            if rejected_reason:
                # Never register partial data, accept another candidate
                # automatically, or repeat the same invalid selection. Old
                # review approvals remain in history; the new review requires
                # a fresh decision and preserves other valid alternatives.
                identity.record_rejection(rejected_releases,release_id,rejected_reason)
                if context:
                    # Discovery already recorded individual manifest defects.
                    # A changed selection is a separate, noncontinuable gap.
                    identity.search_gap(context[1], 'rejected_release')
                options=[o for o in options if o.get('release_id')!=release_id]
                choice=None
                reason='Selected release is incomplete or has changed. Compare valid placements or identify manually.'
    if context and rejected_releases and not choice:
        context[1].pop('placement_code', None)
        context[1].pop('file_leaders', None)
        context[1].pop('check_album_tags', None)
        context[1].update(incomplete=True,decision=reason,focus=reason,route='')
        context[1]['diagnostics']=identification_stats.diagnose(data,options,reason,context[1])
        source.checkpoint(job,70,{**job.result,'analysis':data})
    local['rejected_releases']=rejected_releases
    if choice:
        # Provider lookup can outlive the original observation. An adoption
        # must still describe this exact permanent file at commit time.
        if job.kind=='adopt':
            source_for(job,config,require_digest=True)
        elif retention.digest(path)!=data['sha256']:
            raise ValueError('Source changed before registration')
        try:
            if context and choice.get('copy_proof') and not album_consensus.retained_files_current(
                    {'copy':choice['copy_proof']},config):
                raise identity.SelectedPlacementError('Retained copy changed or unavailable')
            if context and choice.get('retained_anchors') and not album_consensus.retained_files_current(
                    choice['retained_anchors'],config):
                raise identity.SelectedPlacementError('Retained witness bytes changed or unavailable')
            from . import return_review
            verified = return_review.prepare_restore(job, approved, config)
            source.before_association(job,config)
            with transaction.atomic():
                from .association_guard import fence
                fence(decision=context is not None)
                if context:
                    if policy['IDENTIFY_ACOUSTID']:
                        from .provider_keys import lock_acoustic_revision
                        lock_acoustic_revision()
                    # Refresh, registration and remember all take the group
                    # locks in this order, before acquiring job/catalog rows.
                    album_context.lock_scopes(context[1]['peer_scope'])
                row=queue.owned(job)
                if context:
                    album_consensus.fence(choice,context,row,release if not choice.get('local_track_id') else None)
                loc=Location.objects.select_for_update().get(pk=row.location_id)
                current=source.current(row,loc,asset)
                if (row.kind=='adopt' and not current) or (current and loc.asset_id!=asset.pk):
                    raise ValueError('Source association changed during identification. Reconcile before retrying.')
                identity.lock_key('native-catalog-identity')
                if choice.get('local_track_id'):
                    track=(Track.objects.select_for_update(of=('self','edition','recording'))
                           .select_related('edition__album_artist','recording__artist')
                           .filter(pk=choice['local_track_id']).first())
                    if (not track or local_identity.text_for(track)!=choice['text']
                            or str(track.recording_id)!=choice.get('recording_uuid',str(track.recording_id))):
                        raise identity.SelectedPlacementError('Local placement changed')
                    if approved:
                        reviewed=local_identity.candidate(track,data,'manual_catalog')
                        if not local_identity.current_approval(choice,reviewed,data):
                            raise identity.SelectedPlacementError('Reviewed local evidence changed')
                if context and choice.get('retained_anchors'):
                    from .configuration import effective
                    fresh = album_consensus.retained_anchors(context[0],release,effective(),lock=True)
                    if any(fresh.get(k)!=v for k,v in choice['retained_anchors'].items()):
                        raise identity.SelectedPlacementError('Retained witness changed')
                if context:
                    from .configuration import effective
                    current_config = effective()
                    if identification_policy.snapshot(current_config)!=policy:
                        raise ValueError('Identification policy changed. Retry with current settings.')
                    if policy['IDENTIFY_ACOUSTID'] and not acoustid.current(data,lock=True):
                        raise identity.SelectedPlacementError('AcoustID request, settings or cached evidence changed')
                    if not AudioAsset.objects.filter(pk=asset.pk,sha256=asset.sha256,
                                                     pcm_sha256=asset.pcm_sha256).exists():
                        raise identity.SelectedPlacementError('Audio identity changed before registration')
                    if not catalog_agreement.recheck(choice,asset,job.location_id,data,policy,config=current_config):
                        raise identity.SelectedPlacementError('Catalog candidates or exact audio proof changed')
                    from .provider_frontier import current_certificates
                    certificates = context[1].get('frontier_exclusions') or {}
                    if (any(identity.providers.request_key(current_config,'release/'+rid,identity.RELEASE_PARAMS)[2]
                            != cert['cache_key'] for rid,cert in certificates.items())
                            or not current_certificates(certificates,lock=True)):
                        raise identity.SelectedPlacementError('Provider exclusion evidence changed')
                    positive_certificates=context[1].get('frontier_comparisons') or {}
                    if (any(identity.providers.request_key(current_config,'release/'+rid,identity.RELEASE_PARAMS)[2]
                            != cert['cache_key'] for rid,cert in positive_certificates.items())
                            or not current_certificates(positive_certificates,lock=True)):
                        raise identity.SelectedPlacementError('Provider comparison evidence changed')
                    from .album_memberships import summary_current as current_memberships
                    if not current_memberships(current_config,context[1],lock=True):
                        raise identity.SelectedPlacementError('Recording membership evidence changed')
                    if choice.get('shared_resolution') or choice.get('best_match'):
                        from .recording_competition import current_inputs
                        from .best_match import competition
                        proof = (competition(context[1]) if choice.get('best_match') else
                                 context[1].get('acoustic_comparison') or {})
                        if proof.get('competition_version') and not current_inputs(current_config,proof,lock=True):
                            raise identity.SelectedPlacementError('Recording provider evidence changed')
                    from .identification_evidence import matches
                    if not matches(choice,data,context[1]):
                        raise identity.SelectedPlacementError('Bound identity evidence changed before registration')
                    if catalog_agreement.final_reason(choice,data,policy,context[1]):
                        if choice.get('shared_resolution') or choice.get('best_match'):
                            raise identity.SelectedPlacementError('Recording evidence changed before registration')
                        raise ValueError('Identity evidence changed before commit.')
                if not choice.get('local_track_id'):
                    from .configuration import effective
                    from .provider_frontier import discovery_current
                    current_config=effective()
                    identity.require_current_releases(current_config, expected_manifests, selected_certificates)
                    if context and not discovery_current(current_config,context[1],lock=True):
                        raise identity.SelectedPlacementError('Provider search or competing release evidence changed')
                    if not identity.provider_tracks_current([choice]):
                        raise identity.SelectedPlacementError('The selected track ISRC changed. Compare this placement again.')
                    track=identity.register(release,choice,automatic=context is not None,
                                            remixers=data['tags'].get('remixer'),source_tags=data['tags'])
                # Resolve provider placements to their internal identities
                # inside this transaction. A mismatch rolls registration
                # back and leaves the proposal available for staff review.
                restored = return_review.register(row,approved,asset,track,verified)
                binding=row.result.get('staff_placement')
                if approved and decision.actor_id is None and decision.decision.get('edition_reconciliation',{}).get('automatic'):
                    # This remains inferred and cannot become an independent peer.
                    binding=None
                elif approved:
                    binding=approved_placement(asset,track,decision.pk)
                elif binding and binding!=approved_placement(asset,track,binding['decision']):
                    raise StaffPlacementChanged()
                from . import placement_proof
                placement_proof.record(row,choice,asset,track,manual=bool(binding))
                if current:
                    loc.track=track;loc.save(update_fields=['track','updated_at'])
                if not binding:
                    identification_stats.record(row,choice,track.pk)
                    if context and current:
                        album_consensus.remember(row,choice)
                elif approved and decision.actor_id:
                    identification_stats.revision(row,track.pk)
                identity_progress.record(row,choice=choice,manual=bool(binding),track_id=track.pk)
                Evidence.objects.create(job=row,kind='identity',payload={'selected':choice,'alternatives':options,'local':local})
                if row.kind=='adopt':
                    Review.objects.filter(job=row,state__in=['approved','retrying','preparing']).update(
                        state='resolved',updated_at=timezone.now())
                    Edition.objects.filter(pk=track.edition_id).update(publication_dirty=True)
                    row.step='adopted_identity';row.progress=100
                    row.result={**row.result,'asset_id':str(asset.pk),'track_id':str(track.pk)}
                    identity_progress.permanent_audio(row,loc)
                    queue.finish_locked(row,'succeeded')
                    return
                # Retire the identity preview in the placement transaction.
                # Its candidates and hold remain available throughout retention.
                Review.objects.filter(job=row,state='preparing').update(state='retrying',updated_at=timezone.now())
                queue.checkpoint(job,'retaining',85,{'analysis':data,'identification_policy':policy,
                    'asset_id':str(asset.pk),'track_id':str(track.pk),'source':str(path),
                    'staff_placement':binding,**({'restored_copies':restored} if restored else {})})
        except StaffPlacementChanged:
            reason='Retry proposed a different placement from the previous staff decision. Compare the identity before approval.'
            choice['automatic_block']=reason
            context[1].update(decision=reason,focus=reason,route='')
            context[1]['diagnostics']=identification_stats.diagnose(data,options,reason,context[1])
            choice=None
        except identity.SelectedPlacementError as exc:
            reason='Catalog placement changed or has competing mappings. Compare the current evidence.'
            if choice.get('release_id'):
                identity.record_rejection(rejected_releases,choice['release_id'],'Selected placement changed or disappeared')
            elif approved:
                local['rejected_releases']=[{'reason':'Local placement changed'}]
            if context:
                from .registration_diagnostics import failure
                context[1]['registration']=failure(exc,choice,context[0])
                identity.search_gap(context[1], 'registration_changed')
                context[1].update(incomplete=True,decision=reason,focus=reason,route='')
                context[1]['diagnostics']=identification_stats.diagnose(data,options,reason,context[1])
                source.checkpoint(job,70,{**job.result,'analysis':data})
            options=[o for o in options if o is not choice]
            choice=None
        else:
            search_metrics.finish()
            return retain_track(job,config,asset,track,path)
    defer=bool(context and identification_wait.should_defer(job,config,context[1]) and not rejected_releases)
    if context and rejected_releases:
        summary['pass_reason']='incomplete'
    from . import associations
    # Do not inherit a previous review's endorsement on a new attempt.
    options=[{k:v for k,v in o.items() if k!='association'} if 'association' in o else o for o in options]
    suggestion,local['association_notice']=associations.prepare(
        options,data,config,discover=not local.get('rejected_releases'))
    search_metrics.finish()
    if context:
        source.checkpoint(job,70,{**job.result,'analysis':data})
    if job.kind=='adopt':
        # Ambiguous candidates must also belong to the bytes still present.
        source_for(job,config,require_digest=True)
        Evidence.objects.create(job=job,kind='adoption_unresolved',payload={'options':options,'reason':reason,'local':local})
        review=save_candidates(job,options,'Existing permanent file: '+reason,local,suggestion=suggestion)
        return review_source(job,config,review,asset,path,defer=defer)
    review=save_candidates(job,options,reason,local,suggestion=suggestion)
    return review_source(job,config,review,asset,path,defer=defer)

@worker_runtime.decorate('Retain eligible audio')
def retain_track(job,config,asset,track,source):
    if not config['MEDIA_WRITE_ENABLED']:
        return finish(job,'blocked','retention_disabled')
    asset=AudioAsset.objects.get(pk=asset.pk)
    screening=metadata.screening_revision(asset)
    lossless_eligible=upgrades.eligible_lossless(asset)
    native_lossy=upgrades.lossy(asset)
    manual_playback=job.result.get('manual_playback_only')
    decision=job.result.get('automatic_playback_only')
    playback_only=bool(manual_playback)
    if decision:
        # A resumed decision stays restricted to the same source and placement,
        # even if a later scan or a settings change would produce another result.
        if (job.kind!='raw' or decision.get('asset')!=str(asset.pk) or decision.get('track')!=str(track.pk)
                or not Review.objects.filter(pk=decision.get('review'),job=job,state='approved').exists()):
            raise ValueError('Recorded playback-only decision no longer matches this source and track')
        playback_only=True
    if not lossless_eligible and not native_lossy and not playback_only:
        review=prepare_quality(job,asset,track)
        rule=identification_policy.playback_rule(config,job.result.get('analysis'),asset) if job.kind=='raw' else None
        source=review_source(job,config,review,asset,source,automatic=rule,quality_track=track)
        if source is None:
            return
        playback_only=True
    roles=['pre-share','jellyfin'] if lossless_eligible and not playback_only else ['jellyfin']
    try:
        recorded={}
        for intent in FileOperation.objects.filter(job=job,state__in=['pending','conflict'],
                details__role__in=['pre-share','jellyfin']).values_list('details',flat=True):
            role=intent['role']
            if role not in roles or role in recorded or intent.get('track')!=str(track.pk):
                raise ValueError('Outstanding retention operations differ from the current placement or roles')
            recorded[role]=intent['relative']
    except ValueError as exc:
        return finish(job,'blocked','metadata_required',{'metadata_error':str(exc)})
    # Preserve the former blocker in history, not as a current failure on retry.
    if job.result.get('metadata_error') == 'Missing release year':
        with transaction.atomic():
            row=queue.owned(job)
            if row.result.get('metadata_error') == 'Missing release year':
                row.result.pop('metadata_error')
                row.save(update_fields=['result'])
                Event.objects.create(job=row,kind='release_year',message='Previous missing release year no longer blocks naming')
            job.result=row.result
    retained=[];outcomes={};reasons={};comparisons={}
    # Only a first pass over the discovered original can speculate. Holds,
    # staged copies and interrupted operations stay on the guarded path.
    premeasured=None
    if (job.kind=='raw' and job.attempts==1 and config['NUMBER_OF_WORKERS']>=2
            and source is not None and not recorded
            and config['LOCAL_AUDIO_ANALYSIS']!='none'
            and not any(key in job.result for key in ('metadata_copy','metadata_copies','metadata_role_results'))
            and (job.result.get('analysis') or {}).get('sha256')==asset.sha256
            and source==Path(job.location.root)/job.location.relative_path
            and not FileOperation.objects.filter(job=job).exists()
            and not FileOperation.objects.filter(details__track=str(track.pk),state__in=['pending','conflict']).exists()):
        from . import measurements
        try:
            observed=AnalysisSource(job,source)
            premeasured=measurements.premeasure(asset,source,config['LOCAL_AUDIO_ANALYSIS'],observed.check)
        except (OSError,ValueError,TypeError,KeyError,RuntimeError,ArithmeticError,MemoryError):
            # This is optional. Normal role preparation verifies the source
            # and handles measurement failures using its usual policy.
            pass
    with retention.resource_lock('native-edition:'+str(track.edition_id)), retention.resource_lock('native-track:'+str(track.pk)):
        # A correction can finish while we wait for the edition. Resolve
        # new paths, credits and artwork from the locked placement only.
        from .return_review import disputed
        if disputed(asset,track).exists():
            return finish(job,'blocked','metadata_required',{'metadata_error':'This placement was returned to review.'})
        locked_edition = track.edition_id
        track = Track.objects.select_related('edition__album_artist','edition__album',
                                             'recording__artist').get(pk=track.pk)
        if track.edition_id != locked_edition or str(track.pk) != job.result.get('track_id'):
            return finish(job,'blocked','metadata_required',{'metadata_error':'Placement changed before retention.'})
        if not recorded and metadata.screening_revision(AudioAsset.objects.get(pk=asset.pk))!=screening:
            return finish(job,'blocked','metadata_required',{'metadata_error':
                'Audio screening or precision changed while waiting for this placement. Review the source before retrying.'})
        # An in-flight Jellyfin intent keeps its recorded bytes and path.
        # A fresh operation needs the exact placement approved by staff.
        if manual_playback and not recorded and not playback_current(job,asset,track,manual_playback):
            if source is None:
                return finish(job,'blocked','metadata_required',{'metadata_error':
                    'Playback approval changed. Restore the original source for a new quality decision.'})
            review=prepare_quality(job,asset,track)
            return review_source(job,config,review,asset,source,quality_track=track)
        if FileOperation.objects.filter(details__track=str(track.pk),state__in=['pending','conflict']).exclude(job=job).exists():
            return finish(job,'blocked','pending_track_operation')
        from django.db.models import Q
        permanent=Location.objects.filter(track=track,present=True).filter(Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))
        if native_lossy or playback_only:
            candidates=permanent.filter(asset__quality__lossless__album_eligible=True).select_related('asset')
            for candidate in candidates.only('role','asset__quality').iterator():
                if upgrades.eligible_lossless(candidate.asset):
                    return finish(job,'blocked','better_version_exists',{
                        'retention_reasons':{'jellyfin':'An eligible lossless copy already exists for this placement.'},
                        'quality_comparisons':{}})
                reasons[candidate.role]='An earlier lossless flag lacks valid screening or precision evidence. The existing copy was preserved.'
        # Render only fresh destinations. Existing copies keep their managed
        # basename on upgrade, and interrupted operations own their paths.
        from . import naming
        extension=Path(job.location.relative_path).suffix.lower()
        existing_roles=set(permanent.values_list('role',flat=True))
        relatives={}
        blocked={}
        for role in roles:
            if role in recorded or role in existing_roles:
                continue
            try:
                relative=retention.target(track,extension,config,role)
                if not recorded:
                    with retention.fresh_destination(retention.role_root(config,role),role,relative,track,config):
                        pass
                naming.require_discoverable(relative,config)
                relatives[role]=relative
            except retention.DestinationConflict as exc:
                return finish(job,'blocked','destination_conflict',{'retention_outcomes':{role:'destination_conflict'},
                    'retention_reasons':{role:str(exc)},'cleanup_eligible':False})
            except ValueError as exc:
                if not recorded:
                    return finish(job,'blocked','metadata_required',{'metadata_error':str(exc)})
                # Another role may already have moved. Leave it recoverable.
                blocked[role]=str(exc)
        # Stage from the same original bytes independently for each role.
        # Existing legacy single-copy intents are resumed, never rewritten.
        from . import artwork, metadata_policy
        # One exact-edition candidate set for both role stages. Only optional
        # provider art is acquired; no raw or adopted media is modified.
        rules=[metadata_policy.for_output(role)['artwork']['front'] for role in roles]
        cover_candidates,cover_status=artwork.candidates(track.edition,config,
            targets=any(metadata_policy.artwork_target(r) and (r['size_kb'] or r['dimensions']) for r in rules))
        prepared={}
        resumed={role for role in roles if metadata.record_for(job,role)}
        # Share only the original audio proof across fresh copies in this pass.
        source_proofs={} if len(roles)>1 else None
        for role in roles:
            if role in blocked:
                continue
            # An interrupted role must be recoverable even when another role
            # cannot be reauthorized. Never generate a replacement snapshot.
            try:
                prepared[role]=worker_runtime.run('Prepare track metadata',metadata.prepare,
                    job,config,asset,track,source,role,cover_candidates,screening=screening,
                    source_proofs=source_proofs,premeasured=premeasured)
            except (OSError,ValueError,TypeError,KeyError,RuntimeError,MutagenError,AudioAsset.DoesNotExist):
                if role not in resumed:raise
                blocked[role]='Verified metadata stage is missing or could not be read. Inspect the recorded copy before retrying.'
        # Recheck after both potentially lengthy preparation steps. Do not
        # start either role if an uncommitted snapshot is no longer valid.
        for role in roles:
            if role in resumed and role not in blocked:
                try:
                    metadata.validate_raw_stage(job,config,asset,track,source,role,cover_candidates,*prepared[role])
                except (OSError,ValueError,TypeError,KeyError,RuntimeError,MutagenError,AudioAsset.DoesNotExist):
                    blocked[role]='Staged metadata no longer matches the current decision or cannot be verified. Keep the stage and inspect the original and output policy before reprocessing.'
        for role in roles:
            if blocked and role not in recorded:
                continue
            if role in blocked:
                continue
            output,role_source=prepared[role]
            status=metadata.role_status(job,role)
            if (status=='original_preserved' or role_source is None
                    or (lossless_eligible and not playback_only and not upgrades.eligible_lossless(output))):
                blocked[role]=(job.result.get('metadata_role_results',{}).get(role,{}).get('error')
                               or 'The prepared copy could not be verified for this role. Check its quality and metadata.')
                continue
            if playback_only:
                existing=Location.objects.filter(track=track,role=role,root=str(retention.role_root(config,role)),present=True).select_related('asset')
                if any(not row.asset_id or not metadata.equivalent(row.asset,output,track.pk) for row in existing):
                    return finish(job,'blocked','existing_playback_version')
            # The other role can take a long time. Reload both classifications
            # for each fresh install and fence reanalysis until it commits.
            # Pending operations keep their exact digest and recovery checks.
            with retention.screening_guard(asset.sha256,output.sha256):
                if role not in recorded:
                    try:
                        output=metadata.current_output(job,role,asset,output,screening)
                    except metadata.ScreeningChanged as exc:
                        blocked[role]=str(exc)
                        continue
                loc,outcome=upgrades.retain_best(job,role_source,role,relatives.get(role),output,config,track,reasons,comparisons,
                                                 extension=extension)
            outcomes[role]=outcome
            if not loc:
                if role=='jellyfin' and retained:
                    if outcome=='better_version_exists':
                        break
                    metadata.release_stage(job,config)
                    return finish(job,'blocked','partial_retention',{'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'quality_comparisons':comparisons,'cleanup_eligible':True})
                return finish(job,'blocked',outcome,{'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'quality_comparisons':comparisons,'cleanup_eligible':bool(retained)})
            retained.append(str(loc.pk))
            if outcome in ('retained','upgraded'):
                Edition.objects.filter(pk=track.edition_id).update(publication_dirty=True)
            else:
                # A byte-verified reuse can be the first observation after
                # an interrupted registration. The durable receipt deduplicates it.
                with retention.claim_guard(job):
                    identity_progress.permanent_audio(job,loc)
        if blocked:
            outcomes.update({role:'metadata_policy_blocked' for role in blocked})
            reasons.update(blocked)
            return finish(job,'blocked','partial_retention' if retained else 'metadata_required',
                {'metadata_error':next(iter(blocked.values())),'retained':retained,
                 'retention_outcomes':outcomes,'retention_reasons':reasons,
                 'quality_comparisons':comparisons,'cleanup_eligible':False})
        folder_result={'status':'not installed','message':cover_status}
        if 'jellyfin' in roles and Location.objects.filter(pk__in=retained,role='jellyfin',managed=True).exists():
            folder_result=artwork.folder_outcome(track.edition,config,cover_candidates,cover_status)

        with transaction.atomic():
            row=queue.owned(job)
            Review.objects.filter(job=row,state__in=['approved','retrying','preparing']).update(
                state='resolved',updated_at=timezone.now())
            row.step='retained';row.progress=100
            row.result.pop('metadata_error',None)
            row.result={**row.result,'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'quality_comparisons':comparisons,'cleanup_eligible':bool(retained),
                        'artwork':folder_result}
            queue.finish_locked(row,'succeeded')
        # Exact-PCM duplicates may have different tag bytes. The completed
        # job now carries the proof required to release a redundant stage.
        release_completed_stages(row,config)
