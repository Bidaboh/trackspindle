"""Durable evidence, conservative identity and recoverable initial retention."""
from pathlib import Path
from django.db import transaction,connections
from . import catalog_agreement, album_consensus, identification_wait, identification_stats, disc_evidence, album_context, identification_policy, identifiers
from . import identity_progress, catalog_search, section_audio, audio, acoustic, pcm, identity, queue, retention, local_identity, acoustid, upgrades, metadata, worker_runtime
from .discovery import checked_path, observation_matches
from .models import Control, MaintenanceEvent, AudioAsset, Evidence, Location, Review, ReviewCandidate, FileOperation, Track, Edition, Event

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
    section_audio.store(asset,data.get('sections'))
    acoustic.store(asset,data.get('fingerprint'))
    loc=Location.objects.select_for_update().get(pk=row.location_id)
    if loc.generation==row.generation and loc.signature==row.signature and loc.present:
        loc.asset=asset;loc.observed_tags=data['tags'];loc.save(update_fields=['asset','observed_tags','updated_at'])
    Evidence.objects.create(job=row,kind='audio_analysis_v2',payload=data)
    return asset

@transaction.atomic
def save_candidates(job,options,reason,local):
    row=queue.owned(job)
    def key(e):return ('local',e['local_track_id']) if e.get('local_track_id') else ('provider',e.get('release_id'),e.get('track_id'))
    fresh={key(o):o for o in options}
    preparing=Review.objects.filter(job=row,state='preparing')
    if local.get('rejected_releases'):
        # A previous approval of now-invalid provider evidence remains in
        # history, but cannot be automatically selected on a later retry.
        Review.objects.filter(job=row,state='approved').update(state='retrying')
    review=preparing.order_by('-created_at','-pk').first()
    existing={key(c.evidence):c.evidence for c in review.reviewcandidate_set.all()} if review else {}
    if not review or review.reason!=reason or existing!=fresh:
        # Preserve the old candidate/decision history and held source. A
        # rejected or changed release must not remain selectable in the new
        # review just because an earlier read-only attempt prepared it.
        preparing.update(state='retrying')
        from .diagnostics import observation
        facts = observation(row.result.get('analysis') or {}, reason, list(fresh.values()))
        review=Review.objects.create(job=row,state='preparing',reason=reason, **facts)
        ReviewCandidate.objects.bulk_create([ReviewCandidate(review=review,evidence=o,score=o['score']) for o in fresh.values()])
    for candidate in fresh.values():
        if candidate.get('association'):
            Event.objects.create(job=row,kind='association_used',message='Scoped suggestion available',
                data={**candidate['association'],'review':str(review.pk)})
    Evidence.objects.create(job=row,kind='local_identity',payload=local)
    return review

def verified_source(path,expected):
    if not path.is_symlink() and path.is_file() and retention.digest(path)==expected:
        return path
    return None

@worker_runtime.decorate('Locate and check original source', lambda _: 'Source located')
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

