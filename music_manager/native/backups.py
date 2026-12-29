"""Private PostgreSQL custom archives; authenticated manifest and transactional restore."""
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from django.conf import settings
from django.db import transaction,connections,connection
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone
from .models import Control, MaintenanceEvent, Job, FileOperation
from . import archive_io, database_storage
from .configuration import ROLES


OPERATIONS=('archive_scan','backup','backup_import','backup_import_local','restore')


def busy():
    return MaintenanceEvent.objects.filter(kind__in=OPERATIONS,state__in=['queued','running']).exists()


def restore_blocker(control, current=None):
    if not control.paused or Job.objects.filter(state='running').exists():
        return 'Pause and drain processing before restoring'
    if FileOperation.objects.filter(state__in=['pending','conflict']).exists():
        return 'Resolve pending or conflicting file operations in System before restoring'
    if MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(kind='permanent_reconcile').exclude(pk=current).exists():
        return 'Another maintenance operation is active'
    from .metadata_requests import active
    if active().exists():return 'Finish or stop active metadata requests before restoring'
    from .models import BulkRetryRequest
    if BulkRetryRequest.objects.filter(state__in=['preparing','queued','running']).exists():
        return 'Finish or stop active bulk retry requests before restoring'
    return ''


ID=re.compile(r'^[0-9a-f]{32}$')
SCHEMA='0046_frontier_comparison'
# 0004 was incorrectly labeled by several earlier source increments. Do
# not guess an archive's actual schema or silently relabel it.
SUPPORTED_SCHEMAS=('0007_operational_indexes','0008_metadata_copies','0009_managed_locations','0010_online_reconciliation','0011_worker_job_related_name','0012_alter_album_merged_into_alter_artist_merged_into','0013_location_portable_signature','0014_job_finished_at','0015_metadata_facts','0016_metadata_enrichment','0017_metadata_requests','0018_archive_index','0019_scheduling_indexes','0020_permanent_changes','0021_statistics_dirty','0022_permanent_move_evidence','0023_local_editions','0024_bulk_retry','0025_edition_added_at','0026_retention_statistics','0027_audio_statistics','0028_collection_history','0029_operational_statistics','0030_fact_decisions','0031_first_setup','0032_album_observation','0033_approved_association','0034_identification_outcome','0035_identification_scope','0036_reconsideration','0037_profile_outcomes','0038_catalog_search','0039_identity_progress','0040_primary_key_serialization','0041_live_counts','0042_live_notifications','0043_identification_diagnostics','0044_identification_frontier','0045_identification_hypotheses',SCHEMA)

def require_supported(data):
    if data.get('schema') not in SUPPORTED_SCHEMAS:
        raise ValueError('Unsupported native backup schema; use a correctly labeled 0007 or later archive')
    if type(data.get('size')) is not int or data['size']<=0 or not re.fullmatch(r'[0-9a-f]{64}',str(data.get('sha256',''))):
        raise ValueError('Invalid signed archive size or hash')
    return data['schema']

def installed_history(schema=SCHEMA):
    """Check the native chain, including gaps before the first supported export."""
    graph=MigrationLoader(None,ignore_no_migrations=True).graph
    applied=set(MigrationRecorder(connection).applied_migrations())
    if graph.leaf_nodes('native')!=[('native',SCHEMA)] or ('native',schema) not in graph.nodes:
        raise ValueError('Installed migrations do not match the supported backup versions')
    native={node for node in graph.forwards_plan(('native',SCHEMA)) if node[0]=='native'}
    if native!={node for node in applied if node[0]=='native'} or ('native',schema) not in native:
        raise ValueError('Native migration history is incomplete or unexpected. Inspect startup logs.')
    return applied


def last_request_id():
    return MaintenanceEvent.objects.filter(kind='restore').order_by('-pk').values_list('pk',flat=True).first()


def latest_restore():
    return MaintenanceEvent.objects.filter(kind='restore',state='succeeded').order_by('-pk').first()


def reconciliation_pending(event):
    return bool(event and event.details.get('inventory_required'))


