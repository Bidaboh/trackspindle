"""Staff-confirmed recovery of unused intents; never remove or overwrite unknown files."""
import os
from pathlib import Path
from django.db import transaction
from . import retention,publication,upgrades
from .models import FileOperation,Job,Event,Publication,MaintenanceEvent,Edition

def path_in(root,value):
    path=Path(value)
    if not path.is_absolute() or not path.is_relative_to(root):
        raise ValueError('Operation path is outside its configured role')
    return retention.safe_path(root,str(path.relative_to(root)))

def abandon(op,config,actor):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Enable media writes before recovery')
    if op.state not in ('pending','conflict'):
        raise ValueError('Operation is not pending or conflicting')
    d=op.details
    if d.get('manifest'):
        root=retention.role_root(config,'share')
        dest=path_in(root,op.destination)
        stage=path_in(root,d['stage'])
        if stage.parent!=dest.parent or not stage.name.startswith('.mm-publish-'+str(op.job_id)+'-'):
            raise ValueError('Unexpected staging location')
        if publication.check_directory(dest,d['manifest']):
            raise ValueError('New album is already installed; retry its job to register it')
        old=d.get('old_manifest')
        if old:
            previous=publication.recorded_directory(root,d.get('old_directory',str(dest)),d['profile'])
            archive=path_in(root,d['archive'])
            if archive!=previous.parent/('.mm-previous-'+str(op.pk)):
                raise ValueError('Unexpected previous album location')
            if os.path.lexists(archive):
                if os.path.lexists(previous) or not publication.check_directory(archive,old):
                    raise ValueError('Cannot restore previous album without risking existing files')
                publication.install_directory(archive,previous)
            elif not publication.check_directory(previous,old):
                raise ValueError('Previous album cannot be verified; keep intent for recovery')
        # A known staged album can now be explicitly released from System.
        MaintenanceEvent.objects.filter(kind='publication_stage',state='recorded',details__stage=str(stage)).update(state='abandoned')
        pub=Publication.objects.filter(edition_id=d['edition'],profile_id=d['profile']).first()
        if pub:
            publication.state(pub,'conflict',error='Installation cancelled by administrator; existing files preserved')
    elif d.get('kind')=='track_upgrade':
        root=retention.role_root(config,d['role'])
        if str(root)!=d['root']:
            raise ValueError('Configured role changed')
        dest,old,stage,archive=upgrades.intent_paths(op,config)
        if upgrades.same(dest,op.expected_sha256):
            raise ValueError('New audio is already installed; retry its job to register it')
        if os.path.lexists(archive):
            if os.path.lexists(old) or (dest!=old and os.path.lexists(dest)) or not upgrades.same(archive,d['old_sha']):
                raise ValueError('Cannot restore previous track without risking existing files')
            publication.install_directory(archive,old)
        elif not upgrades.same(old,d['old_sha']):
            raise ValueError('Previous audio cannot be verified')
        # Keep staged bytes even on cancellation: they may be the only copy.
    elif d.get('role'):
        root=retention.role_root(config,d['role'])
        if str(root)!=d['root']:
            raise ValueError('Configured role changed')
        dest=path_in(root,op.destination)
        if upgrades.same(dest,op.expected_sha256):
            raise ValueError('Audio already installed; retry its job to register it')
        # No old bytes moved in an initial no-overwrite hardlink operation.
    else:
        raise ValueError('Unknown operation type')
    with transaction.atomic():
        row=FileOperation.objects.select_for_update().get(pk=op.pk)
        if row.state not in ('pending','conflict'):
            raise ValueError('Operation state changed')
        row.state='cancelled';row.save(update_fields=['state','updated_at'])
        job=Job.objects.select_for_update().get(pk=op.job_id)
        if job.state in ('queued','failed','blocked'):
            if job.state=='queued':
                from .models import Attempt
                job.finished_at=Attempt.objects.filter(job=job,number=job.attempts).values_list('finished_at',flat=True).first()
            job.state='failed';job.error='File intent cancelled by administrator; review or retry'
            job.save(update_fields=['state','finished_at','error','updated_at'])
        if job.edition_id:
            Edition.objects.filter(pk=job.edition_id).update(publication_dirty=job.kind=='metadata_update')
        Event.objects.create(job=job,kind='operation_cancelled',message='Managed intent cancelled; previous and unknown bytes preserved',data={'operation':str(op.pk),'actor':actor})