def review_source(job,config,review,asset,path,*,automatic=None,defer=False):
    old_hold=Review.objects.filter(job=job,held_location__isnull=False,state__in=['retrying','approved','preparing']).exclude(pk=review.pk).order_by('-created_at').first()
    if old_hold and Path(old_hold.held_location.root)/old_hold.held_location.relative_path==path:
        Review.objects.filter(pk=review.pk).update(held_location=old_hold.held_location)
    elif job.kind!='adopt' and config['REVIEW_RETENTION']=='hold' and config['MEDIA_WRITE_ENABLED']:
        loc=retention.retain(job,path,'hold',f'.review-hold/{review.pk}/{asset.sha256}{Path(job.location.relative_path).suffix.lower()}',asset,config)
        Review.objects.filter(pk=review.pk).update(held_location=loc)
    elif job.kind!='adopt' and config['REVIEW_RETENTION']=='hold':
        # The identity review may not have a current accepted placement.
        # Do not route its later retry through the retained-track shortcut.
        step='retention_disabled' if review.reason.startswith('Quality') else 'review_hold_disabled'
        return finish(job,'blocked',step,{'asset_id':str(asset.pk),'review_id':str(review.pk)})
    # Apply an opt-in decision only after ordinary source protection succeeds.
    # All source I/O remains outside the database transaction.
    if automatic:
        path = source_for(job,config,require_digest=True)
    with transaction.atomic():
        if automatic:
            from .configuration import effective
            control=Control.objects.select_for_update().get(pk=1)
            if (control.review_sweeping or control.paused or effective()!=config
                    or MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()):
                automatic=None
        row=queue.owned(job)
        current=Review.objects.select_for_update().get(pk=review.pk,job=row,state='preparing')
        Review.objects.filter(job=row,state__in=['retrying','approved']).exclude(pk=review.pk).update(state='resolved')
        row.result={**row.result,'asset_id':str(asset.pk),'review_id':str(review.pk),
                    'identification_policy':identification_policy.snapshot(config)}
        if not current.reason.startswith('Quality') and identification_wait.retry_provider(
                row,current,config,row.result.get('analysis',{})):
            return
        if not current.reason.startswith('Quality') and identification_wait.defer_frontier(
                row,current,config,row.result.get('analysis',{})):
            return
        if defer and not current.reason.startswith('Quality') and 'album_wait' not in row.result:
            return identification_wait.defer(row,current)
        if automatic and row.kind=='raw' and row.result.get('track_id') and current.reason.startswith('Quality'):
            decision={**automatic,'review':str(current.pk),'asset':str(asset.pk),'track':str(row.result['track_id'])}
            current.state='approved'
            current.reason='Quality review · automatic playback only · '+automatic['verdict']
            current.save(update_fields=['state','reason','updated_at'])
            Event.objects.create(job=row,kind='review_decision',message='Automatic playback only under '+automatic['rule'],
                                 data={**decision,'origin':'policy'})
            Evidence.objects.create(job=row,kind='automatic_review',payload=decision)
            queue.checkpoint(job,'retaining',85,{**row.result,'source':str(path),'automatic_playback_only':decision})
            return path
        current.state='pending'
        current.save(update_fields=['state','updated_at'])
        row.step='quality_review' if review.reason.startswith('Quality') else 'identity_review'
        if row.step=='identity_review':
            identification_stats.record(row)
            identity_progress.record(row,review=current)
        row.progress=100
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
    if job.step in ('retaining','retention_disabled','existing_version_conflict','quality_conflict','equal_lossy_quality','competing_versions','destination_conflict','better_version_exists','existing_playback_version','partial_retention','metadata_required','adopted_version_protected','pending_track_operation') and job.result.get('track_id') and job.result.get('source'):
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
    if identification_wait.still_waiting(job,config):
        return
    data=job.result.get('analysis')
    path=source_for(job,config)
    if not data or data.get('version')!=2:
        queue.checkpoint(job,'analyzing_audio',10,{k:v for k,v in job.result.items() if k in ('asset_id','prior_disc','membership_resume')})
        connections.close_all()
        data=audio.analyze(path,config)
        queue.checkpoint(job,'audio_analyzed',55,{**job.result,'analysis':data})
    if retention.digest(path)!=data['sha256']:
        raise ValueError('Source changed since analysis')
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
            return identify_source(job, config, path, data)
    return identify_source(job, config, path, data)


