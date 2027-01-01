"""Authenticated operational management; database archives are staff-only."""
import json
import hashlib
from django.core import signing
from django.db import connection
import os
from django.utils.dateparse import parse_datetime
from io import BytesIO
import shutil
from datetime import timedelta
from pathlib import Path
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse,FileResponse,HttpResponse,HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.db.models import Count,Q
from .configuration import effective
from .models import AudioAsset, Control, Edition, Job, Location, MaintenanceEvent, ProviderCache, ProviderLimit, Review, FileOperation, Worker
from . import archive_index, backups, database_page, database_storage, space, storage_budget
from .logfiles import diagnostic, preview
from .pagination import page as keyset_page
from .models import Statistics
from .confirmations import problem as confirmation_problem
from .queue import LEASE_SECONDS

def maintenance_error(exc):
    return HttpResponse(diagnostic(exc),status=409,content_type='text/plain; charset=utf-8')


def staff(request):
    return request.user.is_staff


def recovery_admitted(request,config=None):
    """Recheck after waiting for discovery and Control. Release before media I/O."""
    from .reviews import staff_current
    if not staff_current(request.user,config):
        return HttpResponseForbidden('Administrator access, settings or restore status changed.')
    try:
        signing.loads(request.POST.get('_approval',''),salt='native.action.approval',max_age=900)
    except signing.BadSignature:
        return confirmation_problem(request,'The confirmation expired. Review the current item again.')
    return None

@login_required
@never_cache
def database(request):
    if not staff(request):
        return HttpResponseForbidden()
    tab = request.GET.get('tab', 'archives')
    if tab not in database_page.TABS:
        tab = 'archives'
    history = MaintenanceEvent.objects.filter(kind__in=backups.OPERATIONS)
    latest = backups.latest_restore()
    control = Control.objects.get(pk=1)
    active = history.filter(state__in=('queued', 'running')).order_by('-pk').first()
    if active:
        active.label = database_page.OPERATIONS[active.kind]
    # Changes of operation or state trigger a fresh snapshot. Byte updates
    # only refresh the live region, never the filesystem or sampled counts.
    last = history.order_by('-pk').only('id', 'state').first()
    revision = f'{last.pk}-{last.state}' if last else 'empty'
    if active:
        revision += f'-{active.pk}-{active.state}'
    status = dict(tab=tab, tabs=database_page.TABS, section='database',
                  last_restore=latest, control=control, active=active, revision=revision,
                  restore_blocker=backups.restore_blocker(control))
    if latest:
        status['open_intents'] = FileOperation.objects.filter(state__in=['pending','conflict']).exists()
    if request.headers.get('X-Database-Poll') == '1':
        return render(request, 'native/database_live.html', {**status, 'poll': True})

    config = effective()
    status.update(database_page.export_summary(history))
    attempt = status['latest_attempt']
    interval = config['BACKUP_INTERVAL_HOURS']
    status['schedule_warning'] = config.get('invalid_backup_interval', False)
    try:
        due = attempt.created_at + timedelta(hours=interval) if interval and attempt else None
    except (OverflowError, ValueError, TypeError):
        due = None
        status['schedule_warning'] = True
    status.update(interval=interval, next_due=due if due and due > timezone.now() else None,
                  current_schema=backups.SCHEMA, reserve=config['MIN_FREE_SPACE_MIB'] * 1024 * 1024,
                  database_bytes=database_storage.live_bytes(), upload_budget=storage_budget.read().get('upload'))
    try:
        status['free'] = shutil.disk_usage(backups.root(config)).free
    except (OSError, ValueError) as exc:
        status.update(free=None, error=diagnostic(exc))

    last_request = history.filter(kind='restore').order_by('-pk').first()
    status['safety_copies'] = []
    seen = set()
    for event in (last_request, latest):
        if event and event.pk not in seen:
            seen.add(event.pk)
            safety = backups.safety_status(config, event)
            if safety:
                status['safety_copies'].append({**safety, 'state': event.state,
                    'timestamp': database_page.archive_time(safety.get('created'))})
    marker = archive_index.current(config)
    rows = database_page.indexed(marker)
    status.update(marker=marker, has_issues=rows.filter(available=False).exists())
    if tab == 'archives':
        status.update(database_page.archive_list(request, rows))
        status['issues'] = keyset_page(rows.filter(available=False), request,
                                      ('-created', 'name'), size=25, param='issue_cursor')
    elif tab == 'storage':
        status['scratch'] = database_storage.temporary_databases(request.GET.get('scratch_after', ''))
    elif tab == 'history':
        status.update(database_page.operation_list(request, history))
    return render(request, 'native/database.html', status)