def restore_identity(config,data):
    from .archive_index import scope
    return {'manifest_hash':hashlib.sha256(canonical(data)).hexdigest(),
            'scope':scope(config),'target_schema':SCHEMA}


def root(config):
    path=Path(config['BACKUP_DIRECTORY_PATH'])
    for key in ROLES.values():
        media=Path(config[key])
        if path.is_relative_to(media) or media.is_relative_to(path):
            raise ValueError('Backup and media directories must not overlap')
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    if path.resolve(strict=True)!=path or not path.is_dir() or path.stat().st_mode&0o077:
        raise ValueError('Backup directory must be private (0700) and not a symlink')
    return path

def key():
    return (os.environ.get('BACKUP_SIGNING_KEY') or settings.SECRET_KEY).encode()

def canonical(data):
    return json.dumps(data,sort_keys=True,separators=(',',':')).encode()

def sign(data):
    return hmac.new(key(),canonical(data),hashlib.sha256).hexdigest()

def paths(config,identifier):
    if not ID.fullmatch(identifier):
        raise ValueError('Invalid backup identifier')
    folder=root(config)
    return folder/(identifier+'.dump'),folder/(identifier+'.json')

def pg_env(database=None):
    db=settings.DATABASES['default']
    return {**os.environ,'PGHOST':str(db['HOST']),'PGPORT':str(db['PORT']),'PGUSER':db['USER'],
            'PGDATABASE':database or db['NAME'],'PGPASSWORD':db['PASSWORD'],'PGCONNECT_TIMEOUT':'10'}

def command(args,env=None,stdin=subprocess.DEVNULL):
    # Never include a connection URL/password on the command line or in recorded errors.
    result=subprocess.run(args,env=env if env is not None else pg_env(),stdin=stdin,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True)
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed (exit {result.returncode}); inspect PostgreSQL service logs')

def signed_data(raw,identifier=None):
    if len(raw)>65536:raise ValueError('Backup manifest is too large')
    try:
        signed=json.loads(raw)
        data=signed['backup']
        if (not isinstance(data,dict) or not isinstance(data.get('id'),str)
                or not ID.fullmatch(data['id']) or (identifier is not None and data['id']!=identifier)
                or not isinstance(data.get('created_at'),str)
                or not hmac.compare_digest(str(signed['signature']),sign(data))):
            raise ValueError
    except (TypeError,KeyError,ValueError,RecursionError):
        raise ValueError('Invalid manifest or untrusted backup signature') from None
    if type(data.get('size')) is not int or data['size']<=0:
        raise ValueError('Invalid signed archive size')
    if not isinstance(data.get('sha256'),str) or not re.fullmatch(r'[0-9a-f]{64}',data['sha256']):
        raise ValueError('Invalid signed archive hash')
    return data


def file_stamp(info):
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def safety_status(config,event):
    """Cheap staff-page lookup. Do not hash a database dump during polling."""
    if not event:return None
    evidence=event.details.get('safety_readback')
    identifier=event.details.get('pre_restore_backup')
    if not isinstance(evidence,dict) or not isinstance(identifier,str) or not ID.fullmatch(identifier):
        return None
    result={'id':identifier,'available':False}
    try:
        _,data=verify(config,identifier,full=False)
        if (evidence.get('manifest_hash')==hashlib.sha256(canonical(data)).hexdigest()
                and data['size']==evidence.get('size')):
            result.update(available=True,size=data['size'],created=data['created_at'],
                          manifest_hash=evidence['manifest_hash'])
    except (OSError,ValueError,KeyError):
        pass
    return result


def checked_archive(config,identifier,full=True,progress=None):
    return checked_pair(config,identifier,full,progress)[:3]


