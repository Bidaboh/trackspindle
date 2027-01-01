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
from . import erase_service, worker_scaling, supervisor_db, startup_jobs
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
        except Exception as exc:
            if not supervisor_db.is_pool_timeout(exc):
                raise
            # Contention proves nothing about admission. Stay behind the
            # setup gate until a fresh read explicitly permits first start.
            log.warning('Database pool busy. Retrying the first-start check.')
        finally:
            connections.close_all()
        stop.wait(2)
    return False


def full_inventory(config,stop):
    print('Discovery: Starting read-only permanent library inventory.', flush=True)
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
    return True


def expire_provider_cache():
    cutoff=timezone.now()
    expired=list(ProviderCache.objects.filter(expires_at__lte=cutoff).order_by(
        'expires_at','pk').values_list('pk',flat=True)[:1000])
    if expired:
        ProviderCache.objects.filter(pk__in=expired,expires_at__lte=cutoff).delete()


class RestorePending(Exception):
    pass


class OnlineInventory:
    """Own only the online scan's event. Other tasks cannot fail this event."""
    def __init__(self):
        self.finished=time.monotonic()
        self.event=None
        self.iterator=None

    def close(self, state='interrupted', error=''):
        if self.event:
            if error:
                self.event.details={**self.event.details, 'error':error}
            MaintenanceEvent.objects.filter(pk=self.event.pk).update(
                state=state, details=self.event.details, updated_at=timezone.now())
            self.event=None
            if self.iterator:
                self.iterator.close()
            self.iterator=None
            self.finished=time.monotonic()

    def step(self,config,stop):
        interval=config['PERMANENT_RESCAN_INTERVAL_SECONDS']
        key=incremental.config_key(config)
        if self.event and (not interval or key!=self.key):
            self.close()
        if not self.event:
            if not interval or time.monotonic()-self.finished < interval:
                return
            self.key=key
            self.event=MaintenanceEvent.objects.create(kind='permanent_reconcile',state='running',
                details={'phase':'inventory','examined':0,'changed':0})
            self.iterator=incremental.run(config,stop,self.event)
            self.saved_phase=None
            self.next_report=0
        # Yield the settings lock and check persisted requests between slices.
        deadline=time.monotonic()+1
        while not stop.is_set() and time.monotonic()<deadline:
            try:
                progress=next(self.iterator)
            except StopIteration:
                self.close('succeeded' if self.event.details.get('phase')=='complete' else 'interrupted')
                return
            self.event.details=progress
            phase=(progress['role'],progress['phase'])
            if phase!=self.saved_phase or time.monotonic()>=self.next_report:
                self.event.save(update_fields=['details','updated_at'])
                self.saved_phase=phase
                self.next_report=time.monotonic()+3


def scan_problem(exc, fallback):
    if isinstance(exc, discovery.UnrepresentablePath):
        return str(exc)
    if isinstance(exc, (OSError, ValueError)):
        detail=logfiles.diagnostic(exc).encode('utf-8','backslashreplace').decode('utf-8')
        return fallback+'\n'+detail
    return fallback