@login_required
@require_POST
def rescan_backups(request):
    if not staff(request):return HttpResponseForbidden()
    if not archive_index.request(request.user.pk):
        return HttpResponse('Access changed or another database operation is active. Reload Database.',status=409)
    return redirect('database')

@login_required
@require_POST
def backup(request):
    if not staff(request):return HttpResponseForbidden()
    if backups.request_backup(effective(),actor=request.user.pk) is None:
        return HttpResponse('Access, settings or database activity changed. Reload Database.',status=409)
    return redirect('database')

@login_required
def download(request,identifier,kind):
    if not staff(request):return HttpResponseForbidden()
    config=effective()
    storage_budget.release_connection()
    try:
        if kind not in ('dump','manifest'):raise ValueError('Invalid download')
        stream,raw,data=backups.checked_archive(config,identifier)
        expected=request.GET.get('safety')
        if expected is not None and hashlib.sha256(backups.canonical(data)).hexdigest()!=expected:
            stream.close()
            raise ValueError('Safety backup changed. Reload Database before downloading.')
        if kind=='manifest':
            stream.close()
            stream=BytesIO(raw)
        filename=identifier+('.dump' if kind=='dump' else '.json')
        response=FileResponse(stream,as_attachment=True,filename=filename)
        response['Cache-Control']='no-store'
        return response
    except (OSError,ValueError,KeyError) as exc:
        return maintenance_error(exc)

@login_required
@require_POST
def restore(request,identifier):
    if not staff(request):return HttpResponseForbidden()
    config=effective()
    try:
        _,data=backups.verify(config,identifier,full=False)
        schema=backups.require_supported(data)
        backups.installed_history(schema)
        upgrade=schema!=backups.SCHEMA
        issue=backups.restore_blocker(Control.objects.get(pk=1))
        if upgrade:
            with connection.cursor() as cursor:
                cursor.execute('SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname=current_user')
                if not cursor.fetchone()[0]:
                    issue='Older archives require PostgreSQL CREATEDB permission for isolated migration.'
        folder=backups.root(config)
        free=shutil.disk_usage(folder).free
        reserve=config['MIN_FREE_SPACE_MIB']*1024*1024
        minimum=reserve+8*1024*1024+(data['size'] if upgrade else 0)
        if free<minimum:issue='Backup storage is below the minimum starting space. Free space before restoring.'
        identity=backups.restore_identity(config,data)
        previous=backups.last_request_id()
        salt=f'native.restore.{request.user.pk}.{request.session.session_key}.{previous}'
        if request.POST.get('action')=='review':
            response=render(request,'native/restore_review.html',{
                'section':'database','archive':data,'upgrade':upgrade,'target':backups.SCHEMA,
                'archive_time':database_page.archive_time(data.get('created_at')),
                'storage':database_storage.restore_plan(data,upgrade,free,reserve,minimum),
                'free':free,'reserve':reserve,'issue':issue,'ticket':signing.dumps(identity,salt=salt)})
            response['Cache-Control']='no-store'
            return response
        if getattr(request, 'confirmed_action', None)!='RESTORE':
            return HttpResponse('Confirm the action to confirm replacement of the current database',status=400)
        try:
            reviewed=signing.loads(request.POST.get('ticket',''),salt=salt,max_age=900)
        except signing.BadSignature:
            raise ValueError('Restore review missing or expired. Review the archive again.') from None
        if reviewed!=identity:raise ValueError('The selected backup or storage location changed. Review again.')
        if issue:raise ValueError(issue)
        import secrets,hashlib
        from django.conf import settings
        token=secrets.token_urlsafe(32)
        backups.request_restore(identifier,identity,hashlib.sha256(token.encode()).hexdigest(),previous,request.user.pk)
    except (OSError,ValueError,KeyError) as exc:
        return confirmation_problem(request, diagnostic(exc), uncertain=True)
    response=redirect('restore-progress')
    response.set_cookie('mm_restore',token,httponly=True,secure=settings.SESSION_COOKIE_SECURE,samesite='Strict',max_age=86400)
    return response

