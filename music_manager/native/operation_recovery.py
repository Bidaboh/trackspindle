"""Staff-confirmed recovery of unused intents; never remove or overwrite unknown files."""
import json
import os
from pathlib import Path
from django.core import signing
from django.utils.crypto import constant_time_compare
from . import retention,publication,upgrades
from .models import FileOperation,Job,Event,Publication,MaintenanceEvent,Edition


def intent_revision(op,actor,*,withdraw=False,adopt=False,adoption=''):
    """Bind the actual evidence, including changes that bypass auto_now."""
    job=op.job
    if (adopt and withdraw) or bool(adoption)!=adopt:
        raise ValueError('Inspect the album again before choosing a recovery action.')
    decision=['adopt',adoption] if adopt else withdraw
    snapshot=[actor,decision,op.pk,op.job_id,op.state,op.updated_at,op.resource_key,
              op.source,op.destination,op.expected_sha256,op.details,
              job.kind,job.state,job.step,job.attempts,job.updated_at,job.edition_id,
              job.location_id,job.generation,job.signature]
    return signing.Signer(salt='native.recovery.intent').signature(
        json.dumps(snapshot,default=str,sort_keys=True,separators=(',',':')))


def reviewed_operation(request,pk,*,lock=False):
    """Check the initial form, the locked admission and the post-admission read."""
    rows=FileOperation.objects.filter(pk=pk,state__in=['pending','conflict'])
    if lock:
        # Match job actions' lock order, then require the same owner.
        job_id=rows.values_list('job_id',flat=True).first()
        job=Job.objects.select_for_update().defer('result','error').filter(pk=job_id).first()
        op=rows.select_for_update().filter(job_id=job_id).first() if job else None
        if op:
            op.job=job
    else:
        op=rows.select_related('job').defer('job__result','job__error').first()
    actions=request.POST.getlist('action')
    withdraw=actions==['withdraw']
    adopt=actions==['adopt']
    tokens=request.POST.getlist('adoption')
    revisions=request.POST.getlist('intent')
    if (not op or actions not in (['cancel'],['withdraw'],['adopt']) or len(revisions)!=1
            or len(request.POST.getlist('_approval'))>1 or len(tokens)!=int(adopt)
            or (adopt and (not tokens[0] or op.job.kind!='publish' or op.details.get('install_phase')!='install_reserved'))
            or (not withdraw and ('manifest' in request.POST or 'revision' in request.POST))
            or not constant_time_compare(revisions[0],intent_revision(op,request.user.pk,withdraw=withdraw,
                adopt=adopt,adoption=tokens[0] if adopt else ''))
            or (withdraw and (request.POST.getlist('manifest')!=[op.expected_sha256]
                              or request.POST.getlist('revision')!=[op.updated_at.isoformat()]))):
        raise ValueError('File intent or job changed. Return to System and inspect it again.')
    return op


def path_in(root,value):
    path=Path(value)
    if not path.is_absolute() or not path.is_relative_to(root):
        raise ValueError('Operation path is outside its configured role')
    return retention.safe_path(root,str(path.relative_to(root)))

def withdraw_album(op,root,stage,dest,previous,archive,actor):
    """Under the album locks, reverse only a proven conflicting installation."""
    d=op.details
    manifest=d['manifest']
    if not d.get('install_evidence') or d.get('install_phase')=='verified_no_change':
        raise ValueError('Installation cannot be established. Preserve the album for inspection.')
    if publication.present(stage):
        publication._verify_move(op,'withdraw',dest,stage,manifest)
        if publication.present(dest) and not (previous==dest and archive and d.get('restore_evidence')):
            raise ValueError('Rollback destination unexpectedly occupied. Preserve both copies.')
        return
    if d.get('restore_evidence') or d.get('install_phase') in ('withdraw_synced','withdraw_reserved'):
        raise ValueError('Returned stage missing. Preserve the operation.')
    if not d.get('withdraw_evidence'):
        try:
            publication.check_registration(root,dest,manifest)
        except publication.RegistrationConflict:
            pass
        else:
            raise ValueError('No conflicting track mapping. Use normal registration recovery.')
    if archive:
        if previous!=dest and publication.present(previous):
            raise ValueError('Cannot safely restore the previous album.')
        publication._verify_move(op,'archive',previous,archive,d['old_manifest'])
    publication._verify_move(op,'install',stage,dest,manifest)
    publication._record_move(op,withdraw_actor=actor)
    publication.install_directory(dest,stage,op=op,phase='withdraw',manifest=manifest)
    publication._verify_move(op,'withdraw',dest,stage,manifest)