@supervisor_db.isolated
def discovery_loop(stop):
    if not wait_for_first_start(stop):
        return
    online=OnlineInventory()
    last_raw=last_publication=last_cache=float('-inf')
    full_retry=sweep_retry=0
    raw_key=None
    warnings={}
    published=None
    try:
        while not stop.is_set():
            delay=2
            try:
                with retention.resource_lock('native-discovery-settings'):
                    config=effective()
                    state=Control.objects.get(pk=1)
                    if MaintenanceEvent.objects.filter(kind__in=['restore','erase'],state__in=['queued','running']).exists():
                        raise RestorePending()
                    if config.get('invalid_discovery_interval'):
                        warnings['interval']='Invalid raw discovery interval. Using the default until Settings is corrected.'
                    else:
                        warnings.pop('interval',None)
                    if state.review_sweeping and time.monotonic()>=sweep_retry:
                        try:
                            issue=reviews.sweep(config)
                        except Exception:
                            log.exception('Review source sweep interrupted')
                            issue='Review sources could not be verified. Decisions remain paused until a successful retry.'
                        if issue:
                            warnings['reviews']=issue
                            sweep_retry=time.monotonic()+15
                        else:
                            warnings.pop('reviews',None)
                            sweep_retry=0
                    elif not state.review_sweeping:
                        warnings.pop('reviews',None)
                    ready=state.adoption_scanned and not state.adoption_error
                    if not ready and time.monotonic()>=full_retry:
                        online.close()
                        Control.objects.filter(pk=1).update(adoption_scanned=False)
                        try:
                            if not full_inventory(config,stop):
                                return
                            online.finished=time.monotonic()
                            last_raw=last_publication=float('-inf')
                            full_retry=0
                            ready=True
                        except Exception as exc:
                            log.exception('Full permanent inventory interrupted')
                            problem=scan_problem(exc,'Permanent inventory failed. Check configured roots, permissions and application logs. Retrying.')
                            Control.objects.filter(pk=1).update(adoption_scanned=False,adoption_error=problem)
                            full_retry=time.monotonic()+10
                    interval=config['DISCOVERY_INTERVAL_SECONDS']
                    delay=min(delay,interval)
                    if ready and not stop.is_set():
                        try:
                            online.step(config,stop)
                        except Exception as exc:
                            log.exception('Online permanent inventory interrupted')
                            online.close('failed',scan_problem(exc,'Online scan interrupted. Check library access and logs.'))
                        if online.event:
                            delay=1
                        if not stop.is_set():
                            try:
                                if not state.paused and publication.reconcile_batch():
                                    delay=1
                                warnings.pop('publication_history',None)
                            except Exception:
                                log.exception('Publication history reconciliation interrupted')
                                warnings['publication_history']='Publication history reconciliation will resume automatically.'
                            try:
                                publication.mark_profile_editions()
                                if publication.mark_visible_editions():
                                    delay=1
                                warnings.pop('profile_catchup',None)
                            except Exception:
                                log.exception('Profile re-evaluation marking interrupted')
                                warnings['profile_catchup']='Profile re-evaluation will resume at the last saved edition.'
                        # Evaluate already retained material even if raw is offline.
                        if not stop.is_set() and time.monotonic()-last_publication>=min(30,interval):
                            try:
                                publication.schedule(config)
                                warnings.pop('publication',None)
                            except Exception:
                                log.exception('Publication scheduling interrupted')
                                warnings['publication']='Automatic publication scheduling failed. It will retry independently.'
                            last_publication=time.monotonic()
                        key=(config['RAW_FILES_DIRECTORY_PATH'],config['DISCOVERY_EXCLUDE_GLOBS'],
                             config['DISCOVERY_STABLE_SECONDS'])
                        if not stop.is_set() and (raw_key!=key or time.monotonic()-last_raw>=interval):
                            try:
                                if not discovery.scan('raw',config,stop):
                                    return
                                warnings.pop('raw',None)
                            except Exception as exc:
                                log.exception('Raw discovery interrupted')
                                warnings['raw']=scan_problem(exc,'Raw discovery failed. Check the raw directory, mount and permissions. Permanent work can continue.')
                            raw_key=key
                            last_raw=time.monotonic()
                if not stop.is_set() and time.monotonic()-last_cache>=min(30,interval):
                    try:
                        expire_provider_cache()
                        warnings.pop('cache',None)
                    except Exception:
                        log.exception('Provider cache expiry interrupted')
                        warnings['cache']='Expired provider cache entries could not be removed. Retrying.'
                    last_cache=time.monotonic()
                if warnings!=published:
                    with transaction.atomic():
                        Statistics.objects.update_or_create(pk='discovery_health',defaults={'data':warnings})
                        # Reuse the existing inventory notification, only when
                        # the health messages change. Never emit path details.
                        from django.db import connection
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT pg_notify('trackspindle_live','permanent_inventory')")
                    published=warnings.copy()
            except RestorePending:
                delay=1
            except Exception:
                log.exception('Discovery control iteration interrupted')
            finally:
                connections.close_all()
            stop.wait(delay)
    finally:
        try:
            online.close()
        finally:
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
            if MaintenanceEvent.objects.filter(kind='erase',state__in=['queued','running','held']).exists():
                stop.wait(2)
                continue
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
                    try:
                        bulk_retry.tick(stop)
                    except Exception:
                        log.exception('Bulk retry maintenance interrupted')
                        connections.close_all()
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
    def __init__(self, owner):
        self.owner = owner
        self.paused_until = 0
        self.condition = threading.Condition()
        self.ready = 0
        self.delay = 0
        self.claims = 0
        self.after_exclusion = False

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
                remaining = max(self.ready, self.paused_until) - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(timeout=min(remaining, 1))
            if stop.is_set() or retire.is_set():
                return None
            stack.enter_context(retention.reconciliation_barrier(shared=True))
            if stop.is_set() or retire.is_set():
                return None
            skipped = []
            try:
                # Each probe obtains fresh settings, gates and ownership in
                # its own transaction. Bound time spent serializing admission
                # and carry the oldest-ready turn across workers and rounds.
                for _ in range(queue.CLAIM_PROBES):
                    job = queue.claim(name, owner=self.owner,
                                      retiring=lambda: stop.is_set() or retire.is_set(),
                                      prefer_waiting=self.claims==queue.FAIR_INTERVAL-1,
                                      after_exclusion=self.after_exclusion, skipped=skipped)
                    self.after_exclusion = isinstance(job, queue.SkippedClaim)
                    if not self.after_exclusion:
                        break
                    skipped.append(job.job_id)
                else:
                    job = None
            except Exception as exc:
                if not supervisor_db.is_pool_timeout(exc):
                    raise
                # No claim transaction could start. The independent control
                # connection can still renew leases and detect a lost lock.
                self.paused_until = time.monotonic() + 10
                log.warning('Worker pool checkout delayed')
                return None
            if job:
                self.claims=(self.claims+1)%queue.FAIR_INTERVAL
            self.delay = 0 if job or skipped else min(5, max(1, self.delay * 2))
            self.ready = time.monotonic() + self.delay
            if job or skipped:
                self.condition.notify()
            return job


