from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.cache import never_cache
from . import provider_keys
from zoneinfo import ZoneInfo
from pathlib import Path
from django.contrib.auth.decorators import login_required
from . import acoustid
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.http import JsonResponse, HttpResponseForbidden, HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.urls import reverse
from .configuration import DEFAULTS, EDITABLE, PATH_SETTINGS, effective, source, validate
from .models import AudioAsset, Control, Event, Job, Location, Setting, Worker
from .queue import LEASE_SECONDS, current_jobs, explain_waits, show_activity
from .pagination import page as keyset_page
from . import live_status

def display_timezone(get_response):
    def middleware(request):
        try:
            if request.path!='/healthz/':
                import os
                saved=Setting.objects.filter(pk='TIMEZONE').values_list('value',flat=True).first()
                timezone.activate(ZoneInfo(validate('TIMEZONE',saved if saved is not None else os.environ.get('TIMEZONE',DEFAULTS['TIMEZONE']))))
                if request.method not in ('GET','HEAD','OPTIONS','TRACE'):
                    from .models import MaintenanceEvent
                    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
                        return HttpResponse('Database restore queued or running; changes are temporarily disabled',status=503)
            return get_response(request)
        finally:
            timezone.deactivate()
    return middleware

def health(request):
    from django.db import DatabaseError
    try:
        if not Control.objects.filter(pk=1).exists():return JsonResponse({'status':'starting'},status=503)
    except DatabaseError:return JsonResponse({'status':'database unavailable'},status=503)
    return JsonResponse({'status':'ready'})

# Five-second refreshes need display labels and queue gates, never full
# job evidence, observed tags or edition/artist provenance.
JOB_LABELS=('location__relative_path','edition__title','enrichment_artist__name','enrichment_track__title')


@login_required
def dashboard(request):
    control = Control.objects.get(pk=1)
    from datetime import timedelta
    workers = Worker.objects.filter(heartbeat__gte=timezone.now()-timedelta(seconds=LEASE_SECONDS)).exclude(state='offline').select_related(
        'job__location','job__edition','job__enrichment_artist','job__enrichment_track'
    ).only('name','heartbeat','state','job__state','job__step','job__progress','job__attempts',
           *('job__'+field for field in JOB_LABELS)).order_by('name')
    config=effective()
    show_activity(worker.job for worker in workers)
    active=control.paused and Job.objects.filter(state='running').exists()
    from .models import Statistics
    readings=Statistics.objects.in_bulk(['library'] if control.adoption_scanned else ['library','permanent_inventory'])
    snapshot=readings.get('library')
    from .models import MaintenanceEvent
    scan=MaintenanceEvent.objects.filter(kind='permanent_reconcile').order_by('-pk').first()
    context = {'control': control, 'workers': workers,
        'adoption_pending': control.adoption_scanned and not control.adoption_error and current_jobs().filter(kind='adopt',blocking_adoption=True,state__in=['queued','running','failed']).exists(),
        'section': 'dashboard','inventory':readings.get('permanent_inventory'),'online_scan':scan,'writes':config['MEDIA_WRITE_ENABLED'],'worker_target':config['NUMBER_OF_WORKERS'],'active_jobs':active,'automatic_publication':config['AUTOMATIC_ALBUM_COMPLETION'],'stats':snapshot.data if snapshot else {},'stats_time':snapshot.refreshed_at if snapshot else None}
    if live_status.requested(request):
        return live_status.response(request, [(name, f'native/live_dashboard_{name}.html', context, None)
            for name in ('processing','inventory','workers','overview')])
    return render(request, 'native/dashboard.html', context)