def checked_pair(config,identifier,full=True,progress=None):
    """Caller owns the open, checked descriptor. Never reopen a download by path."""
    archive,manifest=paths(config,identifier)
    with archive_io.private_reader(manifest) as stream:
        raw=stream.read(65537)
    data=signed_data(raw,identifier)
    stream=archive_io.private_reader(archive)
    try:
        info=os.fstat(stream.fileno())
        if info.st_size!=data['size']:
            raise ValueError('Archive size differs from signed manifest')
        if full:
            digest=hashlib.sha256()
            count=0
            while chunk:=stream.read(archive_io.BLOCK):
                digest.update(chunk)
                count+=len(chunk)
                if count>data['size']:raise ValueError('Archive grew during validation')
                if progress:progress('Validating backup archive',count,data['size'])
            if count!=data['size'] or file_stamp(info)!=file_stamp(os.fstat(stream.fileno())):
                raise ValueError('Archive changed while being read')
            if not hmac.compare_digest(digest.hexdigest(),data['sha256']):
                raise ValueError('Archive differs from signed manifest')
            stream.seek(0)
        return stream,raw,data,file_stamp(info)
    except Exception:
        stream.close()
        raise


def verify(config,identifier,full=True,progress=None):
    stream,_,data=checked_archive(config,identifier,full,progress)
    stream.close()
    return paths(config,identifier)[0],data


def create(config,event=None,progress=None,*,identifier=None):
    installed_history()
    footprint=database_storage.live_bytes()
    connections.close_all()
    identifier=identifier or uuid.uuid4().hex
    archive,manifest=paths(config,identifier)
    phase='Creating pre-restore safety backup' if progress else 'Exporting database'
    if event is not None:
        event.details={**event.details,'archive_id':identifier}
        report=archive_io.reporter(event)
    else:
        def report(label,size,total):
            if progress:progress(label,size)
    with archive_io.private_stage(archive.parent) as (stage,stream), tempfile.TemporaryFile() as errors:
        with subprocess.Popen(['pg_dump','--format=custom','--no-owner','--no-privileges'],
                env=pg_env(),stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=errors) as process:
            try:
                size,checksum=archive_io.transfer(iter(lambda:process.stdout.read(archive_io.BLOCK),b''),
                    stream,archive.parent,config,report,phase)
            except Exception:
                if process.poll() is None:process.terminate()
                raise
            if process.wait()!=0:raise RuntimeError('pg_dump failed. Inspect PostgreSQL service logs')
        data={'id':identifier,'created_at':timezone.now().isoformat(),'schema':SCHEMA,'size':size,'sha256':checksum}
        if footprint:data['database_bytes']=footprint
        archive_io.publish(stage,archive,manifest,canonical({'backup':data,'signature':sign(data)}))
        return data


@transaction.atomic
def request_backup(config,scheduled=False):
    control=Control.objects.select_for_update().get(pk=1)
    if busy():
        return None
    return MaintenanceEvent.objects.create(kind='backup',state='queued',details={'scheduled':scheduled})

def tick(config,stop):
    from . import archive_index
    interval=config['BACKUP_INTERVAL_HOURS']
    if interval:
        # Any recent attempt (including a failure) suppresses another scheduled
        # attempt for the interval. Avoid sorting the full successful history.
        cutoff=timezone.now()-timedelta(hours=interval)
        if not MaintenanceEvent.objects.filter(kind='backup',created_at__gte=cutoff).exists():
            request_backup(config,True)
    # Idle passes need no control lock. Always recheck eligibility under lock.
    waiting=MaintenanceEvent.objects.filter(kind__in=['backup','backup_import_local','archive_scan'],state='queued')
    if not waiting.exists():return
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return
        row=waiting.select_for_update().order_by('pk').first()
        if not row:return
        if MaintenanceEvent.objects.filter(kind__in=OPERATIONS,state='running').exists():return
        row.state='running'
        row.details['phase']={'archive_scan':'Inspecting stored archives','backup':'Exporting database',
                              'backup_import_local':'Validating private incoming archive'}[row.kind]
        row.save()
    try:
        # The path may have changed between the scheduler snapshot and claim.
        from .configuration import effective
        config=effective()
        if row.kind=='archive_scan':
            row.state='succeeded' if archive_index.scan(config,row,stop) else 'interrupted'
            row.save()
            return
        data=create(config,row) if row.kind=='backup' else import_local(config,row.details['id'],row)
        archive_index.record(config,data,row)
        row.details={**row.details,'backup':data,'phase':'Complete','bytes_processed':data['size'],'bytes_total':data['size']};row.state='succeeded'
    except Exception as exc:
        row.details={**row.details,'error':str(exc)[:1000]};row.state='failed'
    row.save()