def abandon_album(op,root,actor,withdraw):
    d=op.details
    dest=publication.recorded_directory(root,op.destination,d['profile'])
    stage=path_in(root,d['stage'])
    previous=publication.recorded_directory(root,d.get('old_directory',str(dest)),d['profile'])
    old=d.get('old_manifest')
    reserved=previous.parent/('.mm-previous-'+str(op.pk))
    restored = None
    with publication.destination_locks(dest,stage,previous,reserved):
        archive=publication.album_journal(op,root,stage,dest,previous)
        phase=d.get('install_phase','unmoved')
        pub=Publication.objects.filter(edition_id=d['edition'],profile_id=d['profile']).first()
        if (not pub or not publication.catalog_destination_free(root,dest,op.job.edition)
                or (old and not publication.catalog_destination_free(root,previous,op.job.edition))):
            raise ValueError('Missing publication or conflicting destination. Preserve the operation.')
        if withdraw:
            withdraw_album(op,root,stage,dest,previous,archive,actor)
        else:
            # Absence of a complete installed manifest says nothing about
            # whether the rename ran. Establish that the stage never left.
            if ((d.get('manager_installed') and phase!='verified_no_change')
                    or phase in ('install_reserved','install_synced','registration')
                    or d.get('withdraw_evidence')):
                raise ValueError('Installation may have started. Inspect the publication before recovery.')
            publication.check_unmoved_stage(op,stage)

        if archive and publication.present(archive):
            if (publication.present(previous) or publication.present(dest)
                    or phase in ('restore_reserved','restore_synced')):
                raise ValueError('Cannot restore the previous album safely. Preserve all paths.')
            publication._verify_move(op,'archive',previous,archive,old)
            publication.install_directory(archive,previous,op=op,phase='restore',manifest=old)
        if old:
            if op.details.get('restore_evidence'):
                snapshot = publication._verify_move(op,'restore',archive,previous,old)
                restored = (root, previous, snapshot)
            else:
                if (withdraw or phase not in ('unmoved','archive_prepared','verified_no_change')
                        or not publication.check_directory(previous,old)
                        or not publication.prior_owned(pub,root,previous,old)):
                    raise ValueError('Previous album cannot be verified. Keep the operation for recovery.')
                if phase=='archive_prepared':
                    identity=publication._identity(previous.lstat())
                    if any(d['archive_evidence'][key]!=value for key,value in identity.items()):
                        raise ValueError('Previous album differs from the prepared archive move.')
                if phase=='verified_no_change' and not publication.check_directory(dest,d['manifest']):
                    raise ValueError('Previously verified album changed. Preserve the operation.')
        # A returned stage and a restored prior album must both still be
        # present. All other installation names must be genuinely absent.
        if op.details.get('restore_evidence'):
            if withdraw:
                publication._verify_move(op,'withdraw',dest,stage,d['manifest'])
            else:
                publication.check_unmoved_stage(op,stage)
        if ((not old or previous!=dest) and publication.present(dest)) or publication.present(reserved):
            raise ValueError('Unexpected album destination or archive. Preserve the operation for inspection.')
        _finish_abandon(op,actor,withdraw,restored=restored)


def abandon(op,config,actor,*,withdraw=False):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Enable media writes before recovery')
    if op.state not in ('pending','conflict'):
        raise ValueError('Operation is not pending or conflicting')
    d=op.details
    if d.get('kind') == 'review_withdrawal':
        raise ValueError('Inspect the Share withdrawal and retry its job to complete it safely.')
    if withdraw and not d.get('manifest'):
        raise ValueError('Only an installed publication can be rolled back here.')
    if d.get('withdraw_evidence') and not withdraw:
        raise ValueError('Resume the confirmed album rollback from publication inspection.')
    if d.get('manifest'):
        return abandon_album(op,retention.role_root(config,'share'),actor,withdraw)
    elif d.get('kind')=='track_upgrade':
        root=retention.role_root(config,d['role'])
        if str(root)!=d['root']:
            raise ValueError('Configured role changed')
        dest,old,stage,archive=upgrades.intent_paths(op,config)
        if upgrades.same(dest,op.expected_sha256):
            raise ValueError('New audio is already installed; retry its job to register it')
        with publication.destination_locks(dest,old,archive,stage):
            upgrades.require_cancellable(op,dest,old,stage,archive)
            if dest!=old and os.path.lexists(dest):
                raise ValueError('Replacement path occupied. Preserve both versions.')
            if os.path.lexists(archive) or d.get('file_restore'):
                if os.path.lexists(archive) and not upgrades.archive_matches(op, archive):
                    raise ValueError('Previous audio archive changed')
                if os.path.lexists(old) and not d.get('file_restore'):
                    # An interrupted archival hardlink left the original
                    # intact. Retire only the proven redundant private link.
                    record=d.get('file_archive')
                    if (not record or record.get('signature')!=upgrades.portable_signature(old.lstat())
                            or not os.path.samestat(old.lstat(),archive.lstat())
                            or not upgrades.same(old,d['old_sha'])):
                        raise ValueError('Original path occupied without proof of an interrupted archive')
                    publication._record_move(op,install_phase='restore_prepared',file_restore={'source':str(archive),'destination':str(old),
                        'signature':record['signature'],'sha256':d['old_sha']})
                upgrades.move_file(op,archive,old,d['old_sha'],'restore')
            if not upgrades.same(old,d['old_sha']):
                raise ValueError('Previous audio cannot be verified')
            # Keep staged bytes even on cancellation: they may be the only copy.
            return _finish_abandon(op,actor,withdraw)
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
    _finish_abandon(op,actor,withdraw)