def identify_source(job, config, path, data):
    # Use the observed original name, not an opaque held-file name.
    data = {**data, 'filename': local_identity.filename(job.location.relative_path, data['tags'])}
    from .discovery import identification_scope
    data['original_folder']=identification_scope(job.location.role,job.location.root,job.location.relative_path)
    approved=Review.objects.filter(job=job,state='approved').first()
    if not approved:
        data.pop('album_context', None)
    data['identifiers'] = identifiers.claims(data['tags'])
    previous_disc = data.get('disc_evidence',{})
    saved=job.result.get('prior_disc') or {}
    if saved.get('sha256')==data['sha256'] and not previous_disc.get('claims'):
        previous_disc=saved['disc']
    disc = disc_evidence.collect(job,config,path,data['tags'])
    if disc.get('held') and not previous_disc.get('claims'):
        previous_disc=Evidence.objects.filter(job=job,kind='audio_analysis_v2',
            payload__sha256=data['sha256'],payload__disc_evidence__claims__0__isnull=False
        ).order_by('-pk').values_list('payload__disc_evidence',flat=True).first() or {}
    if disc.get('held') and previous_disc.get('claims'):
        disc = {**previous_disc, 'held':True, 'historical':True}
    data['disc_evidence'] = disc
    policy = identification_policy.snapshot(config)
    sections_enabled=policy['IDENTIFY_LOCAL_ACOUSTIC'] and policy['IDENTIFY_SECTIONS']
    if not sections_enabled:
        data.pop('sections',None)
    if sections_enabled and not approved and not data.get('sections'):
        data['sections']=worker_runtime.run('Fingerprint audio sections',section_audio.analyze,
            path,data['technical']['duration_ms'],result=lambda v:v['status'])
        if retention.digest(path)!=data['sha256']:
            raise ValueError('Source changed during section analysis')
    prior=data.get('acoustid') or {}
    if not approved and policy['IDENTIFY_ACOUSTID'] and (
            not prior or prior.get('transient') or prior.get('status')=='cooldown'):
        data['acoustid']=worker_runtime.run('AcoustID recording lookup', acoustid.collect, config,path,data['technical'].get('duration_ms',0),result=lambda _: 'Lookup returned')
    queue.checkpoint(job,'audio_analyzed',60,{**job.result, 'analysis':data})
    asset=worker_runtime.run('Save audio evidence',persist_analysis,job,data,result=lambda _: 'Evidence saved')
    acoustic_matches=[]
    if policy['IDENTIFY_LOCAL_ACOUSTIC']:
        matches=worker_runtime.run('Compare acoustic fingerprints',acoustic.candidates,data.get('fingerprint'),asset.pk,result=lambda v:f'{len(v)} matches')
        if sections_enabled:
            matches=section_audio.combine(data.get('sections'),asset.pk,matches)
        if data.get('sections'):
            data['sections']['conflicts']=[v for v in matches if v.get('conflicting')]
        acoustic_matches=[v for v in matches if not v.get('conflicting') and v['similarity'] >= policy['IDENTIFY_LOCAL_SIMILARITY']/100]
    exact=worker_runtime.run('Compare local recording evidence',local_identity.matches,asset,data,job.location_id,acoustic_matches,result=lambda v:f'{len(v)} matches')
    local_choice=local_identity.choose(exact,data)
    if not approved and not local_choice:
        local_choice=catalog_agreement.local(exact,data,policy)
    known=[]
    if policy['IDENTIFY_CATALOG'] and not approved and not local_choice:
        known,local_choice=catalog_search.find(data,policy,exact)
    # Keep raw audio matches for provenance and exact-audio safeguards.
    # Use the catalog row for overlapping suggestions throughout the decision.
    by_track = {option['local_track_id']: option for option in exact}
    by_track.update((option['local_track_id'], option) for option in known)
    local_options = list(by_track.values())
    proposals = local_options
    if local_choice and local_choice not in local_options:
        proposals = local_options + [local_choice]
    identification_policy.assess_local(proposals, data, policy)
    if local_choice and local_choice['method'] in ('exact_bytes','exact_pcm'):
        identical = local_choice['exact_bytes']
        if ((identical and not policy['IDENTIFY_EXACT_BYTES']) or
                (not identical and (not policy['IDENTIFY_EXACT_PCM']
                                    or local_choice['duration_delta_ms'] > policy['IDENTIFY_DURATION_MS']))):
            local_choice = None
    if local_choice and not approved and catalog_agreement.local_block(local_choice,data,policy):
        local_choice=None
    rejected_releases=[]
    context = None
    if not approved:
        context = album_context.collect(job,asset,data,exact,policy)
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
            options,choice,reason=worker_runtime.run('Search MusicBrainz placements',identity.candidates,config,data,rejections=rejected_releases,context=context,frontier_job=job,result=lambda v:f'{len(v[0])} candidates')
        except (OSError,ValueError,identity.release_pages.DiscoveryError) as exc:
            if isinstance(exc, identity.providers.ProviderWait) and not exc.requested:
                # Preserve the normal source hold before deferring an unresolved placement.
                context[1]['shared_cooldown'] = True
            identity.search_gap(context[1], 'lookup_failure' if isinstance(exc,OSError)
                                else identity.discovery_gap(exc))
            temporary=isinstance(exc,OSError) and (not hasattr(exc,'code') or exc.code in identity.providers.TRANSIENT)
            if temporary:
                context[1]['temporary_provider']='musicbrainz'
            elif not exact and not known:
                raise
            options,choice,reason=[],None,'Provider unavailable or incomplete; local placements require review'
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
        if choice and choice.get('shared_resolution'):
            choice['catalog_basis'] = sorted(o['local_track_id'] for o in catalog_agreement.exact_rows(exact))
        if choice and not catalog_agreement.reconcile(exact,choice,data,policy):
            context[1]['catalog_agreement']='Recording or placement could not be reconciled'
            reason='Local exact audio and provider placement need comparison'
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
            choice['route_code'] = worker_route(choice)
            summary['route']=choice.get('route') or choice.get('method')
        summary['acoustic_status']=(data.get('acoustid',{}).get('status','unavailable')
                                    if policy['IDENTIFY_ACOUSTID'] else 'disabled')
        from .diagnostics import placement_explanation, shared_checks
        summary["shared_checks"] = shared_checks(options,summary)
        explanation = placement_explanation(options,summary,reason) if not choice else None
        if explanation:
            summary['placement_code'], reason = explanation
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
        summary['attempt']=job.attempts
        from .identification_graph import persist
        summary['evidence_graph'] = persist(job,data,options,summary)
        summary['decision']=reason if not choice else 'Independent placement requirements met'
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
        queue.checkpoint(job,'audio_analyzed',70,result)
    local['identification_policy']=policy
    local['catalog_matches']=exact
    local['acoustid']=data.get('acoustid',{})
    local['filename']=data.get('filename',{})
    if choice:
        if context and choice.get('catalog_basis'):
            catalog_agreement.recheck(choice,asset,job.location_id,data,policy)
        if not choice.get('local_track_id'):
            release_id=choice['release_id']
            rejected_reason=None
            try:
                release=identity.release_detail(config,release_id)
                if release is None:
                    rejected_reason='Release not found'
                else:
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
                    if context and choice.get('manifest_key')!=identity.manifest_key(release):
                        raise ValueError('Release details changed during identification. Retry with the latest evidence.')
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
                options=[o for o in options if o.get('release_id')!=release_id]
                choice=None
                reason='Selected release is incomplete or has changed. Compare valid placements or identify manually.'
    if context and rejected_releases and not choice:
        identity.search_gap(context[1], 'rejected_release')
        context[1].pop('placement_code', None)
        context[1].pop('file_leaders', None)
        context[1].pop('check_album_tags', None)
        context[1].update(incomplete=True,decision=reason,focus=reason,route='')
        context[1]['diagnostics']=identification_stats.diagnose(data,options,reason,context[1])
        queue.checkpoint(job,'audio_analyzed',70,{**job.result,'analysis':data})
    local['rejected_releases']=rejected_releases
    if choice:
        # Provider lookup can outlive the original observation. An adoption
        # must still describe this exact permanent file at commit time.
        if job.kind=='adopt':
            source_for(job,config,require_digest=True)
        elif retention.digest(path)!=data['sha256']:
            raise ValueError('Source changed before registration')
        try:
            with transaction.atomic():
                row=queue.owned(job)
                if context and (choice.get('consensus_jobs') or choice.get('collision_peers')
                                or context[1].get('comparison_peer_jobs')):
                    # Reused comparisons depend on the exact observed input
                    # set, but those inputs are not additional witnesses.
                    fenced=dict(choice,collision_peers=sorted(set(choice.get('collision_peers') or [])
                        | set(context[1].get('comparison_peer_jobs') or [])))
                    album_consensus.fence(fenced,context[0],row.location_id)
                loc=Location.objects.select_for_update().get(pk=row.location_id)
                current=loc.generation==row.generation and loc.signature==row.signature and loc.present
                if row.kind=='adopt' and (not current or loc.asset_id!=asset.pk):
                    raise ValueError('Permanent file changed during identification. Reconcile before retrying.')
                identity.lock_key('native-catalog-identity')
                if context and choice.get('retained_anchors'):
                    fresh = album_consensus.retained_anchors(context[0],release,config,lock=True)
                    if any(fresh.get(k)!=v for k,v in choice['retained_anchors'].items()):
                        raise identity.SelectedPlacementError('Retained witness changed')
                if context:
                    from .configuration import effective
                    current_config = effective()
                    if identification_policy.snapshot(current_config)!=policy:
                        raise ValueError('Identification policy changed. Retry with current settings.')
                    if choice.get('catalog_basis') or choice.get('shared_resolution'):
                        catalog_agreement.recheck(choice,asset,job.location_id,data,policy)
                    elif choice.get('method')=='catalog_lookup':
                        _,fresh=catalog_search.find(data,policy,local_identity.matches(asset,data,job.location_id))
                        if not fresh or any(fresh.get(key) != choice.get(key) for key in (
                                'local_track_id', 'recording_uuid', 'edition_uuid', 'evidence_recording_id',
                                'catalog_tracks', 'catalog_releases', 'local_state', 'duration_delta_ms',
                                'version_conflict', 'text')):
                            raise identity.SelectedPlacementError('Catalog candidates changed')
                    elif choice.get('method') in ('exact_bytes','exact_pcm'):
                        current_exact=local_identity.choose(local_identity.matches(asset,data,job.location_id),data)
                        if not current_exact or current_exact['local_track_id']!=choice['local_track_id']:
                            raise ValueError('Exact placements changed. Retry identification.')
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
                    from .album_memberships import inputs_current as current_memberships
                    if (context[1].get('membership_changed') or not current_memberships(
                            current_config,context[1].get('membership_inputs') or {},lock=True)):
                        raise identity.SelectedPlacementError('Recording membership evidence changed')
                    comparison_certificates=choice.get('comparison_certificates') or {}
                    expected_manifests=(choice.get('country_peers') or
                        ({choice['release_id']:choice.get('manifest_key')} if choice.get('structured_version_exception') or choice.get('release_event_date') else {}))
                    if ({rid:cert.get('manifest') for rid,cert in comparison_certificates.items()}!=expected_manifests
                            or any(identity.providers.request_key(current_config,'release/'+rid,identity.RELEASE_PARAMS)[2]
                            != cert['cache_key'] for rid,cert in comparison_certificates.items())
                            or not current_certificates(comparison_certificates,lock=True)):
                        raise identity.SelectedPlacementError('Edition or version manifest changed')
                    if choice.get('shared_resolution'):
                        from .recording_competition import current_inputs
                        proof = context[1].get('acoustic_comparison') or {}
                        if proof.get('competition_version') and not current_inputs(current_config,proof,lock=True):
                            raise identity.SelectedPlacementError('Recording provider evidence changed')
                    from .identification_evidence import matches
                    if not matches(choice,data,context[1]):
                        raise identity.SelectedPlacementError('Bound identity evidence changed before registration')
                    if catalog_agreement.final_reason(choice,data,policy,context[1]):
                        if choice.get('shared_resolution'):
                            raise identity.SelectedPlacementError('Recording evidence changed before registration')
                        raise ValueError('Identity evidence changed before commit.')
                if choice.get('local_track_id'):
                    track=Track.objects.select_for_update(of=('self',)).select_related('edition__album_artist','recording__artist').get(pk=choice['local_track_id'])
                    if (local_identity.text_for(track)!=choice['text'] or
                            str(track.recording_id)!=choice.get('recording_uuid',str(track.recording_id))):
                        raise identity.SelectedPlacementError('Local placement changed')
                else:
                    track=identity.register(release,choice,automatic=context is not None,
                                            remixers=data['tags'].get('remixer'),source_tags=data['tags'])
                if current:
                    loc.track=track;loc.save(update_fields=['track','updated_at'])
                if not approved:
                    identification_stats.record(row,choice,track.pk)
                    if context and current:
                        album_consensus.remember(row,choice)
                elif decision.actor_id:
                    identification_stats.revision(row,track.pk)
                identity_progress.record(row,choice=choice,manual=bool(approved))
                Evidence.objects.create(job=row,kind='identity',payload={'selected':choice,'alternatives':options,'local':local})
                if row.kind=='adopt':
                    Review.objects.filter(job=row,state__in=['approved','retrying']).update(state='resolved')
                    Edition.objects.filter(pk=track.edition_id).update(publication_dirty=True)
                    row.step='adopted_identity';row.progress=100
                    row.result={**row.result,'asset_id':str(asset.pk),'track_id':str(track.pk)}
                    queue.finish_locked(row,'succeeded')
                    return
                queue.checkpoint(job,'retaining',85,{'analysis':data,'identification_policy':policy,'asset_id':str(asset.pk),'track_id':str(track.pk),'source':str(path)})
        except identity.SelectedPlacementError:
            reason='Catalog placement changed or has competing mappings. Compare the current evidence.'
            if choice.get('release_id'):
                identity.record_rejection(rejected_releases,choice['release_id'],'Selected placement changed or disappeared')
            elif approved:
                local['rejected_releases']=[{'reason':'Local placement changed'}]
            if context:
                identity.search_gap(context[1], 'registration_changed')
                context[1].update(incomplete=True,decision=reason,focus=reason,route='')
                context[1]['diagnostics']=identification_stats.diagnose(data,options,reason,context[1])
                queue.checkpoint(job,'audio_analyzed',70,{**job.result,'analysis':data})
            options=[o for o in options if o is not choice]
            choice=None
        else:
            return retain_track(job,config,asset,track,path)
    defer=bool(context and identification_wait.should_defer(job,config,context[1]) and not rejected_releases)
    if context and rejected_releases:
        summary['pass_reason']='incomplete'
    from .associations import annotate
    local['association_notice']=annotate(options,data,None if rejected_releases else config)
    if context and any(o.get('association') for o in options):
        summary['focus']='A saved rule suggests a placement. Compare its credit, disc and position before approval.'
        summary['diagnostics']=identification_stats.diagnose(data,options,reason,summary)
    if context:
        queue.checkpoint(job,'audio_analyzed',70,{**job.result,'analysis':data})
    if job.kind=='adopt':
        # Ambiguous candidates must also belong to the bytes still present.
        source_for(job,config,require_digest=True)
        Evidence.objects.create(job=job,kind='adoption_unresolved',payload={'options':options,'reason':reason,'local':local})
        review=save_candidates(job,options,'Existing permanent file: '+reason,local)
        return review_source(job,config,review,asset,path,defer=defer)
    review=save_candidates(job,options,reason,local)
    return review_source(job,config,review,asset,path,defer=defer)