@transaction.atomic
def request_restore(identifier,identity,token_hash,previous):
    control=Control.objects.select_for_update().get(pk=1)
    if previous!=last_request_id():
        raise ValueError('Another restore was requested. Start a new review.')
    reason=restore_blocker(control)
    if reason:raise ValueError(reason)
    return MaintenanceEvent.objects.create(kind='restore',state='queued',details={'id':identifier,'identity':identity,'phase':'Waiting for supervisor','progress_token_hash':token_hash})

def restore(event,config,progress=lambda *args:None):
    # The supervisor stopped all ordinary writers. An older native schema
    # must migrate in an isolated database before the live transaction.
    reason=restore_blocker(Control.objects.get(pk=1),event.pk)
    if reason:raise ValueError(reason)
    identifier=event.details['id']
    from .restore_upgrade import prepared_archive
    def report(phase,count=0,total=None):
        # Only persist phase transitions before live replacement. Once psql
        # begins, database writes from another session could block the restore.
        if phase!=event.details.get('phase'):
            event.details={**event.details,'phase':phase}
            event.save(update_fields=['details','updated_at'])
            connections.close_all()
        progress(phase,count,total)
    report('Validating backup archive')
    archive,_,data,incoming_stamp=checked_pair(config,identifier,progress=report)
    with archive:
        if event.details.get('identity')!=restore_identity(config,data):
            raise ValueError('Backup or destination changed since confirmation. Review it again.')
        expected=sorted(installed_history(require_supported(data)))
        # Pass the verified descriptor to pg_restore, never reopen the named pair.
        with prepared_archive(archive,data,config,event,report) as prepared:
            prepared_stamp=file_stamp(os.fstat(prepared.fileno()))
            rescue_id=uuid.uuid4().hex
            event.details={**event.details,'safety_attempt':rescue_id,
                           'source_schema':data['schema'],'target_schema':SCHEMA}
            report('Creating pre-restore safety backup')
            rescue=create(config,progress=report,identifier=rescue_id)
            event.details={**event.details,'pre_restore_backup':rescue_id}
            phase='Reading back the pre-restore safety backup'
            report(phase,0,rescue['size'])
            def safety_progress(_,count,total):
                progress(phase,count,total)
            safety,raw,record,saved_stamp=checked_pair(config,rescue_id,progress=safety_progress)
            with safety:
                if record!=rescue:
                    raise ValueError('Safety backup differs from the completed export. Restore stopped.')
                evidence={'size':record['size'],'manifest_hash':hashlib.sha256(canonical(record)).hexdigest()}
                dump_path,marker_path=paths(config,rescue_id)

                def guard_files():
                    # No Django or database calls while psql holds restore locks.
                    if (file_stamp(os.fstat(archive.fileno()))!=incoming_stamp
                            or file_stamp(os.fstat(prepared.fileno()))!=prepared_stamp):
                        raise ValueError('Restore input changed during maintenance. Restore stopped.')
                    if (file_stamp(os.fstat(safety.fileno()))!=saved_stamp
                            or file_stamp(dump_path.lstat())!=saved_stamp):
                        raise ValueError('Safety archive changed during maintenance. Restore stopped.')
                    with archive_io.private_reader(marker_path) as marker:
                        if marker.read(65537)!=raw:
                            raise ValueError('Safety manifest changed during maintenance. Restore stopped.')

                guard_files()
                event.details={**event.details,'phase':'Restoring transactionally','safety_readback':evidence}
                event.save()
                install_archive(prepared,identifier,rescue_id,data['schema'],event.pk,expected,
                                progress,evidence,guard_files)