def worker_loop(name, stop, retire, active, mutex, fatal, gate):
    worker_runtime.slot_started(name)
    try:
        while not stop.is_set() and not retire.is_set():
            close_old_connections()
            job = None
            try:
                with ExitStack() as stack:
                    job = gate.claim(name, stop, retire, stack)
                    if job:
                        config = effective()
                        claim = (job.pk, job.token)
                        with mutex:
                            active[name] = claim
                        try:
                            connections.close_all()
                            with worker_runtime.attempt(name, job):
                                try:
                                    with space.worker(job), retention.worker_claim(job):
                                        processing.process(job, config)
                                    from . import automatic_edition
                                    automatic_edition.after_job(job,config)
                                except Exception as exc:
                                    if queue.committed_success(job):
                                        log.exception('Post-commit cleanup deferred for %s',job.pk)
                                        queue.record_deferred_cleanup(job)
                                    else:
                                        if not isinstance(exc, (ProviderWait, queue.AlbumContention)):
                                            log.exception('Job %s failed', job.pk)
                                        queue.fail(job, exc, config['PROCESSING_MAX_RETRIES'])
                        finally:
                            connections.close_all()
                            with mutex:
                                if active.get(name) == claim:
                                    del active[name]
                    else:
                        connections.close_all()
            except Exception:
                # Includes an ambiguous commit or an exception unwinding a
                # worker context. Never infer success from job state alone.
                connections.close_all()
                try:
                    if job and queue.committed_success(job):
                        log.exception('Attempt completed before worker cleanup failed for %s',job.pk)
                        queue.record_deferred_cleanup(job)
                        continue
                except Exception:
                    log.exception('Could not confirm the exact attempt outcome')
                # A claim whose final state could not be written is recovered after restart,
                # rather than risking concurrent execution.
                log.exception('Worker could not continue safely')
                fatal.set();stop.set()
    finally:
        connections.close_all()

