"""Single app supervisor with independent web, discovery and adjustable worker threads."""
from contextlib import ExitStack
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import django
import psycopg

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'music_manager.settings')
django.setup()
from django.db import close_old_connections, connections, transaction
from django.utils import timezone
from .configuration import effective
from . import worker_scaling
from .providers import ProviderWait
from .models import Statistics, Control, Job, Profile, ProviderCache, Worker, MaintenanceEvent
from . import space, discovery, processing, queue, reviews, publication, backups, retention, logfiles, statistics, incremental, operations, worker_runtime

log = logging.getLogger(__name__)
console=logging.StreamHandler()
console.setFormatter(logfiles.EventFormatter())
logging.basicConfig(level=logging.INFO,handlers=[console])

def wait_for_first_start(stop):
    # Separate from ordinary Pause, which continues inventory and discovery.
    while not stop.is_set():
        try:
            if Control.objects.filter(pk=1, setup_phase='ready').exists():
                return True
        finally:
            connections.close_all()
        stop.wait(2)
    return False


def discovery_loop(stop):
    if not wait_for_first_start(stop):
        return
    last_permanent_scan=time.monotonic()
    online=None;online_event=None;online_key=None
    last_raw_scan=0
    try:
        while not stop.is_set():
            close_old_connections()
            try:
                with retention.resource_lock('native-discovery-settings'):
                    config = effective()
                    state = Control.objects.get(pk=1)
                    if state.review_sweeping:
                        reviews.sweep(config)
                    # Close claim admission, drain active jobs, then scan read-only.
                    # Do not change the user's saved pause preference.
                    interval=config['PERMANENT_RESCAN_INTERVAL_SECONDS']
                    due=interval and time.monotonic()-last_permanent_scan>=interval
                    scan_needed=False
                    with transaction.atomic():
                        current=Control.objects.select_for_update().get(pk=1)
                        if not current.adoption_scanned or current.adoption_error:
                            current.adoption_scanned=False
                            current.save(update_fields=['adoption_scanned','updated_at'])
                            scan_needed=True
                    if scan_needed:
                        print('Discovery: Starting read-only permanent library inventory.', flush=True)
                        if online_event:
                            MaintenanceEvent.objects.filter(pk=online_event.pk).update(state='interrupted',details=online_event.details,updated_at=timezone.now())
                            online=None;online_event=None
                        connections.close_all()
                        Statistics.objects.update_or_create(pk='permanent_inventory',defaults={
                            'data':{'phase':'Waiting for workers to drain','examined':0}})
                        connections.close_all()
                        while Job.objects.filter(state='running').exists():
                            connections.close_all()
                            if stop.wait(2):
                                return
                        restored=backups.latest_restore()
                        pending=backups.reconciliation_pending(restored)
                        completed=[]
                        for role in ('pre-share', 'share', 'jellyfin'):
                            if pending:
                                restored.details={**restored.details,'phase':'Checking '+role,'inventory_roles':completed}
                                restored.save(update_fields=['details','updated_at'])
                            if not discovery.scan(role, config, stop):
                                return
                            completed.append(role)
                        with transaction.atomic():
                            Control.objects.filter(pk=1).update(adoption_scanned=True,adoption_error='')
                            if pending:
                                restored.details={**restored.details,'inventory_required':False,
                                    'inventory_roles':completed,'phase':'Permanent inventory complete'}
                                restored.save(update_fields=['details','updated_at'])
                        last_permanent_scan=time.monotonic()
                    if scan_needed or time.monotonic()-last_raw_scan>=config['DISCOVERY_INTERVAL_SECONDS']:
                        discovery.scan('raw', config, stop)
                        last_raw_scan=time.monotonic()
                        publication.schedule(config)
                    if online and (incremental.config_key(config)!=online_key or not interval):
                        MaintenanceEvent.objects.filter(pk=online_event.pk).update(state='interrupted',details=online_event.details,updated_at=timezone.now())
                        online=None;online_event=None
                    if not scan_needed and due and online is None:
                        online_event=MaintenanceEvent.objects.create(kind='permanent_reconcile',state='running',details={'phase':'inventory','examined':0,'changed':0})
                        online_key=incremental.config_key(config)
                        online=incremental.run(config,stop,online_event)
                        saved_phase=None
                        next_report=0
                # Inventory slices run between raw scans; settings/recovery lock
                # is released between batches. Revalidate current settings.
                if online:
                    deadline=time.monotonic()+min(5,max(1,config['DISCOVERY_INTERVAL_SECONDS']/2))
                    while not stop.is_set() and time.monotonic()<deadline:
                        with retention.resource_lock('native-discovery-settings'):
                            fresh=effective()
                            if incremental.config_key(fresh)!=online_key or not Control.objects.get(pk=1).adoption_scanned:
                                MaintenanceEvent.objects.filter(pk=online_event.pk).update(state='interrupted',details=online_event.details,updated_at=timezone.now())
                                online=None;online_event=None;break
                            try:progress=next(online)
                            except StopIteration:
                                completed=online_event.details.get('phase')=='complete'
                                MaintenanceEvent.objects.filter(pk=online_event.pk).update(
                                    state='succeeded' if completed else 'interrupted',
                                    details=online_event.details,updated_at=timezone.now())
                                online=None;online_event=None;last_permanent_scan=time.monotonic();break
                            online_event.details=progress
                            phase=(progress['role'],progress['phase'])
                            if phase!=saved_phase or time.monotonic()>=next_report:
                                online_event.save(update_fields=['details','updated_at'])
                                saved_phase=phase
                                next_report=time.monotonic()+3
                        connections.close_all()
                # Expire cache only, in bounded transactions; never prune history.
                cutoff=timezone.now()
                expired=list(ProviderCache.objects.filter(expires_at__lte=cutoff).order_by('expires_at','pk').values_list('pk',flat=True)[:1000])
                if expired:ProviderCache.objects.filter(pk__in=expired,expires_at__lte=cutoff).delete()
            except Exception as exc:
                log.exception('Discovery scan interrupted')
                if online_event:
                    MaintenanceEvent.objects.filter(pk=online_event.pk).update(state='failed',updated_at=timezone.now(),details={**online_event.details,'error':str(exc)[:2000]})
                    online=None;online_event=None;last_permanent_scan=time.monotonic()
                if not Control.objects.get(pk=1).adoption_scanned:
                    Control.objects.filter(pk=1).update(adoption_error=str(exc)[:4000])
                stop.wait(10)
                continue
            stop.wait(1 if online else config['DISCOVERY_INTERVAL_SECONDS'])
    finally:
        if online_event:MaintenanceEvent.objects.filter(pk=online_event.pk).update(state='interrupted',details=online_event.details,updated_at=timezone.now())
        connections.close_all()