def install_archive(archive,identifier,rescue_id,source_schema,event_id,expected,progress,evidence,guard_files):
    assert ID.fullmatch(identifier) and ID.fullmatch(rescue_id)
    details=json.dumps({'id':identifier,'pre_restore_backup':rescue_id,'safety_readback':evidence,'source_schema':source_schema,'target_schema':SCHEMA,'restore_request':int(event_id),'phase':'Database restored. Permanent inventory pending','inventory_required':True,'inventory_roles':[]})
    details_hex=details.encode().hex()
    # The expected migration set comes from the current installed database,
    # never the archive. Encode as JSON hex to avoid SQL string interpolation.
    expected_hex=json.dumps(expected,separators=(',',':')).encode().hex()
    guard=("DO $mm$ BEGIN IF (SELECT COALESCE(jsonb_agg(jsonb_build_array(app,name) ORDER BY app COLLATE \"C\",name COLLATE \"C\"),'[]'::jsonb) FROM django_migrations) "
           "IS DISTINCT FROM convert_from(decode('"+expected_hex+"','hex'),'UTF8')::jsonb THEN "
           "RAISE EXCEPTION 'Restored migration history does not match installed application'; END IF; "
           "IF NOT EXISTS (SELECT 1 FROM native_control WHERE id=1) THEN RAISE EXCEPTION 'Missing restored control row'; END IF; END $mm$;\n")
    tail=("\nSET LOCAL search_path TO public, pg_catalog;\n"+guard+"UPDATE native_control SET paused=true, setup_phase='ready', setup_access='{}'::jsonb, adoption_scanned=false, adoption_error='', review_sweeping=false;\n"
          "UPDATE native_maintenanceevent SET state='interrupted', updated_at=now() WHERE state IN ('queued','running');\n"
          "UPDATE native_bulkretryrequest SET state='interrupted', message='Restored request was not resumed', finished_at=now(), updated_at=now() WHERE state IN ('preparing','ready','queued','running');\n"
          "INSERT INTO native_maintenanceevent(kind,state,details,created_at,updated_at) VALUES ('restore','succeeded',convert_from(decode('"
          +details_hex+"','hex'),'UTF8')::jsonb,now(),now());\nCOMMIT;\n").encode()
    connections.close_all()
    progress('Streaming transactional restore')
    # Explicit BEGIN and COMMIT only after successful pg_restore. EOF or any
    # failure before COMMIT closes the psql session and rolls back the transaction.
    with tempfile.TemporaryFile() as producer_error,tempfile.TemporaryFile() as consumer_error:
        producer=subprocess.Popen(['pg_restore','--clean','--if-exists','--no-owner','--no-privileges','--file=-'],
            stdout=subprocess.PIPE,stderr=producer_error,env=pg_env(),stdin=archive)
        consumer=None
        try:
            consumer=subprocess.Popen(['psql','--no-psqlrc','--set=ON_ERROR_STOP=1','--file=-'],
                stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=consumer_error,env=pg_env())
            consumer.stdin.write(b'BEGIN;\n')
            total=0
            while chunk:=producer.stdout.read(1024*1024):
                consumer.stdin.write(chunk)
                total+=len(chunk)
                progress('Streaming transactional restore',total)
            if producer.wait()!=0:
                raise RuntimeError('pg_restore failed; transaction not committed')
            guard_files()
            progress('Committing restored database',total)
            consumer.stdin.write(tail)
            consumer.stdin.close()
            if consumer.wait()!=0:
                raise RuntimeError('psql restore failed; inspect PostgreSQL logs')
            progress('Restore complete; restarting paused')
        finally:
            producer.stdout.close()
            if producer.poll() is None:
                producer.terminate();producer.wait()
            if consumer is not None:
                if not consumer.stdin.closed:
                    try:consumer.stdin.close()
                    except OSError:pass
                if consumer.poll() is None:
                    consumer.wait()