@login_required
def jobs(request):
    qs = Job.objects.select_related('location','edition','enrichment_artist','enrichment_track').only(
        'id','kind','state','step','progress','priority','created_at','finished_at','available_at',
        'attempts','blocking_adoption','error',*JOB_LABELS)
    state = request.GET.get('state','')
    if state:
        qs = qs.filter(state=state)
    kind=request.GET.get('kind','')
    if kind in ('raw','adopt','publish','metadata_update','enrich','enrich_artist'):
        qs=qs.filter(kind=kind)
    query=request.GET.get('q','').strip()
    if query:
        from django.db.models import Q
        import uuid
        predicate=Q(location__relative_path__icontains=query)|Q(edition__title__icontains=query)|Q(enrichment_artist__name__icontains=query)
        try:predicate|=Q(pk=uuid.UUID(query))
        except ValueError:pass
        qs=qs.filter(predicate)
    sort=request.GET.get('sort','finished')
    if sort not in ('finished','recent','priority'):sort='finished'
    order={'finished':('-finished_at','-created_at','pk'),'recent':('-created_at','pk'),'priority':('-priority','created_at','pk')}[sort]
    page=keyset_page(qs,request,order,nullable=('finished_at',))
    explain_waits(page)
    bulk=request.user.is_staff and request.GET.get('bulk')=='1'
    retryable=set(current_jobs().filter(pk__in=[j.pk for j in page],state__in=RETRY_STATES).values_list('pk',flat=True)) if bulk else set()
    from urllib.parse import urlencode
    filters={'q':query,'kind':kind,'state':state,'sort':sort}
    bulk_url='?'+urlencode({**filters,**({} if bulk else {'bulk':'1'})})
    context = {'page': page,'query':query,'sort':sort,
        'bulk':bulk,'bulk_url':bulk_url,'retryable':retryable,'retryable_count':len(retryable),
        'notice':'' if live_status.requested(request) else request.session.pop('queue_notice',''),
        'state': state,'kind':kind,'display_zone':timezone.get_current_timezone_name(), 'states': ['queued','running','review','blocked','succeeded','failed','superseded','cancelled'], 'section': 'queue'}
    if live_status.requested(request) and not bulk:
        fragments=[('job-'+str(job.pk),'native/live_job_row.html',{**context,'job':job},None) for job in page]
        if not fragments:fragments=[('empty',None,'<tr data-live-key="empty"><td colspan="7">No jobs</td></tr>',None)]
        fragments.append(('pager','native/pager.html',{**context,'filter_key':'state','filter_value':state},'<div data-live-key="pager">{}</div>'))
        return live_status.response(request,fragments)
    return render(request,'native/jobs.html',context)

@login_required
def job_detail(request, pk):
    job = get_object_or_404(Job.objects.select_related('location','edition','enrichment_artist','enrichment_track'), pk=pk)
    explain_waits([job])
    from .models import FileOperation,Attempt
    events=Event.objects.filter(job=job).order_by('-created_at','pk')
    intents=FileOperation.objects.filter(job=job,state__in=['pending','conflict']).order_by('created_at','pk')
    # Display a safe projection of original text/error evidence; do not
    # change the stored result or historical attempts.
    from . import output_metadata
    from .logfiles import diagnostic
    result=dict(job.result)
    if isinstance(result.get('analysis'),dict):
        analysis=dict(result['analysis'])
        raw=analysis.get('tags') or {}
        analysis['tags']={k:(v if output_metadata.safe_values(k,v) else ['Withheld'])
                          for k,v in raw.items() if k in ('title','artist','album') and isinstance(v,list)}
        for key in ('scanner_error','pcm_reason','fingerprint_error'):
            if analysis.get(key):analysis[key]=diagnostic(analysis[key])
        analysis['acoustic_summary']=acoustid.evidence(analysis.get('acoustid'))
        result['analysis']=analysis
    if result.get('metadata_error'):result['metadata_error']=diagnostic(result['metadata_error'])
    profile_errors=result.get('profile_errors',{})
    if not isinstance(profile_errors,dict):profile_errors={}
    checks=result.get('profile_checks') or {}
    profile_rows=[{'name':name,'check':checks.get(name),'outcome':outcome,'error':diagnostic(profile_errors.get(name))}
                  for name,outcome in (result.get('profiles') or {}).items()]
    job.result=result
    job.error=diagnostic(job.error)
    event_page=keyset_page(events,request,('-created_at','pk'))
    attempt_page=keyset_page(Attempt.objects.filter(job=job),request,('-number','pk'),param='attempt_cursor')
    for event in event_page:event.message=diagnostic(event.message)
    for attempt in attempt_page:attempt.error=diagnostic(attempt.error)
    return render(request,'native/job.html',{'job':job,'profile_rows':profile_rows,'page':event_page,'intents':keyset_page(intents,request,('created_at','pk'),param='intent_cursor'),'attempts':attempt_page,'section':'queue'})