def reporting_loop(stop):
    """Keep long database exports and statistics out of metadata dispatch."""
    from . import archive_index, bulk_cleanup
    indexed = None
    collector = statistics.Collector()
    operational = operations.Collector()
    while not stop.is_set():
        try:
            config = effective()
            folder = config['BACKUP_DIRECTORY_PATH']
            if indexed != folder and archive_index.request():
                indexed = folder
            backups.recover_browser_import()
            if Control.objects.filter(pk=1, setup_phase='ready').exists():
                bulk_cleanup.tick(stop)
            else:
                # Explicit backup/import actions remain available before first start.
                config = {**config, 'BACKUP_INTERVAL_HOURS': 0}
            if not stop.is_set():backups.tick(config, stop)
            if not stop.is_set() and collector.due(config) and not backups.busy():
                collector.tick(config)
            if not stop.is_set() and not backups.busy():
                operational.tick(config)
        except Exception:
            log.exception('Backup or statistics iteration failed')
        finally:
            connections.close_all()
        stop.wait(5)


def maintenance_loop(stop):
    if not wait_for_first_start(stop):
        return
    try:
        while not stop.is_set():
            try:
                from . import metadata_requests, bulk_retry
                pending = set(MaintenanceEvent.objects.filter(
                    kind__in=['restore','source_check','album_metadata_request','album_enrichment_request'],
                    state__in=['queued','running']).values_list('kind',flat=True))
                if 'source_check' in pending and 'restore' not in pending:
                    from .permanent import run_check
                    run_check(stop)
                if 'restore' not in pending:
                    bulk_retry.tick(stop)
                    from . import reconsider, identity_progress
                    try:
                        identity_progress.tick(stop)
                    except Exception:
                        log.exception('Identity evidence notification interrupted')
                    try:
                        reconsider.tick(stop)
                    except Exception:
                        log.exception('Reconsideration interrupted. The last committed cursor is preserved.')
                dispatch = 'restore' not in pending and metadata_requests.active().exists()
                if 'restore' not in pending and (pending or dispatch):
                    config = effective()
                    from .metadata_update import schedule_album_requests
                    try:
                        if 'album_metadata_request' in pending:schedule_album_requests(config)
                    except Exception as exc:
                        log.exception('Album metadata queue expansion failed')
                        row=MaintenanceEvent.objects.filter(kind='album_metadata_request',state__in=['queued','running']).order_by('pk').first()
                        if row:MaintenanceEvent.objects.filter(pk=row.pk).update(state='failed',details={**row.details,'error':str(exc)[:1000]})
                    from .enrichment import expand_requests
                    try:
                        if 'album_enrichment_request' in pending:expand_requests(config)
                    except Exception:
                        log.exception('Metadata enrichment queue expansion failed')
                        row=MaintenanceEvent.objects.filter(kind='album_enrichment_request',state__in=['queued','running']).order_by('pk').first()
                        if row:MaintenanceEvent.objects.filter(pk=row.pk).update(state='failed',details={**row.details,'error':'Queue expansion failed; see application log'})
                    try:
                        if dispatch:metadata_requests.tick(config)
                    except Exception:
                        # Atomic cursor/item steps remain resumable. Do not
                        # discard a request or mark work successful on error.
                        log.exception('Metadata request dispatch interrupted')
                        from .models import MetadataRequest
                        with transaction.atomic():
                            row=MetadataRequest.objects.select_for_update().filter(state='running').first()
                            if row:
                                row.details={**row.details,'dispatch_warning':'Dispatch interrupted; retrying on the next maintenance pass. See application logs if this persists.'}
                                row.save(update_fields=['details','updated_at'])
            except Exception:
                log.exception('Maintenance iteration failed')
            finally:
                connections.close_all()
            stop.wait(5)
    finally:
        connections.close_all()