@login_required
@never_cache
def system(request):
    if not staff(request):return HttpResponseForbidden()
    from .system_page import capacity, overview
    config=effective()
    storage_budget.release_connection()
    reserve=config['MIN_FREE_SPACE_MIB']*1024*1024
    disks=capacity(config,reserve)
    cutoff=timezone.now()-timedelta(seconds=LEASE_SECONDS)
    workers=Worker.objects.exclude(state='offline').aggregate(
        working=Count('pk',filter=Q(heartbeat__gte=cutoff,state='working')),
        idle=Count('pk',filter=Q(heartbeat__gte=cutoff,state='idle')),
        stale=Count('pk',filter=Q(heartbeat__lt=cutoff)))
    readings=Statistics.objects.in_bulk(['library','library_health','library_last_error','worker_storage'])
    storage=readings.get('worker_storage')
    stale=not storage or storage.refreshed_at<timezone.now()-timedelta(seconds=45)
    snapshot=readings.get('library')
    scan=MaintenanceEvent.objects.filter(kind='permanent_reconcile').order_by('-pk').first() if request.GET.get('tab') == 'library' else None
    stats=snapshot.data if snapshot else {}
    states=stats.get('jobs',[])
    counts=stats.get('locations',[])
    limits=ProviderLimit.objects.in_bulk()
    providers=[]
    now=timezone.now()
    from .providers import NAMES
    for key,name in NAMES.items():
        row=limits.get(key)
        info=row.health if row else {}
        status=info.get('status','No live response recorded')
        credential = ''
        if key in ('acoustid', 'discogs'):
            from . import provider_keys
            ready, state = provider_keys.status(key)
            credential = 'Configured' if ready else state
        endpoints=[]
        if key=='musicbrainz':
            primary=config['MUSICBRAINZ_SERVER_URL'].rstrip('/')
            backup=config['MUSICBRAINZ_SERVER_BACKUP_URL'].rstrip('/')
            for role in ('primary','backup'):
                detail=info.get('endpoints',{}).get(role,{})
                label=detail.get('status','No live response recorded')
                configured = 'Configured'
                if role=='backup' and (not backup or backup==primary):
                    configured='Same as primary' if backup else 'Not configured'
                if config.get('invalid_' + role + '_url'):
                    configured='Invalid · correct in Settings'
                endpoints.append({'role':role,'configured':configured,'status':label,'code':detail.get('http_status'),
                    'checked':parse_datetime(detail.get('checked_at') or ''),
                    'success':parse_datetime(detail.get('last_success') or ''),
                    'error':parse_datetime(detail.get('last_error_at') or ''),
                    'issue':detail.get('last_error'),'issue_code':detail.get('last_error_code')})
        providers.append({'name':name,'credential':credential,'checked':parse_datetime(info.get('checked_at') or ''),'requests':info.get('requests',0),'status':status,'endpoint':info.get('endpoint'),'code':info.get('http_status'),
            'success':parse_datetime(info.get('last_success') or ''),'error':parse_datetime(info.get('last_error_at') or ''),
            'endpoints':endpoints,'failover':parse_datetime(info.get('last_failover') or ''),
            'cooldown':bool(info.get('cooldown_until') or info.get('retry_after_seconds')),
            'wait_until':row.next_request if row and row.next_request>now else None})
    cache=[{**item,'next_expiry':parse_datetime(item.get('next_expiry') or '')} for item in stats.get('cache',[])]
    from . import recovery
    summary = overview(request, config, workers, stale, disks, providers, storage)
    tab = summary['tab']
    if tab == 'cleanup':
        batches = MaintenanceEvent.objects.filter(kind='recovery_cleanup', details__batch=True)
        summary['cleanup_batches'] = keyset_page(batches, request, ('-pk',), size=5, param='cleanup_cursor')
    return render(request,'native/system.html',{**summary,'recurring':recovery.recurring(stats),'sample_time':now,'disks':disks,'reserve':reserve,'workers':workers,
        'estimates':storage,'estimates_stale':stale,'combined':config['COMBINE_STORAGE_ESTIMATES'],
        'upload_budget':storage_budget.read().get('upload') if tab == 'storage' else None,
        'web_pool':space.pool_status() if tab == 'capacity' else None,'build_limit':config['MAX_CONCURRENT_CONVERSIONS'],
        'scratch_limit':config['MAX_SCRATCH_MIB']*space.MIB,
        'health':readings.get('library_health'),'collection_error':readings.get('library_last_error'),
        'scan':scan,'snapshot_due':snapshot and (timezone.now()-snapshot.refreshed_at).total_seconds()>=config['STATISTICS_REFRESH_SECONDS'],
        'target':config['NUMBER_OF_WORKERS'],'busy_delay':config['STATISTICS_BUSY_DELAY_SECONDS'],
        'refresh_interval':config['STATISTICS_REFRESH_SECONDS'],'states':states,'counts':counts,'providers':providers,
        'cache':cache,'cache_time':parse_datetime(stats.get('cache_counted_at') or ''),'section':'system',
        'log_lines':recent_logs() if tab == 'logs' else '', 'stats':stats,
        'stats_time':snapshot.refreshed_at if snapshot else None,
        'private_workspace':str(Path(config['PRE_SHARE_DIRECTORY_PATH'])/'.mm-work')})