@login_required
def catalog(request):
    from django.db.models import Exists,OuterRef
    config=effective()
    from django.db.models import Q
    durable=Location.objects.filter(asset_id=OuterRef('asset_id'),track_id=OuterRef('track_id'),present=True).filter(Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))
    from .models import MetadataCopy
    normalized=MetadataCopy.objects.filter(source_id=OuterRef('asset_id'),track_id=OuterRef('track_id')).filter(Exists(Location.objects.filter(asset_id=OuterRef('output_id'),track_id=OuterRef('track_id'),present=True).filter(Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))))
    qs = Location.objects.filter(asset__isnull=False).select_related('asset','track__edition','track__recording').annotate(has_permanent=Exists(durable),has_normalized=Exists(normalized)).order_by('role','pk')
    track=request.GET.get('track','')
    if track:
        import uuid
        try:qs=qs.filter(track_id=uuid.UUID(track))
        except ValueError:return HttpResponse('Invalid track identifier',status=400)
    role = request.GET.get('role','')
    if role:
        qs = qs.filter(role=role)
    from django.db.models import Q
    query=request.GET.get('q','').strip()
    present=request.GET.get('present','')
    if query:
        qs=qs.filter(Q(relative_path__icontains=query)|Q(track__title__icontains=query)|Q(track__edition__title__icontains=query)|Q(track__edition__album_artist_credit__icontains=query))
    if present in ('yes','no'):
        qs=qs.filter(present=present=='yes')
    return render(request,'native/catalog.html',{'page':keyset_page(qs,request,('role','pk')),'role':role,'query':query,'present':present,'track_filter':track,'section':'catalog','writes':config['MEDIA_WRITE_ENABLED']})

@login_required
def about(request):
    # Version describes the installed source, not database schema or image tag.
    try:
        version = (Path(__file__).resolve().parents[2] / 'VERSION').read_text(encoding='ascii').strip()
    except (OSError, UnicodeError):
        version = ''
    return render(request, 'native/about.html', {'section': 'about', 'product_version': version})