def store_import(config,raw,chunks,event,identifier=None,reservation=None,upload_size=None):
    data=signed_data(raw,identifier)
    require_supported(data)
    if reservation is not None:
        if upload_size != data['size']:
            raise ValueError('Archive differs from signed size')
        # Spool bytes are already reflected in free space. Reserve only the
        # exact future stage and manifest writes after authenticating the size.
        reservation.resize(data['size']+len(raw))
        reservation.check()
    archive,manifest=paths(config,data['id'])
    if os.path.lexists(archive) or os.path.lexists(manifest):
        raise ValueError('Backup identifier already exists. Inspect any incomplete archive before retrying')
    event.details={**event.details,'archive_id':data['id']}
    with archive_io.private_stage(archive.parent) as (stage,stream):
        _,checksum=archive_io.transfer(chunks,stream,archive.parent,config,archive_io.reporter(event),
            'Copying and checking signed archive',data['size'],reservation=reservation)
        if not hmac.compare_digest(checksum,data['sha256']):
            raise ValueError('Archive differs from signed manifest')
        archive_io.publish(stage,archive,manifest,raw)
    return data


@transaction.atomic
def begin_browser_import(actor):
    """Admit before multipart parsing, using the same gate as restore."""
    from .configuration import effective
    Control.objects.select_for_update().get(pk=1)
    if busy():
        raise ValueError('Another database operation is active')
    config=effective()
    event=MaintenanceEvent.objects.create(kind='backup_import',state='running',
        details={'actor':actor,'browser_pid':os.getpid(),'phase':'Receiving browser upload'})
    return event,config


def import_archive(upload,manifest_upload,event,config,reservation):
    from . import archive_index
    # The event and the complete upload's commitment remain active until the
    # middleware closes the spool. Do not create a second maintenance request.
    data=store_import(config,manifest_upload.read(65537),upload.chunks(),event,
        reservation=reservation,upload_size=upload.size)
    archive_index.record(config,data,event)
    event.details={**event.details,'phase':'Complete','backup':data,
                   'bytes_processed':data['size'],'bytes_total':data['size']}
    return data


def recover_browser_import():
    """Interrupted Gunicorn child, not a timeout on a slow/live request.

    All processes share the app container. A reused PID is conservatively
    treated as alive until the next supervisor restart; never guess cleanup of
    a named partial backup stage. Anonymous spool descriptors die with the child.
    """
    from . import storage_budget
    for event in MaintenanceEvent.objects.filter(kind='backup_import',state='running'):
        pid=event.details.get('browser_pid')
        if type(pid) is not int or pid<=1:
            continue
        try:
            os.kill(pid,0)
        except ProcessLookupError:
            with transaction.atomic():
                Control.objects.select_for_update().get(pk=1)
                current=MaintenanceEvent.objects.select_for_update().filter(pk=event.pk,state='running').first()
                if current and current.details.get('browser_pid')==pid:
                    storage_budget.release_upload(current.pk)
                    current.state='interrupted'
                    current.details={**current.details,'error':'Browser upload process stopped. Inspect stored archives before retrying.'}
                    current.save(update_fields=['state','details','updated_at'])
        except PermissionError:
            continue


def import_local(config,identifier,event):
    folder=root(config)
    if not ID.fullmatch(identifier):raise ValueError('Invalid backup identifier')
    inbox=folder/'incoming'
    inbox.mkdir(mode=0o700,exist_ok=True)
    if inbox.resolve(strict=True)!=inbox or not inbox.is_dir() or inbox.stat().st_mode&0o077:
        raise ValueError('Incoming directory must be private (0700)')
    with archive_io.private_reader(inbox/(identifier+'.json')) as meta:
        raw=meta.read(65537)
    with archive_io.private_reader(inbox/(identifier+'.dump')) as source:
        return store_import(config,raw,iter(lambda:source.read(archive_io.BLOCK),b''),event,identifier)


@transaction.atomic
def request_local_import(identifier,config,actor):
    if not ID.fullmatch(identifier):
        raise ValueError('Enter the 32-character backup identifier')
    Control.objects.select_for_update().get(pk=1)
    if busy():
        raise ValueError('Another database operation is active')
    return MaintenanceEvent.objects.create(kind='backup_import_local',state='queued',details={'id':identifier,'actor':actor,'phase':'Waiting for maintenance worker'})