@login_required
@require_POST
def import_backup(request):
    if not staff(request):return HttpResponseForbidden()
    try:
        handler=getattr(request,'backup_upload',None)
        if handler is None:
            raise ValueError('Browser upload was not admitted')
        handler.import_files(request.FILES)
    except (OSError,ValueError,KeyError,TypeError,space.InsufficientSpace) as exc:
        if handler is not None:handler.error=str(exc)[:1000]
        if request.headers.get('X-Database-Upload') == 'progress':
            return JsonResponse({'error': diagnostic(exc)}, status=409)
        return maintenance_error(exc)
    if request.headers.get('X-Database-Upload') == 'progress':
        return JsonResponse({'stored': True})
    return redirect('database')

@login_required
@require_POST
def clean_hold(request,pk):
    if not staff(request):return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='REMOVE':
        return HttpResponse('Confirm the action to confirm cleanup of the resolved hold',status=400)
    config=effective()
    loc=get_object_or_404(Location.objects.select_related('asset'),pk=pk,role='hold',present=True)
    from . import cleanup,retention
    from django.db import transaction
    # Prevent concurrent processing while the permanent copy is checked.
    try:
        with retention.resource_lock('native-discovery-settings'):
            with transaction.atomic():
                control=Control.objects.select_for_update().get(pk=1)
                if not control.paused or Job.objects.filter(state='running').exists() or MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(kind='permanent_reconcile').exists():
                    return confirmation_problem(request, 'Pause and drain processing before hold cleanup')
                refused=recovery_admitted(request,config)
                if refused is not None:return refused
                event=MaintenanceEvent.objects.create(kind='hold_cleanup',state='running',details={'location':str(loc.pk),'actor':request.user.pk})
            try:
                cleanup.remove_hold(loc,config,request.user.pk)
                event.state='succeeded'
            except Exception:
                event.state='failed'
                raise
            finally:
                event.save(update_fields=['state','updated_at'])
    except (OSError,ValueError) as exc:
        return confirmation_problem(request, diagnostic(exc), uncertain=True)
    return redirect('system')

def recent_logs():
    from .logfiles import private_log_reader
    storage_budget.release_connection()
    try:
        with private_log_reader() as stream:
            start=max(0,os.fstat(stream.fileno()).st_size-65536)
            stream.seek(start)
            data=stream.read(65536)
            if start:data=data.partition(b'\n')[2]
            return preview(data.decode('utf-8',errors='replace'))
    except OSError:
        return ''