@login_required
@never_cache
@sensitive_post_parameters('credential', 'user_key')
def settings_page(request):
    from . import metadata_policy
    error = ''
    if request.method == 'POST':
        if not request.user.is_staff:
            return HttpResponseForbidden()
        name = request.POST.get('name')
        if name == 'provider_credential':
            provider = request.POST.get('provider')
            if provider not in provider_keys.LABELS:
                return HttpResponseForbidden()
            action = request.POST.get('action')
            try:
                provider_keys.update(provider, action, request.POST.get('credential', ''), request.POST.get('user_key', ''))
                message = 'Authorization confirmed. Credential saved.' if action == 'save' else 'Saved credential cleared.'
                ok = True
            except ValidationError as exc:
                message = exc.messages[0] + ' No changes saved.'
                ok = False
            request.session['credential_notice'] = {'provider': provider, 'ok': ok, 'message': message}
            return redirect(reverse('settings') + '#credential-' + provider)
        elif name == 'METADATA_OUTPUT_POLICY':
            output = request.POST.get('output')
            if output not in metadata_policy.OUTPUTS:
                return HttpResponseForbidden()
            try:
                with transaction.atomic():
                    from .models import MaintenanceEvent
                    Control.objects.select_for_update().get(pk=1)
                    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
                        raise ValidationError('Restore is queued or running')
                    key = metadata_policy.SETTING_PREFIX + output
                    if request.POST.get('action') == 'clear':
                        Setting.objects.filter(pk=key).delete()
                    else:
                        value = metadata_policy.parse_form(request.POST)
                        Setting.objects.update_or_create(pk=key, defaults={'value':value})
                    Event.objects.create(kind='metadata_policy',message='Desired metadata policy saved; no files queued',
                        data={'output':output,'actor':request.user.pk})
                return redirect(reverse('settings')+'#policy-'+output)
            except (ValidationError, ValueError, TypeError) as exc:
                error = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        elif name not in EDITABLE:
            return HttpResponseForbidden()
        else:
            # Existing settings validation and path-change transaction follow.
            try:
                with transaction.atomic():
                    from .models import MaintenanceEvent, FileOperation, Review
                    control=Control.objects.select_for_update().get(pk=1)
                    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
                        raise ValidationError('Restore is queued or running')
                    if name in PATH_SETTINGS:
                        if not control.paused or Job.objects.filter(state='running').exists():
                            raise ValidationError('Pause and drain processing before changing a path')
                        if MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(kind='permanent_reconcile').exists() or FileOperation.objects.filter(state__in=['pending','conflict']).exists():
                            raise ValidationError('Finish pending maintenance and file operations before changing a path')
                        from .metadata_requests import active
                        if active().exists():raise ValidationError('Finish or stop active metadata requests before changing paths')
                        if name=='PRE_SHARE_DIRECTORY_PATH' and Review.objects.filter(state__in=['pending','preparing','approved','retrying'],held_location__isnull=False).exists():
                            raise ValidationError('Resolve active review holds before changing the pre-share root')
                        import hashlib
                        lock=int.from_bytes(hashlib.sha256(b'native-discovery-settings').digest()[:8],'big',signed=True)
                        with connection.cursor() as cursor:
                            cursor.execute('SELECT pg_try_advisory_xact_lock(%s)',[lock])
                            if not cursor.fetchone()[0]:
                                raise ValidationError('A discovery scan is active; retry after the scan finishes')
                    if request.POST.get('action') == 'clear':
                        Setting.objects.filter(pk=name).delete()
                    else:
                        Setting.objects.update_or_create(pk=name, defaults={'value':validate(name,request.POST.get('value',''))})
                    values=effective()
                    if name in PATH_SETTINGS:
                        from pathlib import Path
                        path=Path(values[name])
                        if not path.is_dir() or path.resolve(strict=True)!=path:
                            raise ValidationError('Choose an existing canonical directory')
                        if name!='BACKUP_DIRECTORY_PATH':
                            control.adoption_scanned=False;control.adoption_error=''
                            control.save(update_fields=['adoption_scanned','adoption_error','updated_at'])
                        Event.objects.create(kind='path_setting',message='Path changed without moving files',data={'setting':name,'actor':request.user.pk})
                return redirect(reverse('settings')+'#setting-'+name)
            except ValidationError as exc:
                error = '; '.join(exc.messages)
    values = effective()
    from .configuration import HELP, settings_groups
    from .naming import KEYS as NAMING_KEYS
    import os
    saved=set(Setting.objects.values_list('name',flat=True))
    rows=[{'name':k,'value':str(value).lower() if isinstance(value,bool) else value,'source':'Saved override' if k in saved else 'Environment' if k in os.environ else 'Default','editable':k in EDITABLE,'help':HELP.get(k,''),'boolean':isinstance(value,bool)} for k,value in values.items() if k not in NAMING_KEYS.values()]
    for row in rows:
        if row['name']=='LOCAL_AUDIO_ANALYSIS':
            row['choices']=[{'key':k,'label':label,'selected':k==row['value']} for k,label in metadata_policy.ANALYSIS_MODES.items()]
    return render(request,'native/settings.html',{'groups':list(settings_groups(rows)),'error':error,'section':'settings',
        'notice':request.session.pop('credential_notice', None) if request.user.is_staff else None,
        'credentials':list(provider_keys.rows()) if request.user.is_staff else [],
        'metadata_policies':metadata_policy.settings_rows()})