class ClaimGate:
    """Share empty-queue backoff across workers before opening a barrier session."""
    def __init__(self):
        self.condition = threading.Condition()
        self.ready = 0
        self.delay = 0
        self.claims = 0

    def wake(self):
        # Do not hold up heartbeat publication behind an in-progress claim.
        if self.condition.acquire(blocking=False):
            try:
                self.ready = self.delay = 0
                self.condition.notify_all()
            finally:
                self.condition.release()

    def claim(self, name, stop, retire, stack):
        # Only serialize admission. The caller holds the shared reconciliation
        # barrier through processing, with no gate lock held while doing work.
        with self.condition:
            while not stop.is_set() and not retire.is_set():
                remaining = self.ready - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(timeout=min(remaining, 1))
            if stop.is_set() or retire.is_set():
                return None
            stack.enter_context(retention.reconciliation_barrier(shared=True))
            if stop.is_set() or retire.is_set():
                return None
            job = queue.claim(name, prefer_waiting=self.claims==queue.FAIR_INTERVAL-1)
            if job:
                self.claims=(self.claims+1)%queue.FAIR_INTERVAL
            self.delay = 0 if job else min(5, max(1, self.delay * 2))
            self.ready = time.monotonic() + self.delay
            if job:
                self.condition.notify()
            return job