def _restore_observations(op, pub, root, previous, snapshot):
    """Refresh existing managed observations only across two proven moves."""
    from .association_guard import fence
    from .discovery import path_key, portable_signature, signature
    from .models import Location
    archive = publication.move_arrival(op, 'archive')
    restore = publication.move_arrival(op, 'restore')
    if not archive or not restore:
        return
    manifest = op.details['old_manifest']
    if (archive['receipt'] != restore['departure'] or restore['receipt'] != publication._receipt(snapshot)
            or pub.details.get('manifest') != manifest or pub.details.get('directory') != str(previous)):
        raise ValueError('Restored publication history changed. Preserve the operation.')
    fence()
    for item in manifest:
        name = item['name']
        if not item.get('track') or archive['departure']['files'][name] == restore['receipt']['files'][name]:
            continue
        relative = str((previous / name).relative_to(root))
        info = snapshot[2][name]
        row = Location.objects.select_for_update(of=('self',)).filter(
            role='share', root=str(root), relative_path=relative, path_key=path_key('share', root, relative),
            present=True, managed=True, track_id=item['track'], track__edition_id=pub.edition_id,
            asset__sha256=item['sha256'], portable_signature=archive['departure']['files'][name]).first()
        if not row:
            raise ValueError('Managed location changed before restoration. Preserve the operation.')
        row.signature, row.portable_signature = signature(info), portable_signature(info)
        row.generation += 1
        row.save(update_fields=['signature','portable_signature','generation','updated_at'])
    publication._require_snapshot(previous, snapshot)


def _finish_abandon(op,actor,withdraw,*,restored=None):
    d=op.details
    # Removing an open intent also invalidates retries when the owning
    # job is already cancelled and its state will stay unchanged.
    with retention.recovery_guard(op.job):
        job=op.job
        row=FileOperation.objects.select_for_update().get(pk=op.pk)
        # Journal writes during recovery can advance updated_at and add
        # evidence. Require exactly the resulting in-memory journal.
        if (row.state!=op.state or row.job_id!=op.job_id or row.resource_key!=op.resource_key
                or row.source!=op.source or row.destination!=op.destination
                or row.expected_sha256!=op.expected_sha256 or row.details!=op.details or row.updated_at!=op.updated_at):
            raise ValueError('Operation state changed')
        if d.get('kind')=='track_upgrade' and 'file_restore_arrival' in d:
            upgrades.refresh_restored_location(op)
        if d.get('manifest'):
            pub=Publication.objects.select_for_update().filter(edition_id=d['edition'],profile_id=d['profile']).first()
            stages = list(MaintenanceEvent.objects.select_for_update().filter(kind='publication_stage',
                state='recorded',details__manifest=d['manifest'],details__stage=d['stage'],details__job=str(op.job_id))[:2])
            if not pub or len(stages) != 1:
                raise ValueError('Publication stage history changed. Preserve the operation.')
            stage = stages[0]
            if restored:
                _restore_observations(op, pub, *restored)
            if withdraw and (arrival := publication.move_arrival(op, 'withdraw')):
                # Preserve the original receipt. Cleanup follows the two linked moves.
                snapshot = publication._album_snapshot(Path(d['stage']))
                publication._require_stage(op, snapshot, phase='withdraw')
                stage.details['stage_return'] = {'operation': str(op.pk), 'binding': arrival['binding']}
            stage.state = 'abandoned'
            stage.save(update_fields=['state','details','updated_at'])
            publication.state(pub,'conflict',error='Installation cancelled by administrator; existing files preserved')
        row.state='cancelled';row.save(update_fields=['state','updated_at'])
        if job.state in ('queued','failed','blocked'):
            if job.state=='queued':
                from .models import Attempt
                job.finished_at=Attempt.objects.filter(job=job,number=job.attempts).values_list('finished_at',flat=True).first()
            job.state='failed';job.error='File intent cancelled by administrator; review or retry'
            job.save(update_fields=['state','finished_at','error'])
        if job.edition_id:
            Edition.objects.filter(pk=job.edition_id).update(publication_dirty=job.kind=='metadata_update')
        Event.objects.create(job=job,kind='operation_cancelled',message='Managed intent cancelled; previous and unknown bytes preserved',data={'operation':str(op.pk),'actor':actor,'returned_to_stage':withdraw})
