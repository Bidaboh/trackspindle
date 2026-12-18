"""Durable evidence, conservative identity and recoverable initial retention."""
from pathlib import Path
from django.db import transaction,connections
from . import audio, acoustic, pcm, identity, queue, retention, local_identity, acoustid, upgrades, metadata
from .discovery import checked_path, observation_matches
from .models import AudioAsset, Evidence, Location, Review, ReviewCandidate, FileOperation, Track, Edition, Event

@transaction.atomic
def persist_analysis(job,data):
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
    if preserve:
        data['retention_quality_basis']={'reason':'previously eligible identical bytes',
                                         'lossless':dict(asset.quality['lossless'])}
    else:
        data.pop('retention_quality_basis',None)
    acoustic.store(asset,data.get('fingerprint'))
    loc=Location.objects.select_for_update().get(pk=row.location_id)
    if loc.generation==row.generation and loc.signature==row.signature and loc.present:
        loc.asset=asset;loc.observed_tags=data['tags'];loc.save(update_fields=['asset','observed_tags','updated_at'])
    Evidence.objects.create(job=row,kind='audio_analysis_v2',payload=data)
    return asset

@transaction.atomic
def save_candidates(job,options,reason,local):
    row=queue.owned(job)
    review,_=Review.objects.get_or_create(job=row,state='preparing',defaults={'reason':reason})
    def key(e):return ('local',e['local_track_id']) if e.get('local_track_id') else ('provider',e.get('release_id'),e.get('track_id'))
    existing={key(c.evidence) for c in review.reviewcandidate_set.all()}
    ReviewCandidate.objects.bulk_create([ReviewCandidate(review=review,evidence=o,score=o['score']) for o in options if key(o) not in existing])
    Evidence.objects.create(job=row,kind='local_identity',payload=local)
    return review

def verified_source(path,expected):
    if not path.is_symlink() and path.is_file() and retention.digest(path)==expected:
        return path
    return None

def source_for(job,config,*,require_digest=False):
    expected=(job.result.get('analysis') or {}).get('sha256')
    asset_id=job.result.get('asset_id')
    if not expected and asset_id:
        expected=AudioAsset.objects.filter(pk=asset_id).values_list('sha256',flat=True).first()
    if require_digest and not expected:
        raise ValueError('No recorded source digest for review')
    review=Review.objects.filter(job=job,state__in=['approved','preparing','pending','retrying'],held_location__isnull=False).select_related('held_location').order_by('-created_at').first()
    if job.kind!='adopt' and review and expected:
        loc=review.held_location
        try:
            root=retention.role_root(config,'hold')
            if str(root)==loc.root:
                path=verified_source(retention.safe_path(root,loc.relative_path),expected)
                if path:return path
        except (OSError,ValueError):
            pass
    # Prefer a retained copy of the same identified track to transient raw.
    if job.kind!='adopt' and expected and job.result.get('track_id'):
        rows=Location.objects.filter(track_id=job.result['track_id'],asset__sha256=expected,role__in=['pre-share','jellyfin'],present=True)
        for loc in rows.iterator():
            try:
                path=verified_source(checked_path(loc,config),expected)
                if path:return path
            except (OSError,ValueError):
                continue
    loc=Location.objects.get(pk=job.location_id)
    try:
        if loc.generation!=job.generation or not loc.present:
            raise FileNotFoundError('Source no longer current')
        path=checked_path(loc,config)
        if loc.signature!=job.signature or not observation_matches(path.stat(),loc.signature,loc.portable_signature):
            raise ValueError('Source changed since discovery')
        if expected and not verified_source(path,expected):
            raise ValueError('Source content changed')
        return path
    except (OSError,ValueError):
        if job.kind=='adopt':raise
        # A link can complete before its database commit. Use only a recorded
        # matching destination, including a pending pre-share/Jellyfin link.
        for op in FileOperation.objects.filter(job=job,state__in=['pending','done']).order_by('-created_at'):
            d=op.details
            if d.get('role') not in ('hold','pre-share','jellyfin') or not expected or op.expected_sha256!=expected:
                continue
            try:
                root=retention.role_root(config,d['role'])
                if str(root)!=d['root']:continue
                path=retention.safe_path(root,d['relative'])
                if str(path)==op.destination and verified_source(path,expected):
                    return path
                if d.get('kind')=='track_upgrade':
                    staged=upgrades.intent_paths(op,config)[2]
                    if verified_source(staged,expected):
                        return staged
            except (OSError,ValueError,KeyError):
                continue
        raise