def worker_loop(name, stop, retire, active, mutex, fatal, gate):
    try:
        while not stop.is_set() and not retire.is_set():
            close_old_connections()
            try:
                with ExitStack() as stack:
                    job = gate.claim(name, stop, retire, stack)
                    if job:
                        config = effective()
                        with mutex:
                            active[name] = (job.pk, job.token)
                        try:
                            connections.close_all()
                            with worker_runtime.attempt(name, job):
                                try:
                                    with space.worker(job):
                                        processing.process(job, config)
                                except ProviderWait as exc:
                                    queue.fail(job,exc,config['PROCESSING_MAX_RETRIES'])
                                except Exception as exc:
                                    log.exception('Job %s failed', job.pk)
                                    queue.fail(job, exc, config['PROCESSING_MAX_RETRIES'])
                        finally:
                            connections.close_all()
                            with mutex:
                                active.pop(name, None)
                    else:
                        connections.close_all()
            except Exception:
                # A claim whose final state could not be written is recovered after restart,
                # rather than risking concurrent execution.
                log.exception('Worker could not continue safely')
                fatal.set();stop.set()
    finally:
        connections.close_all()

def main():
    stop = threading.Event()
    fatal=threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    os.umask(int(os.environ.get('UMASK', '002'), 8))
    # Dedicated connection, never pooled: protects the lifetime of this app process.
    print('Startup: connecting to PostgreSQL and acquiring the supervisor lock.', flush=True)
    with psycopg.connect(os.environ['DATABASE_URL'], autocommit=True, connect_timeout=10) as lock:
        if not lock.execute('SELECT pg_try_advisory_lock(714203501)').fetchone()[0]:
            raise RuntimeError('Another Music Manager supervisor is running.')
        print('Startup: Applying database migrations. Large indexes can take time.', flush=True)
        subprocess.run([sys.executable, 'manage.py', 'migrate', '--noinput'], check=True)
        print('Startup: Preparing static assets.', flush=True)
        subprocess.run([sys.executable, 'manage.py', 'collectstatic', '--noinput'], check=True)
        config = effective()
        logfiles.configure(config)
        from .setup_access import initialize, renew
        phase = initialize()
        if phase != 'ready':
            print('Startup: discovery and workers await initial setup and first start.', flush=True)
        space.configure(config)
        Control.objects.filter(pk=1).update(adoption_scanned=False, adoption_error='')
        Statistics.objects.update_or_create(pk='permanent_inventory',defaults={
            'data':{'phase':'Starting permanent inventory' if phase == 'ready' else 'Waiting for first start','examined':0}})
        for profile in ('aiff-24bit','aiff-16bit','flac-24bit','flac-16bit','mp3-320kbps','mp3-128kbps'):
            Profile.objects.get_or_create(name=profile)
        print('Startup: Recovering interrupted jobs.', flush=True)
        queue.recover()
        # Disposable telemetry must not survive a restart or restored database.
        Statistics.objects.filter(pk__in=['operations','worker_storage','live_counts']).delete()
        # Restore confirmations and individual observation checks do not carry across restarts.
        MaintenanceEvent.objects.filter(kind__in=['restore','source_check'],state__in=['queued','running']).update(
            state='interrupted',updated_at=timezone.now())
        MaintenanceEvent.objects.filter(state='running',kind__in=['archive_scan','backup','backup_import','backup_import_local','hold_cleanup','recovery_cleanup','catalog_merge','operation_recovery','permanent_reconcile']).update(state='interrupted',updated_at=timezone.now())
        space.activate_shared()
        # Resume earlier analysis-only work; permanent observations need the new identity stage.
        Job.objects.filter(state='blocked',step='identity_pending').update(state='queued',finished_at=None,available_at=timezone.now())
        if config['MEDIA_WRITE_ENABLED']:
            Job.objects.filter(state='blocked',step__in=['retention_disabled','review_hold_disabled','publication_writes_disabled','metadata_writes_disabled']).update(state='queued',finished_at=None,available_at=timezone.now())
        Job.objects.filter(kind='adopt',state='succeeded',step='adopted_observation').update(state='queued',finished_at=None,available_at=timezone.now())
        print('Startup: Starting the web interface.', flush=True)
        web = subprocess.Popen(['gunicorn', 'music_manager.native.asgi:application', '--bind',
            '0.0.0.0:' + os.environ.get('HTTP_PORT', '8095'), '--workers', '1',
            '--worker-class', 'asgi', '--asgi-lifespan', 'on', '--websocket-max-message-size', '1024',
            '--error-logfile', '-'])
        scanner = threading.Thread(target=discovery_loop, args=(stop,), name='discovery')
        scanner.start()
        maintenance=threading.Thread(target=maintenance_loop,args=(stop,),name='maintenance')
        maintenance.start()
        reporting = threading.Thread(target=reporting_loop, args=(stop,), name='database-maintenance')
        reporting.start()
        from . import live_counts
        counters = threading.Thread(target=live_counts.run, args=(stop,), name='display-counts')
        counters.start()
        gate = ClaimGate()
        tuner = worker_runtime.Adaptive()
        resources = worker_scaling.Resources()
        last_estimates = None
        next_sample = 0
        workers = {}
        active = {}
        mutex = threading.Lock()
        restore_event=None
        try:
            while not stop.is_set():
                if web.poll() is not None or not scanner.is_alive() or not maintenance.is_alive() or not reporting.is_alive():
                    raise RuntimeError('Web, discovery or maintenance stopped unexpectedly')
                lock.execute('SELECT 1')
                restore_event=MaintenanceEvent.objects.filter(kind='restore',state='queued').order_by('pk').first()
                if restore_event:
                    # The request is admitted only paused/drained. Stop all other DB writers.
                    break
                if phase != 'ready':
                    phase = renew()
                    if phase != 'ready':
                        connections.close_all()
                        stop.wait(2)
                        continue
                config=effective()
                logfiles.configure(config)
                space.configure(config)
                before = worker_runtime.snapshot()
                pressure_signal = worker_runtime.pressure()
                pool = space.pool_status()
                pressure_signal.update(resources.sample())
                pressure_signal.update(worker_scaling.workload(space.snapshot()))
                # Same admission as claim(), without locks, writes or whole-queue counts.
                kinds = []
                ready = None
                adaptive = config['ADAPTIVE_WORKERS'] and config['NUMBER_OF_WORKERS'] > 0
                if adaptive:
                    control = Control.objects.get(pk=1)
                    demand = queue.ready_jobs(control, timezone.now(), config['PAUSED_JOB_TYPES'])
                    kinds = list(demand.order_by('-priority','created_at','pk')
                                 .values_list('kind',flat=True)[:worker_scaling.DEMAND_SAMPLE])
                    ready = len(kinds)
                    if ready:
                        gate.wake()
                with mutex:
                    busy = len(active)
                    sole_job = next(iter(active.values()))[0] if busy == 1 else None
                relief = (config['ADAPTIVE_WORKERS'] and config['NUMBER_OF_WORKERS'] >= 2
                          and tuner.target == 1 and len(workers) == 1 and sole_job is not None
                          and worker_runtime.long_attempt(sole_job))
                wanted = tuner.choose(config, busy, ready, pressure_signal,
                    sum(v['completed']-v['failed'] for v in before['slots'].values()),
                    pool.get('waiting',0), relief=relief, workload_kinds=kinds,
                    draining=any(retire.is_set() for _, retire in workers.values()))
                for slot, (thread, retire) in list(workers.items()):
                    if not thread.is_alive():
                        workers.pop(slot)
                        worker_runtime.slot_stopped(f'worker-{slot}')
                        Worker.objects.filter(pk=f'worker-{slot}').update(state='offline', job=None)
                    elif slot >= wanted:
                        retire.set()
                for slot in range(wanted):
                    if slot not in workers:
                        retire = threading.Event()
                        thread = threading.Thread(target=worker_loop, args=(f'worker-{slot}',stop,retire,active,mutex,fatal,gate))
                        workers[slot] = (thread, retire)
                        worker_runtime.slot_started(f'worker-{slot}')
                        thread.start()
                with mutex:
                    snapshot = dict(active)
                queue.heartbeat_batch([f'worker-{slot}' for slot in workers], snapshot)
                estimates = space.snapshot()
                runtime = {**worker_runtime.snapshot(),'target':wanted,'maximum':config['NUMBER_OF_WORKERS'],
                    'adaptive':config['ADAPTIVE_WORKERS'],'pressure':pressure_signal,'reason':tuner.reason,
                    **tuner.telemetry(), 'profile':config['ADAPTIVE_WORKER_PROFILE'],
                    'ready':ready, 'sample_limit':worker_scaling.DEMAND_SAMPLE,
                    'busy':len(snapshot),'pool_wait':pool.get('waiting',0)}
                # Publish changes to work and contention promptly. Do not rewrite
                # an idle snapshot for every small cumulative counter change.
                sample_key = (estimates, pool.get('waiting'), pool.get('errors'), pool.get('connect_errors'), runtime['tasks'], wanted, tuner.reason,
                              runtime['profile'], runtime['maximum'], runtime['adaptive'], ready, runtime['recommended'])
                if sample_key != last_estimates or time.monotonic() >= next_sample:
                    Statistics.objects.update_or_create(pk='worker_storage',
                        defaults={'data': {**estimates, 'pool': pool, 'runtime': runtime}})
                    last_estimates = sample_key
                    next_sample = time.monotonic() + (worker_scaling.INTERVAL if adaptive and (busy or ready) else 30)
                connections.close_all()
                stop.wait(worker_scaling.INTERVAL)
        finally:
            stop.set()
            # Do not abandon active audio analysis on a normal stop.
            web.terminate()
            scanner.join()
            maintenance.join()
            reporting.join()
            counters.join()
            for thread, retire in workers.values():
                retire.set()
                thread.join()
            try:
                web.wait(timeout=30)
            except subprocess.TimeoutExpired:
                web.kill()
                web.wait()
            connections.close_all()
        if restore_event and not fatal.is_set():
            try:
                restore_event.state='running';restore_event.details={**restore_event.details,'phase':'Checking restore prerequisites'};restore_event.save()
                from .restore_status import serve
                with serve(restore_event.details.get('progress_token_hash','')) as progress:
                    backups.restore(restore_event,effective(),progress)
            except Exception as exc:
                log.exception('Database restore failed')
                # A lost connection at COMMIT can be ambiguous. Check the
                # committed restore marker before recording a failed request.
                completed=MaintenanceEvent.objects.filter(kind='restore',state='succeeded',details__restore_request=restore_event.pk,details__id=restore_event.details['id'],details__pre_restore_backup=restore_event.details.get('pre_restore_backup')).exists()
                if not completed:
                    MaintenanceEvent.objects.filter(pk=restore_event.pk,kind='restore',state='running').update(state='failed',updated_at=timezone.now(),details={**restore_event.details,'error':str(exc)[:1000]})
            finally:
                connections.close_all()
            # Docker restarts the supervisor; restored processing remains paused.
    return 1 if fatal.is_set() else 0

if __name__ == '__main__':
    raise SystemExit(main())