@login_required
@require_POST
def clean_recovery(request,kind,identifier):
    if not staff(request):return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='REMOVE':
        return HttpResponse('Confirm the action to confirm managed recovery cleanup',status=400)
    from . import cleanup,retention
    from django.db import transaction
    try:
        with retention.resource_lock('native-discovery-settings'):
            with transaction.atomic():
                control=Control.objects.select_for_update().get(pk=1)
                if not control.paused or Job.objects.filter(state='running').exists() or FileOperation.objects.filter(state__in=['pending','conflict']).exists() or MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(kind='permanent_reconcile').exists():
                    return confirmation_problem(request, 'Pause/drain processing and finish pending operations before cleanup')
                refused=recovery_admitted(request)
                if refused is not None:return refused
                event=MaintenanceEvent.objects.create(kind='recovery_cleanup',state='running',details={'kind':kind,'identifier':identifier,'actor':request.user.pk})
            try:
                if kind=='archive':
                    op=get_object_or_404(FileOperation,pk=identifier,state='done')
                    cleanup.remove_archive(op,effective(),request.user.pk)
                elif kind=='metadata':
                    row=get_object_or_404(MaintenanceEvent,pk=identifier,kind='metadata_stage')
                    cleanup.remove_metadata_stage(row,effective(),request.user.pk)
                elif kind=='stage':
                    row=get_object_or_404(MaintenanceEvent,pk=identifier,kind='publication_stage')
                    cleanup.remove_stage(row,effective(),request.user.pk)
                else:
                    raise ValueError('Unknown cleanup type')
                event.state='succeeded'
            except Exception:
                event.state='failed'
                raise
            finally:
                event.save(update_fields=['state','updated_at'])
    except (OSError,ValueError,KeyError) as exc:
        return confirmation_problem(request, diagnostic(exc), uncertain=True)
    return redirect('system')

@login_required
@require_POST
def import_local(request):
    if not staff(request):return HttpResponseForbidden()
    try:
        backups.request_local_import(request.POST.get('identifier','').strip(),effective(),request.user.pk)
    except (OSError,ValueError,KeyError,TypeError) as exc:
        return maintenance_error(exc)
    return redirect('database')

@login_required
@require_POST
def cancel_operation(request,pk):
    if not staff(request):return HttpResponseForbidden()
    action=request.POST.get('action')
    code={'withdraw':'WITHDRAW','cancel':'CANCEL','adopt':'ADOPT'}.get(action)
    if not code or request.POST.getlist('action')!=[action] or getattr(request, 'confirmed_action', None)!=code:
        return HttpResponse('Review and confirm one file recovery action.',status=400)
    withdraw=action=='withdraw'
    from . import retention,operation_recovery
    from django.db import transaction
    try:
        with retention.resource_lock('native-discovery-settings'):
            with transaction.atomic():
                control=Control.objects.select_for_update().get(pk=1)
                if not control.paused or Job.objects.filter(state='running').exists() or MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(kind='permanent_reconcile').exists():
                    return confirmation_problem(request, 'Pause and drain processing and finish active maintenance first')
                try:
                    op=operation_recovery.reviewed_operation(request,pk,lock=True)
                except ValueError as exc:
                    return confirmation_problem(request,str(exc))
                refused=recovery_admitted(request)
                if refused is not None:return refused
                event=MaintenanceEvent.objects.create(kind='operation_recovery',state='running',
                    details={'operation':str(pk),'job':str(op.job_id),'actor':request.user.pk,
                             'revision':op.updated_at.isoformat(),'state':op.state,'withdraw':withdraw,'action':action})
            try:
                op=operation_recovery.reviewed_operation(request,pk)
                if action=='adopt':
                    from . import album_adoption
                    album_adoption.apply(op,effective(),request.user.pk,request.POST['adoption'])
                else:
                    operation_recovery.abandon(op,effective(),request.user.pk,withdraw=withdraw)
                event.state='succeeded'
            except Exception:
                event.state='failed'
                raise
            finally:
                event.save(update_fields=['state','updated_at'])
    except signing.BadSignature:
        return confirmation_problem(request,'The adoption review is invalid or expired. Inspect the album again.')
    except (TypeError,AttributeError,IndexError):
        if action!='adopt':
            raise
        return confirmation_problem(request,'Incomplete publication evidence. Inspect the operation again.',uncertain=True)
    except (ValueError,OSError,KeyError) as exc:
        return confirmation_problem(request, diagnostic(exc), uncertain=True)
    if action=='adopt':
        return redirect('job',pk=op.job_id)
    return redirect('system')

@login_required
def restore_progress(request):
    if not staff(request):return HttpResponseForbidden()
    active=MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).order_by('-pk').first()
    if not active:return redirect('database')
    return render(request,'native/restore_progress.html',{'phase':active.details.get('phase','Waiting for restore'),'section':'database'})