def finish(job,state,step,extra=None):
    with transaction.atomic():
        row=queue.owned(job)
        row.step=step;row.progress=100
        if extra:
            row.result={**row.result,**extra}
        queue.finish_locked(row,state)

def review_source(job,config,review,asset,path):
    old_hold=Review.objects.filter(job=job,held_location__isnull=False,state__in=['retrying','approved','preparing']).exclude(pk=review.pk).order_by('-created_at').first()
    if old_hold and Path(old_hold.held_location.root)/old_hold.held_location.relative_path==path:
        Review.objects.filter(pk=review.pk).update(held_location=old_hold.held_location)
    elif job.kind!='adopt' and config['REVIEW_RETENTION']=='hold' and config['MEDIA_WRITE_ENABLED']:
        loc=retention.retain(job,path,'hold',f'.review-hold/{review.pk}/{asset.sha256}{Path(job.location.relative_path).suffix.lower()}',asset,config)
        Review.objects.filter(pk=review.pk).update(held_location=loc)
    elif job.kind!='adopt' and config['REVIEW_RETENTION']=='hold':
        return finish(job,'blocked','retention_disabled',{'asset_id':str(asset.pk)})
    with transaction.atomic():
        row=queue.owned(job)
        Review.objects.filter(job=row,state__in=['retrying','approved']).exclude(pk=review.pk).update(state='resolved')
        Review.objects.filter(pk=review.pk).update(state='pending')
        row.step='quality_review' if review.reason.startswith('Quality') else 'identity_review'
        row.progress=100
        row.result={**row.result,'asset_id':str(asset.pk),'review_id':str(review.pk)}
        queue.finish_locked(row,'review')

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
    if job.step in ('retaining','retention_disabled','existing_version_conflict','quality_conflict','competing_versions','destination_conflict','better_version_exists','existing_playback_version','partial_retention','metadata_required','adopted_version_protected','pending_track_operation') and job.result.get('track_id') and job.result.get('source'):
        track=Track.objects.select_related('edition__album_artist').get(pk=job.result['track_id'])
        asset=AudioAsset.objects.get(pk=job.result['asset_id'])
        if job.kind=='adopt':raise ValueError('Adoption cannot resume a media retention step')
        if job.result.get('metadata_copy') and 'metadata_copies' not in job.result:
            _,path=metadata.resolve(job,config)
        else:
            try:path=source_for(job,config)
            except (OSError,ValueError):
                if not job.result.get('metadata_copies'):raise
                path=None  # Already staged roles can recover without raw.
        return retain_track(job,config,asset,track,path)
    data=job.result.get('analysis')
    path=source_for(job,config)
    if not data or data.get('version')!=2:
        queue.checkpoint(job,'analyzing_audio',10,{})
        connections.close_all()
        data=audio.analyze(path,config)
        queue.checkpoint(job,'audio_analyzed',55,{'analysis':data})
    if retention.digest(path)!=data['sha256']:
        raise ValueError('Source changed since analysis')
    # Use the observed original name, not an opaque held-file name.
    data['filename']=local_identity.filename(Path(job.location.root)/job.location.relative_path)
    if 'acoustid' not in data:
        data['acoustid']=acoustid.collect(config,path,data['technical'].get('duration_ms',0))
        queue.checkpoint(job,'audio_analyzed',60,{'analysis':data})
    asset=persist_analysis(job,data)
    acoustic_matches=acoustic.candidates(data.get('fingerprint'),asset.pk)
    exact=local_identity.matches(asset,data,job.location_id,acoustic_matches)
    local_choice=local_identity.choose(exact,data)
    approved=Review.objects.filter(job=job,state='approved').first()
    if approved:
        decision=approved.reviewdecision_set.order_by('-created_at','-pk').first()
        if not decision or not decision.decision.get('candidate'):
            raise ValueError('Approved identity candidate missing; reopen review')
        choice=decision.decision['candidate']
        options=[choice];reason=''
    elif local_choice:
        choice=local_choice
        options=[];reason=''
    else:
        try:
            options,choice,reason=identity.candidates(config,data)
        except (OSError,ValueError,identity.release_pages.DiscoveryError) as exc:
            if not exact:raise
            options,choice,reason=[],None,'Provider unavailable or incomplete; local placements require review'
            Evidence.objects.create(job=job,kind='provider_incomplete',payload={'error':str(exc)[:1000]})
        # An inconsistent exact local placement is not overridden by an automatic provider decision.
        if choice and any(v['method'] in ('exact_bytes','exact_pcm') for v in exact):
            choice=None
            reason='Local exact audio and provider placement need comparison'
        options=exact+options
    local={'byte_asset':str(asset.pk),'pcm_matches':list(AudioAsset.objects.filter(pcm_sha256=asset.pcm_sha256).exclude(pk=asset.pk).values_list('pk',flat=True)[:64]) if asset.pcm_sha256 else [],
           'acoustic_matches':acoustic_matches}
    local['pcm_matches']=[str(v) for v in local['pcm_matches']]
    local['catalog_matches']=exact
    local['acoustid']=data.get('acoustid',{})
    local['filename']=data.get('filename',{})
    if choice:
        if retention.digest(path)!=data['sha256']:
            raise ValueError('Source changed during provider identification')
        if choice.get('local_track_id'):
            track=Track.objects.select_related('edition__album_artist').get(pk=choice['local_track_id'])
        else:
            release=identity.release_detail(config,choice['release_id'])
            if release is None:
                raise ValueError('Selected release unavailable')
            track=identity.register(release,choice)
        # Provider lookup can outlive the original observation. An adoption
        # must still describe this exact permanent file at commit time.
        if job.kind=='adopt':
            source_for(job,config,require_digest=True)
        with transaction.atomic():
            row=queue.owned(job)
            loc=Location.objects.select_for_update().get(pk=row.location_id)
            current=loc.generation==row.generation and loc.signature==row.signature and loc.present
            if row.kind=='adopt' and (not current or loc.asset_id!=asset.pk):
                raise ValueError('Permanent file changed during identification. Reconcile before retrying.')
            if current:
                loc.track=track;loc.save(update_fields=['track','updated_at'])
            Evidence.objects.create(job=row,kind='identity',payload={'selected':choice,'alternatives':options,'local':local})
            if row.kind=='adopt':
                Review.objects.filter(job=row,state__in=['approved','retrying']).update(state='resolved')
                Edition.objects.filter(pk=track.edition_id).update(publication_dirty=True)
                row.step='adopted_identity';row.progress=100
                row.result={**row.result,'asset_id':str(asset.pk),'track_id':str(track.pk)}
                queue.finish_locked(row,'succeeded')
                return
        queue.checkpoint(job,'retaining',85,{'analysis':data,'asset_id':str(asset.pk),'track_id':str(track.pk),'source':str(path)})
        return retain_track(job,config,asset,track,path)
    if job.kind=='adopt':
        # Ambiguous candidates must also belong to the bytes still present.
        source_for(job,config,require_digest=True)
        Evidence.objects.create(job=job,kind='adoption_unresolved',payload={'options':options,'reason':reason,'local':local})
        review=save_candidates(job,options,'Existing permanent file: '+reason,local)
        return review_source(job,config,review,asset,path)
    review=save_candidates(job,options,reason,local)
    return review_source(job,config,review,asset,path)