@login_required
@require_POST
def pause(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    with transaction.atomic():
        row = Control.objects.select_for_update().get(pk=1)
        from .models import MaintenanceEvent
        if MaintenanceEvent.objects.filter(kind__in=['restore','source_check','hold_cleanup','recovery_cleanup','catalog_merge','operation_recovery'],state__in=['queued','running']).exists():
            return HttpResponseForbidden('Maintenance is queued or in progress')
        if request.POST.get('action')=='resume':
            from . import backups
            if backups.reconciliation_pending(backups.latest_restore()):
                return HttpResponse('Wait for the restored permanent inventory to finish. Check Database for progress.',status=409)
        row.paused = request.POST.get('action') != 'resume'
        row.save(update_fields=['paused','updated_at'])
        Event.objects.create(kind='control',message='Paused' if row.paused else 'Resumed',data={'actor':request.user.pk})
    return redirect('dashboard')

RETRY_STATES=('failed','blocked','cancelled')
BULK_RETRY_SALT='native.queue.bulk-retry'


def retry_locked(job,actor,batch=None):
    """Caller holds Control and the current Job row in a transaction."""
    from .models import FileOperation,MaintenanceEvent
    if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
        raise ValueError('Restore queued or running')
    if job.kind=='publish' and Job.objects.filter(kind='publish',edition=job.edition,state__in=['queued','running']).exclude(pk=job.pk).exists():
        raise ValueError('Another publication is already queued or running')
    if job.kind=='enrich_artist' and Job.objects.filter(kind='enrich_artist',enrichment_artist_id=job.enrichment_artist_id,state__in=['queued','running']).exclude(pk=job.pk).exists():
        raise ValueError('Another enrichment job for this artist is active')
    if job.kind=='enrich' and Job.objects.filter(kind='enrich',enrichment_track_id=job.enrichment_track_id,state__in=['queued','running']).exclude(pk=job.pk).exists():
        raise ValueError('Another enrichment job for this track is active')
    if job.kind=='metadata_update' and Job.objects.filter(kind='metadata_update',state__in=['queued','running'],result__track_id=job.result.get('track_id'),result__asset_id=job.result.get('asset_id')).exclude(pk=job.pk).exists():
        raise ValueError('Another metadata update for this group is active')
    conflicts=list(FileOperation.objects.select_for_update().filter(job=job,state='conflict').order_by('pk'))
    for op in conflicts:
        if FileOperation.objects.filter(resource_key=op.resource_key,state__in=['pending','conflict']).exclude(pk=op.pk).exists():
            raise ValueError('Another intent owns this destination; resolve in System first')
    # Explicit retry only: rearm recorded conflict intents, never regenerate
    # their destination/expected hashes. Worker revalidates actual bytes.
    FileOperation.objects.filter(pk__in=[op.pk for op in conflicts]).update(state='pending',updated_at=timezone.now())
    if job.step=='review_dismissed':
        from .models import Review
        Review.objects.filter(job=job,state='dismissed').update(state='retrying')
    from .queue import record_request_outcome
    record_request_outcome(job,job.state,job.finished_at)
    job.state='queued'
    job.finished_at=None
    job.retry_baseline=job.attempts
    job.error=''
    job.available_at=timezone.now()
    job.save(update_fields=['state','finished_at','retry_baseline','error','available_at','updated_at'])
    data={'actor':actor,'rearmed_conflicts':len(conflicts)}
    if batch:data['batch']=batch
    Event.objects.create(job=job,kind='retry',message='Manual retry',data=data)


@login_required
@require_POST
def retry(request, pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    from django.db import IntegrityError
    try:
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            job=get_object_or_404(current_jobs().select_for_update(of=('self',)),pk=pk,state__in=RETRY_STATES)
            retry_locked(job,request.user.pk)
    except ValueError as exc:
        return HttpResponse(str(exc),status=409)
    except IntegrityError:
        return HttpResponse('A concurrent or competing job prevents retry. Resolve the conflict and refresh the queue.',status=409)
    return redirect('job',pk=pk)


def retry_version(job):
    return [str(job.pk),job.state,job.updated_at.isoformat()]


def bulk_return(request):
    from urllib.parse import urlencode
    params={k:request.POST.get(k,'') for k in ('q','kind','state','sort')}
    return reverse('queue')+'?'+urlencode({**params,'bulk':'1'})


@login_required
@require_POST
def bulk_retry(request):
    """Confirm a bounded page selection, then queue all or none."""
    if not request.user.is_staff:return HttpResponseForbidden()
    import uuid
    from django.core import signing
    from django.db import IntegrityError
    salt=BULK_RETRY_SALT+'-'+str(request.user.pk)
    token=request.POST.get('selection','')
    back=bulk_return(request)
    try:
        if token:
            selection=signing.loads(token,salt=salt,max_age=900)
            expected=selection['versions']
            ids=[uuid.UUID(v[0]) for v in expected]
            back=selection['back']
        else:
            ids=[uuid.UUID(v) for v in request.POST.getlist('job')]
        if not 1<=len(ids)<=50 or len(set(ids))!=len(ids):
            raise ValueError('Select distinct retryable jobs on one page.')
    except (ValueError,TypeError,KeyError,IndexError,signing.BadSignature):
        return render(request,'native/queue_retry.html',{'error':'Selection expired or invalid. Return to the queue and select jobs again.','back':back,'section':'queue'},status=409)
    rows=current_jobs().filter(pk__in=ids,state__in=RETRY_STATES).order_by('pk')
    error=''
    try:
        if not token:
            selected=list(rows.select_related('location','edition','enrichment_track','enrichment_artist'))
            if len(selected)!=len(ids):
                raise ValueError('A selected job is no longer current or retryable.')
            token=signing.dumps({'versions':[retry_version(j) for j in selected],'back':back},salt=salt,compress=True)
            return render(request,'native/queue_retry.html',{'rows':selected,'selection':token,'back':back,'section':'queue'})
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            locked=list(rows.select_for_update(of=('self',)))
            if [retry_version(j) for j in locked]!=expected:
                raise ValueError('A selected job changed. Select the jobs again.')
            batch=uuid.uuid4().hex
            for job in locked:
                try:retry_locked(job,request.user.pk,batch)
                except ValueError as exc:
                    raise ValueError(f'Job {job.pk}: {exc}') from None
    except ValueError as exc:error=str(exc)
    except IntegrityError:error='A concurrent or competing job prevents retry. Refresh the queue and resolve the conflict.'
    if error:
        return render(request,'native/queue_retry.html',{'error':error,'back':back,'section':'queue'},status=409)
    request.session['queue_notice']=f'Queued {len(ids)} jobs for retry. Existing checkpoints and attempt history were kept.'
    return redirect(back)


@login_required
@require_POST
def defer_adoption(request,pk):
    """Explicitly release failed adoption gate without claiming the path identified."""
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='DEFER':
        return HttpResponseForbidden('Confirm the action to confirm unresolved adoption')
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        job=get_object_or_404(Job.objects.select_for_update(of=('self',)),pk=pk,kind='adopt',state='failed')
        job.state='blocked';job.step='adoption_deferred'
        job.save(update_fields=['state','step','updated_at'])
        Event.objects.create(job=job,kind='adoption_deferred',message='Administrator deferred unresolved permanent audio; file unchanged',data={'actor':request.user.pk})
    return redirect('job',pk=pk)

@login_required
@require_POST
def update_metadata(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='UPDATE':
        return HttpResponse('Confirm the action to confirm metadata-only replacement of managed files',status=400)
    from . import metadata_update
    try:
        job=metadata_update.enqueue(pk,effective(),request.user.pk,restart=request.POST.get('restart')=='1')
    except (ValueError,Location.DoesNotExist) as exc:
        return HttpResponse(str(exc) or 'Location is not eligible for managed metadata updates',status=409)
    return redirect('job',pk=job.pk)

@login_required
@require_POST
def cancel_job(request,pk):
    """Cancel only non-running work with no unfinished filesystem intent."""
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='CANCEL JOB':return HttpResponse('Confirm the action to confirm',status=400)
    from .models import FileOperation,Review,MaintenanceEvent
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
            return HttpResponse('Restore queued or running',status=409)
        job=get_object_or_404(Job.objects.select_for_update(),pk=pk,state__in=['queued','failed','blocked'])
        if FileOperation.objects.filter(job=job,state__in=['pending','conflict']).exists():
            return HttpResponse('Resolve pending/conflicting file intents in System before cancelling',status=409)
        if Review.objects.filter(job=job,state__in=['pending','preparing','approved','retrying']).exists():
            return HttpResponse('Resolve the active review before cancelling this job',status=409)
        job.state='cancelled';job.finished_at=timezone.now();job.error='Cancelled by administrator; all media and history preserved'
        job.save(update_fields=['state','finished_at','error','updated_at'])
        from .queue import record_request_outcome
        record_request_outcome(job,'cancelled',job.finished_at)
        Event.objects.create(job=job,kind='job_cancelled',message=job.error,data={'actor':request.user.pk})
    return redirect('job',pk=pk)

@login_required
@require_POST
def set_priority(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    try:
        priority=int(request.POST.get('priority',''))
        if priority not in (-10,0,5,10):raise ValueError()
    except ValueError:return HttpResponse('Choose a supported queue priority',status=400)
    from .models import MaintenanceEvent
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return HttpResponse('Restore queued or running',status=409)
        job=get_object_or_404(Job.objects.select_for_update(),pk=pk,state='queued')
        before=job.priority
        job.priority=priority;job.save(update_fields=['priority','updated_at'])
        Event.objects.create(job=job,kind='priority_changed',message='Queue priority changed',data={'actor':request.user.pk,'previous':before,'priority':priority})
    return redirect('job',pk=pk)