@worker_runtime.decorate('Retain eligible audio')
def retain_track(job,config,asset,track,source):
    if not config['MEDIA_WRITE_ENABLED']:
        return finish(job,'blocked','retention_disabled')
    lossless_eligible=upgrades.eligible_lossless(asset)
    native_lossy=upgrades.lossy(asset)
    manual_playback=bool(job.result.get('manual_playback_only')) and Review.objects.filter(job=job,state='approved',reviewdecision__decision__action='playback_only').exists()
    decision=job.result.get('automatic_playback_only')
    playback_only=manual_playback
    if decision:
        # A resumed decision stays restricted to the same source and placement,
        # even if a later scan or a settings change would produce another result.
        if (job.kind!='raw' or decision.get('asset')!=str(asset.pk) or decision.get('track')!=str(track.pk)
                or not Review.objects.filter(pk=decision.get('review'),job=job,state='approved').exists()):
            raise ValueError('Recorded playback-only decision no longer matches this source and track')
        playback_only=True
    if not lossless_eligible and not native_lossy and not playback_only:
        from .diagnostics import observation
        reason = 'Quality uncertain or not eligible'
        facts = observation(job.result.get('analysis') or {}, reason, [])
        review,_=Review.objects.get_or_create(job=job,state='preparing',defaults={'reason':reason, **facts})
        rule=identification_policy.playback_rule(config,job.result.get('analysis'),asset) if job.kind=='raw' else None
        source=review_source(job,config,review,asset,source,automatic=rule)
        if source is None:
            return
        playback_only=True
    roles=['pre-share','jellyfin'] if lossless_eligible and not playback_only else ['jellyfin']
    try:
        relatives={role:retention.target(track,Path(job.location.relative_path).suffix,config,role) for role in roles}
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
    with retention.resource_lock('native-edition:'+str(track.edition_id)), retention.resource_lock('native-track:'+str(track.pk)):
        if FileOperation.objects.filter(details__track=str(track.pk),state__in=['pending','conflict']).exclude(job=job).exists():
            return finish(job,'blocked','pending_track_operation')
        from django.db.models import Q
        permanent=Location.objects.filter(track=track,present=True).filter(Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))
        if (native_lossy or playback_only) and permanent.filter(asset__quality__lossless__album_eligible=True).exists():
            return finish(job,'blocked','better_version_exists',{
                'retention_reasons':{'jellyfin':'An eligible lossless copy already exists for this placement.'},
                'quality_comparisons':{}})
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
                    or (lossless_eligible and not playback_only and not upgrades.eligible_lossless(output))):
                outcomes[role]='metadata_policy_blocked'
                return finish(job,'blocked','partial_retention' if retained else 'metadata_required',
                    {'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'quality_comparisons':comparisons,'cleanup_eligible':bool(retained)})
            if playback_only:
                existing=Location.objects.filter(track=track,role=role,root=str(retention.role_root(config,role)),present=True).select_related('asset')
                if any(not row.asset_id or not metadata.equivalent(row.asset,output,track.pk) for row in existing):
                    return finish(job,'blocked','existing_playback_version')
            loc,outcome=upgrades.retain_best(job,role_source,role,relatives[role],output,config,track,reasons,comparisons)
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
        folder_result={'status':'not installed','message':cover_status}
        if 'jellyfin' in roles and Location.objects.filter(pk__in=retained,role='jellyfin',managed=True).exists():
            folder_result=artwork.folder_outcome(track.edition,config,cover_candidates,cover_status)

        metadata.release_stage(job,config)
        with transaction.atomic():
            row=queue.owned(job)
            Review.objects.filter(job=row,state__in=['approved','retrying']).update(state='resolved')
            row.step='retained';row.progress=100
            row.result={**row.result,'retained':retained,'retention_outcomes':outcomes,'retention_reasons':reasons,'quality_comparisons':comparisons,'cleanup_eligible':bool(retained),
                        'artwork':folder_result}
            queue.finish_locked(row,'succeeded')
        # An independently prepared exact-PCM duplicate may have different
        # tag bytes. Keep its stage recoverable until success is durable.
        for role,outcome in outcomes.items():
            if outcome=='already_retained_exact_pcm':
                record=metadata.record_for(row,role)
                if record and record['role']==role:
                    metadata.release_record(row,config,record)