@supervisor_db.isolated
def main():
    stop = threading.Event()
    fatal=threading.Event()
    shutdown = threading.Event()
    def terminate(*_):
        shutdown.set()
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, terminate)
    os.umask(int(os.environ.get('UMASK', '002'), 8))
    # Dedicated connection, never pooled: protects the lifetime of this app process.
    print('Startup: connecting to PostgreSQL and acquiring the supervisor lock.', flush=True)
    with ExitStack() as lifetime, psycopg.connect(os.environ['DATABASE_URL'], autocommit=True, connect_timeout=10) as lock:
        if not lock.execute('SELECT pg_try_advisory_lock(714203501)').fetchone()[0]:
            raise RuntimeError('Another Music Manager supervisor is running.')
        # An older owner can lose its leadership connection while draining or
        # streaming. Its independent session and the replacement transaction
        # both exclude startup, even after the original supervisor dies.
        if not lock.execute('SELECT pg_try_advisory_lock(714203502)').fetchone()[0]:
            raise RuntimeError('A database restore is still active. Startup deferred.')
        pid, started, capacity = lock.execute('''
            SELECT pid, backend_start, current_setting('max_connections')::integer
                    - current_setting('superuser_reserved_connections')::integer
                    - coalesce(current_setting('reserved_connections',true)::integer,0)
            FROM pg_stat_activity WHERE pid=pg_backend_pid()''').fetchone()
        # A previous supervisor may have lost only its control session.
        # No old worker may straddle schema changes or claim recovery.
        with retention.reconciliation_barrier(shared=False):
            print('Startup: Applying database migrations. Large indexes can take time.', flush=True)
            subprocess.run([sys.executable, 'manage.py', 'migrate', '--noinput'], check=True)
            print('Startup: Preparing static assets.', flush=True)
            subprocess.run([sys.executable, 'manage.py', 'collectstatic', '--noinput'], check=True)
            erase_service.startup()
            config = effective()
            reset_held = MaintenanceEvent.objects.filter(kind='erase',state='held').exists()
            if not reset_held:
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
        if not reset_held:
            # Resume earlier analysis-only work; permanent observations need the new identity stage.
            Job.objects.filter(state='blocked',step='identity_pending').update(state='queued',finished_at=None,available_at=timezone.now())
            if config['MEDIA_WRITE_ENABLED']:
                Job.objects.filter(state='blocked',step__in=['retention_disabled','review_hold_disabled','metadata_writes_disabled']).update(state='queued',finished_at=None,available_at=timezone.now())
                startup_jobs.resume_publications()
            Job.objects.filter(kind='adopt',state='succeeded',step='adopted_observation').update(state='queued',finished_at=None,available_at=timezone.now())
        lock.execute('SELECT pg_advisory_unlock(714203502)')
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
        gate = ClaimGate((pid, started))
        next_start = 0
        delayed_heartbeats = set()
        tuner = worker_runtime.Adaptive()
        resources = worker_scaling.Resources()
        last_estimates = None
        next_sample = 0
        workers = {}
        active = {}
        mutex = threading.Lock()
        restore_event = erase_event = preview = None
        try:
            while not stop.is_set():
                if web.poll() is not None or not scanner.is_alive() or not maintenance.is_alive() or not reporting.is_alive():
                    raise RuntimeError('Web, discovery or maintenance stopped unexpectedly')
                lock.execute('SELECT 1')
                restore_event=MaintenanceEvent.objects.filter(kind='restore',state='queued').order_by('pk').first()
                erase_event = MaintenanceEvent.objects.filter(kind='erase',state='queued').first()
                if not restore_event and not erase_event and (not preview or not preview.is_alive()):
                    plan = MaintenanceEvent.objects.filter(kind='erase',state='planning').first()
                    if plan:
                        preview = threading.Thread(target=erase_service.build_preview,args=(plan,stop),name='reset-preview')
                        preview.start()
                if restore_event or erase_event:
                    # The request is admitted only paused/drained. Stop all other DB writers.
                    barrier = lifetime.enter_context(psycopg.connect(
                        os.environ['DATABASE_URL'], autocommit=True, connect_timeout=10))
                    if not barrier.execute('SELECT pg_try_advisory_lock_shared(714203502)').fetchone()[0]:
                        raise RuntimeError('Startup is already in progress. Database restore stopped.')
                    def require_owner():
                        # Both connections are dedicated and never reconnect.
                        lock.execute('SELECT 1').fetchone()
                        barrier.execute('SELECT 1').fetchone()
                    require_owner()
                    break
                if phase != 'ready':
                    phase = renew()
                    if phase != 'ready':
                        connections.close_all()
                        stop.wait(2)
                        continue
                config=effective()
                logfiles.configure(config)
                before = worker_runtime.snapshot()
                pressure_signal = worker_runtime.pressure()
                pool = space.pool_status()
                pressure_signal.update(resources.sample())
                space.configure(config, pressure_signal)
                storage = space.snapshot()
                pressure_signal.update(worker_scaling.workload(storage, before['tasks']))
                # Same admission as claim(), without locks, writes or whole-queue counts.
                kinds = []
                fresh_audio = False
                ready = None
                adaptive = config['ADAPTIVE_WORKERS'] and config['NUMBER_OF_WORKERS'] > 0
                if adaptive:
                    control = Control.objects.get(pk=1)
                    demand = queue.ready_jobs(control, timezone.now(), config)
                    sample = list(demand.order_by('-priority','created_at','pk')
                                  .values_list('kind','step','attempts')[:worker_scaling.DEMAND_SAMPLE])
                    kinds = [kind for kind, _, _ in sample]
                    fresh_audio = any(kind in ('raw','adopt') and step == 'queued' and not attempts
                                      for kind, step, attempts in sample)
                    ready = len(kinds)
                    if ready:
                        gate.wake()
                with mutex:
                    busy = len(active)
                    sole_claim = next(iter(active.values())) if busy == 1 else None
                relief = (config['ADAPTIVE_WORKERS'] and config['NUMBER_OF_WORKERS'] >= 2
                          and tuner.target == 1 and len(workers) == 1 and sole_claim is not None
                          and worker_runtime.long_attempt(*sole_claim))
                wanted = tuner.choose(config, busy, ready, pressure_signal,
                    sum(v['completed']-v['failed'] for v in before['slots'].values()),
                    pool.get('waiting',0), relief=relief, workload_kinds=kinds, fresh_audio=fresh_audio,
                    wait_counts=(storage['capacity_waits'], pool.get('queued', 0),
                                 sum(v['waits'] for v in before['slots'].values())),
                    draining=any(retire.is_set() for _, retire in workers.values()))
                # Each busy worker also needs one unpooled barrier session.
                # Leave room for control, inventory, web and pooled work.
                reserve = 6 + 2 * pool.get('maximum', 1)
                capacity_limit = max(1, capacity - reserve)
                capacity_limited = wanted > capacity_limit
                wanted = min(wanted, capacity_limit)
                for slot, (thread, retire) in list(workers.items()):
                    if not thread.is_alive():
                        workers.pop(slot)
                        worker_runtime.slot_stopped(f'worker-{slot}')
                        Worker.objects.filter(pk=f'worker-{slot}').update(state='offline', job=None)
                    elif slot >= wanted:
                        retire.set()
                additions = min(worker_scaling.DEMAND_SAMPLE, wanted - len(workers))
                for slot in range(wanted):
                    if additions <= 0 or stop.is_set() or time.monotonic() < next_start:
                        break
                    if slot in workers:
                        continue
                    try:
                        retire = threading.Event()
                        thread = threading.Thread(target=worker_loop,
                            args=(f'worker-{slot}',stop,retire,active,mutex,fatal,gate))
                        thread.start()
                    except (RuntimeError, OSError, MemoryError):
                        next_start = time.monotonic() + 30
                        log.exception('Worker start delayed')
                        break
                    workers[slot] = (thread, retire)
                    additions -= 1
                with mutex:
                    snapshot = dict(active)
                skipped = queue.heartbeat_batch([f'worker-{slot}' for slot in workers], snapshot)
                sustained = len(skipped & delayed_heartbeats)
                delayed_heartbeats = skipped
                estimates = space.snapshot()
                warnings = []
                if config.get('invalid_worker_limit'):
                    warnings.append('Invalid worker count. Correct the setting to enable new claims.')
                if capacity_limited:
                    warnings.append('Worker target reduced to leave room for database connections.')
                if time.monotonic() < next_start:
                    warnings.append('The host could not start another worker. Retrying in 30 seconds.')
                if time.monotonic() < gate.paused_until:
                    warnings.append('Claims temporarily delayed while waiting for a database connection.')
                if sustained:
                    warnings.append(f'Heartbeat delayed by busy database rows for {sustained} workers.')
                runtime = {**worker_runtime.snapshot(),'target':wanted,'maximum':config['NUMBER_OF_WORKERS'],
                    'warnings':warnings, 'adaptive':config['ADAPTIVE_WORKERS'],'pressure':pressure_signal,'reason':tuner.reason,
                    **tuner.telemetry(), 'profile':config['ADAPTIVE_WORKER_PROFILE'],
                    'ready':ready, 'sample_limit':worker_scaling.DEMAND_SAMPLE,
                    'busy':len(snapshot),'pool_wait':pool.get('waiting',0)}
                # Publish changes to work and contention promptly. Do not rewrite
                # an idle snapshot for every small cumulative counter change.
                sample_key = (tuple(warnings), estimates, pool.get('waiting'), pool.get('errors'), pool.get('connect_errors'), runtime['tasks'], wanted, tuner.reason,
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
            if preview:
                preview.join()
            for thread, retire in workers.values():
                retire.set()
                thread.join()
            try:
                web.wait(timeout=30)
            except subprocess.TimeoutExpired:
                web.kill()
                web.wait()
            connections.close_all()
        if erase_event and not restore_event and not fatal.is_set() and web.returncode == 0:
            def require_reset_owner():
                if shutdown.is_set():
                    raise InterruptedError('Shutdown requested')
                require_owner()
            with retention.reconciliation_barrier(shared=False):
                erase_service.execute(erase_event,require_reset_owner)
        if restore_event and not fatal.is_set():
            try:
                require_owner()
                backups.claim_restore(restore_event)
                from .restore_status import serve
                with serve(restore_event.details.get('progress_token_hash','')) as progress:
                    backups.restore(restore_event,effective(),progress,require_owner=require_owner,leader=pid)
            except Exception as exc:
                log.exception('Database restore failed')
                # A lost connection at COMMIT can be ambiguous. Check the
                # committed restore marker before recording a failed request.
                completed=MaintenanceEvent.objects.filter(kind='restore',state='succeeded',details__restore_request=restore_event.pk,details__id=restore_event.details['id'],details__pre_restore_backup=restore_event.details.get('pre_restore_backup')).exists()
                if not completed and restore_event.details.get('restore_owner'):
                    backups.owned_restore(restore_event).update(state='failed',updated_at=timezone.now(),details={**restore_event.details,'error':str(exc)[:1000]})
            finally:
                connections.close_all()
            # Docker restarts the supervisor; restored processing remains paused.
    return 1 if fatal.is_set() else 0

if __name__ == '__main__':
    raise SystemExit(main())