def retain_track(job,config,asset,track,source):
    if not config['MEDIA_WRITE_ENABLED']:
        return finish(job,'blocked','retention_disabled')
    lossless_eligible=upgrades.eligible_lossless(asset)
    native_lossy=upgrades.lossy(asset)
    manual_playback=bool(job.result.get('manual_playback_only')) and Review.objects.filter(job=job,state='approved',reviewdecision__decision__action='playback_only').exists()
    if not lossless_eligible and not native_lossy and not manual_playback:
        review,_=Review.objects.get_or_create(job=job,state='preparing',defaults={'reason':'Quality uncertain or not eligible'})
        return review_source(job,config,review,asset,source)
    roles=['pre-share','jellyfin'] if lossless_eligible and not manual_playback else ['jellyfin']
    try:
        relatives={role:retention.target(track,Path(job.location.relative_path).suffix,config,role) for role in roles}
    except ValueError as exc:
        return finish(job,'blocked','metadata_required',{'metadata_error':str(exc)})
    retained=[];outcomes={};reasons={}
    with retention.resource_lock('native-edition:'+str(track.edition_id)), retention.resource_lock('native-track:'+str(track.pk)):
        if FileOperation.objects.filter(details__track=str(track.pk),state__in=['pending','conflict']).exclude(job=job).exists():
            return finish(job,'blocked','pending_track_operation')
        from django.db.models import Q
        permanent=Location.objects.filter(track=track,present=True).filter(Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))
        if (native_lossy or manual_playback) and permanent.filter(asset__quality__lossless__album_eligible=True).exists():
            return finish(job,'blocked','better_version_exists')
        # Stage from the same original bytes independently for each role.
        # Existing legacy single-copy intents are resumed, never rewritten.
        from . import artwork, metadata_policy
        # One exact-edition candidate set for both role stages. Only optional
        # provider art is acquired; no raw or adopted media is modified.
        rules=[metadata_policy.for_output(role)['artwork']['front'] for role in roles]
        cover_candidates,cover_status=artwork.candidates(track.edition,config,
            targets=any(metadata_policy.artwork_target(r) and (r['size_kb'] or r['dimensions']) for r in rules))
        prepared={}
        for role in roles:
            prepared[role]=metadata.prepare(job,config,asset,track,source,role,cover_candidates)
        for role in roles:
            output,role_source=prepared[role]
            status=metadata.role_status(job,role)
            if (status=='original_preserved' or role_source is None
                    or (lossless_eligible and not manual_playback and not upgrades.eligible_lossless(output))):
                outcomes[role]='metadata_policy_blocked'
                return finish(job,'blocked','partial_retention' if retained else 'metadata_required',
                    {'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'cleanup_eligible':bool(retained)})
            if manual_playback:
                existing=Location.objects.filter(track=track,role=role,root=str(retention.role_root(config,role)),present=True).select_related('asset')
                if any(not row.asset_id or not metadata.equivalent(row.asset,output,track.pk) for row in existing):
                    return finish(job,'blocked','existing_playback_version')
            loc,outcome=upgrades.retain_best(job,role_source,role,relatives[role],output,config,track,reasons)
            outcomes[role]=outcome
            if not loc:
                if role=='jellyfin' and retained:
                    if outcome=='better_version_exists':
                        break
                    metadata.release_stage(job,config)
                    return finish(job,'blocked','partial_retention',{'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'cleanup_eligible':True})
                return finish(job,'blocked',outcome,{'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'cleanup_eligible':bool(retained)})
            retained.append(str(loc.pk))
            if outcome in ('retained','upgraded'):
                Edition.objects.filter(pk=track.edition_id).update(publication_dirty=True)
        folder_result={'status':'not installed','message':cover_status}
        if 'jellyfin' in roles and Location.objects.filter(pk__in=retained,role='jellyfin',managed=True).exists():
            folder_result=artwork.folder_outcome(track.edition,config,cover_candidates,cover_status)

        metadata.release_stage(job,config)
        with transaction.atomic():
            row=queue.owned(job)
            Review.objects.filter(job=row,state__in=['approved','retrying']).update(state='resolved')
            row.step='retained';row.progress=100
            row.result={**row.result,'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'cleanup_eligible':bool(retained),
                        'artwork':folder_result}
            queue.finish_locked(row,'succeeded')
        # An independently prepared exact-PCM duplicate may have different
        # tag bytes. Keep its stage recoverable until success is durable.
        for role,outcome in outcomes.items():
            if outcome=='already_retained_exact_pcm':
                record=metadata.record_for(row,role)
                if record and record['role']==role:
                    metadata.release_record(row,config,record)
