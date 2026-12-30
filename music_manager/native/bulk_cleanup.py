"""Staff-confirmed page-sized cleanup of recorded recovery items.

Selection is read-only until confirmation. The existing maintenance
supervisor runs the confirmed batch while processing is paused, preserving
per-item outcomes even if a browser disconnects. No direct paths from POST.
"""
import hashlib
import json
import logging
import stat
import uuid
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import cleanup, retention
from .configuration import effective
from .logfiles import diagnostic
from .models import Control, FileOperation, Job, Location, MaintenanceEvent

SALT='native.recovery.bulk.v1'
LIMIT=50
LABELS={
    'hold':'Resolved review holds',
    'archive':'Managed recovery copies',
    'stage':'Abandoned publication staging',
    'metadata':'Metadata staging',
}
log=logging.getLogger(__name__)


def candidates(kind, *, include_protected=False):
    if kind=='hold':
        return Location.objects.filter(role='hold',present=True,review__state='resolved').exclude(
            review__state__in=['pending','preparing','approved','retrying','dismissed']).distinct()
    if kind=='archive':
        # A planned archive path is present even for a byte-identical
        # publication. Only completed forward moves can be offered.
        track = Q(details__kind='track_upgrade', details__install_phase='install_synced',
                  details__file_archive__signature__isnull=False,
                  details__file_install__signature__isnull=False, details__file_restore__isnull=True)
        album = Q(details__install_phase='registration', details__manager_installed=True,
                  details__old_manifest__isnull=False, details__archive__isnull=False,
                  details__archive_evidence__inode__isnull=False, details__install_evidence__inode__isnull=False,
                  details__restore_evidence__isnull=True, details__withdraw_evidence__isnull=True)
        track &= Q(details__file_move_version__isnull=True) | Q(details__file_move_version=1)
        album &= Q(details__album_move_version__isnull=True) | Q(details__album_move_version=1)
        from django.db.models import Exists, OuterRef, Subquery, Value, TextField
        from django.db.models.functions import Concat
        from django.db.models.fields.json import KeyTextTransform
        from .models import Publication
        # Only offer a Share archive with a matching managed successor in
        # the catalog. Disk identity, content and quality are checked at execution.
        installation = FileOperation.objects.filter(
            job__edition_id=OuterRef('edition_id'), job__kind='publish', state='done',
            details__manager_installed=True, destination=OuterRef('installed_path'),
            details__manifest=OuterRef('details__manifest')).annotate(
                installed_profile=KeyTextTransform('profile','details')).filter(
                    installed_profile=OuterRef('profile_id'))
        registered = Location.objects.filter(role='share', managed=True, present=True, asset__isnull=False,
            track__edition_id=OuterRef('edition_id')).alias(
                absolute_path=Concat('root',Value('/'),'relative_path',output_field=TextField())).filter(
                    absolute_path__startswith=Concat(OuterRef('installed_path'),Value('/'),output_field=TextField()))
        successor = Publication.objects.filter(edition_id=OuterRef('job__edition_id'),
            profile_id=OuterRef('recorded_profile'), state='published',
            details__manifest__0__isnull=False).annotate(
                installed_path=KeyTextTransform('directory','details')).filter(Exists(installation),Exists(registered))
        rows = FileOperation.objects.filter(state='done').filter(track | album).filter(
            Q(details__archive_cleaned__isnull=True) | Q(details__archive_cleaned=False)).annotate(
                recorded_profile=KeyTextTransform('profile','details'),
                successor_revision=Subquery(successor.values('updated_at')[:1]))
        return rows if include_protected else rows.filter(track | Q(successor_revision__isnull=False))
    if kind in ('stage', 'metadata'):
        return stage_candidates(kind)
    raise ValueError('Unknown cleanup category')


def stage_candidates(kind):
    """Project required receipts and detached jobs. Execution still proves the actual bytes."""
    from django.db.models import Case, When, UUIDField, Exists, OuterRef, Value, TextField
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Cast, Coalesce, Concat

    # Do not cast unchecked historical JSON or cast the indexed Job primary key.
    uuid_pattern = r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    job_key = Case(When(details__job__regex=uuid_pattern,
                        then=Cast(KeyTextTransform('job', 'details'), UUIDField())))
    jobs = Job.objects.filter(pk=OuterRef('stage_job'))
    intents = FileOperation.objects.filter(state__in=['pending', 'conflict'])
    stages = MaintenanceEvent.objects.alias(stage_job=job_key)
    if kind == 'stage':
        rows = stages.filter(kind='publication_stage', state__in=['staging','abandoned'],
            details__stage__isnull=False, details__manifest__isnull=False,
            details__stage_receipt__parent__gt=0, details__stage_receipt__inode__gt=0,
            details__stage_receipt__files__isnull=False).alias(stage_path=KeyTextTransform('stage','details'))
        active = intents.filter(Q(source=OuterRef('stage_path')) | Q(destination=OuterRef('stage_path'))
                                | Q(details__stage=OuterRef('details__stage')))
        return rows.filter(Exists(jobs.filter(kind='publish').exclude(state__in=['running','queued'])), ~Exists(active))

    rows = stages.filter(kind='metadata_stage', details__source_asset__regex=uuid_pattern,
        details__track__regex=uuid_pattern, details__role__in=['pre-share', 'jellyfin'],
        details__relative__startswith='.mm-metadata-', details__root__isnull=False,
        details__stage_parent__gt=0, details__stage_signature__regex='^[0-9a-f]{64}$').alias(
            stage_path=Concat(Coalesce(KeyTextTransform('workspace','details'), KeyTextTransform('root','details')),
                              Value('/'), KeyTextTransform('relative','details'), output_field=TextField()))
    active = intents.alias(staged_path=KeyTextTransform('staged','details')).filter(Q(job_id=OuterRef('stage_job')) | Q(source=OuterRef('stage_path'))
                            | Q(destination=OuterRef('stage_path'))
                            | Q(staged_path=OuterRef('stage_path')))
    referenced = jobs.filter(Q(result__metadata_copy__relative=OuterRef('details__relative'))
        | Q(**{'result__metadata_copies__pre-share__relative':OuterRef('details__relative')})
        | Q(result__metadata_copies__jellyfin__relative=OuterRef('details__relative')))
    terminal = jobs.filter(state__in=['succeeded','cancelled','superseded'])
    matching = jobs.filter(result__asset_id=OuterRef('details__source_asset'),
                           result__track_id=OuterRef('details__track'))
    verified = Q(state__in=['recorded','abandoned'], details__sha256__regex='^[0-9a-f]{64}$',
                 details__asset__regex=uuid_pattern) & Exists(terminal)
    abandoned = Q(state='abandoned') & Exists(matching.filter(kind='raw',state='succeeded'))
    interrupted = Q(state='staging') & Exists(matching.filter(kind__in=['raw','metadata_update'],
        state__in=['succeeded','cancelled','superseded','failed','blocked']))
    original = (Q(details__sha256__isnull=True, details__asset__isnull=True)
                & ~Exists(referenced) & (abandoned | interrupted))
    return rows.filter(verified | original, ~Exists(active))


def ids_for(kind,values):
    if kind not in LABELS:raise ValueError('Unknown cleanup category')
    ids=[uuid.UUID(v) if kind in ('hold','archive') else int(v) for v in values]
    if not 1<=len(ids)<=LIMIT or len(set(ids))!=len(ids):
        raise ValueError('Select distinct items from one page.')
    return ids


def item(kind,row):
    """Stable record snapshot, not filesystem verification or removal permission."""
    if kind=='hold':
        detail=[row.root,row.relative_path,str(row.asset_id),row.signature,row.generation,row.present]
        label=str(row.root)+'/'+row.relative_path
    else:
        detail=[row.state,row.details]
        if kind=='archive':
            detail.extend([row.destination,row.expected_sha256,getattr(row,'successor_revision',None)])
            label=row.details.get('archived') or row.details.get('archive') or row.destination
        elif kind=='stage':label=row.details['stage']
        else:
            d=row.details
            label=(d.get('workspace') or d['root'])+'/'+d['relative']
    version=hashlib.sha256(json.dumps(detail,sort_keys=True,default=str).encode()).hexdigest()
    return {'id':str(row.pk),'version':version,'path':label}


def selected(kind,ids):
    rows=list(candidates(kind).filter(pk__in=ids).order_by('pk'))
    if len(rows)!=len(ids):raise ValueError('A selected item is no longer eligible. Select the items again.')
    return [item(kind,r) for r in rows]


def require_gate(control,current=None):
    if not control.paused or Job.objects.filter(state='running').exists():
        raise ValueError('Pause and drain processing before cleanup.')
    if FileOperation.objects.filter(state__in=['pending','conflict']).exists():
        raise ValueError('Resolve pending or conflicting file operations before cleanup.')
    if MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(
            kind='permanent_reconcile').exclude(pk=current).exists():
        raise ValueError('Another maintenance operation is active.')
    if not effective()['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media writes are disabled.')


@login_required
@require_POST
def review(request):
    if not request.user.is_staff:return HttpResponseForbidden()
    token=request.POST.get('selection','')
    salt=SALT+'-'+str(request.user.pk)
    kind=request.POST.get('kind','')
    try:
        if not token:
            ids=ids_for(kind,request.POST.getlist('item'))
            entries=selected(kind,ids)
            token=signing.dumps({'kind':kind,'items':entries},salt=salt,compress=True)
            return render(request,'native/recovery_cleanup_confirm.html',{
                'section':'system','label':LABELS[kind],'items':entries,'selection':token})
        preview=signing.loads(token,salt=salt,max_age=900)
        kind=preview['kind']
        entries=preview['items']
        ids=ids_for(kind,[v['id'] for v in entries])
        # Confirm exact records again, not a query that may select new rows.
        with retention.resource_lock('native-discovery-settings'),transaction.atomic():
            control=Control.objects.select_for_update().get(pk=1)
            require_gate(control)
            if selected(kind,ids)!=entries:
                raise ValueError('A selected item changed. Review the current list again.')
            from .reviews import staff_current
            if not staff_current(request.user):
                return HttpResponseForbidden('Administrator access or restore status changed.')
            signing.loads(token,salt=salt,max_age=900)
            row=MaintenanceEvent.objects.create(kind='recovery_cleanup',state='queued',details={
                'batch':True,'category':kind,'label':LABELS[kind],'actor':request.user.pk,
                'items':entries,'results':[]})
    except signing.BadSignature:
        return render(request,'native/recovery_cleanup_confirm.html',{
            'section':'system','error':'Selection expired or invalid. Return to System.'},status=409)
    except (ValueError,TypeError,KeyError,IndexError,ValidationError) as exc:
        return render(request,'native/recovery_cleanup_confirm.html',{
            'section':'system','error':diagnostic(exc) or 'Selection expired or invalid. Return to System.'},status=409)
    return redirect(reverse('system') + '?tab=cleanup#cleanup-batches')


def latest():
    return MaintenanceEvent.objects.filter(kind='recovery_cleanup',details__batch=True).order_by('-pk').first()


def apply(kind,row,config,actor,*,before_remove=None):
    if kind=='hold':return cleanup.remove_hold(row,config,actor,before_remove=before_remove)
    if kind=='archive':return cleanup.remove_archive(row,config,actor,before_remove=before_remove)
    if kind=='stage':return cleanup.remove_stage(row,config,actor,before_remove=before_remove)
    if kind=='metadata':return cleanup.remove_metadata_stage(row,config,actor,before_remove=before_remove)
    raise ValueError('Unknown cleanup category')


def removal_error(entry,attempted,message):
    """Observe attempted names only. No retry, cleanup or ownership inference."""
    if not attempted:
        return {**entry,'status':'skipped','message':message}
    result={**entry,'status':'uncertain','message':message,'attempted':len(attempted)}
    target=Path(entry['path'])
    # The signed snapshot was reloaded and compared before the operation.
    # Never follow a replaced ancestor or inspect an unrelated path.
    if (not target.is_absolute() or '..' in target.parts or
            any(p!=target and p.parent!=target for p in attempted)):
        return result
    children={p.name for p in attempted if p.parent==target}
    folder=target if children else target.parent
    try:
        with retention.open_directory(folder) as fd:
            if children:
                missing=sum(retention.entry_info(fd,name) is None for name in children)
                if missing:result['status']='partial'
                result['observation']=f'Folder still present. {missing} of {len(children)} attempted file names were absent on recheck.'
            else:
                info=retention.entry_info(fd,target.name)
                if info is None:result['observation']='Target absent on recheck. Completion is unconfirmed.'
                elif stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                    result['observation']='Target present on recheck. Contents are unverified.'
    except (OSError,ValueError):
        result['observation']='The target could not be safely rechecked.'
    return result


def tick(stop):
    """Run one confirmed page in the existing reporting supervisor thread.

    The recovery maintenance gate blocks resume/path changes. File checks
    run outside DB transactions. One refusal does not delete another item
    or prevent its independent verification. Interrupted batches are never
    automatically replayed; cleanup records remain available for review.
    """
    row=MaintenanceEvent.objects.filter(kind='recovery_cleanup',state='queued',
                                       details__batch=True).order_by('pk').first()
    if row is None or stop.is_set():return
    with retention.resource_lock('native-discovery-settings'):
        with transaction.atomic():
            row=MaintenanceEvent.objects.select_for_update().get(pk=row.pk)
            if row.state!='queued':return
            control=Control.objects.select_for_update().get(pk=1)
            try:require_gate(control,row.pk)
            except ValueError as exc:
                row.state='failed';row.details={**row.details,'error':diagnostic(exc)}
                row.save(update_fields=['state','details','updated_at'])
                return
            row.state='running'
            row.save(update_fields=['state','updated_at'])
        try:
            d=row.details
            config=effective()
            results=[]
            for entry in d['items']:
                if stop.is_set():break
                attempted=[]
                # Persist the active item before any removal. If the worker or
                # DB fails before the outcome commits, keep it for inspection.
                row.details={**d,'results':results,'active_item':entry}
                row.save(update_fields=['details','updated_at'])
                try:
                    current=candidates(d['category']).filter(pk=entry['id']).first()
                    if current is None or item(d['category'],current)!=entry:
                        raise ValueError('Recorded item changed or is no longer eligible.')
                    apply(d['category'],current,config,d['actor'],before_remove=attempted.append)
                except (ValueError,OSError,KeyError,TypeError,ValidationError,ObjectDoesNotExist) as exc:
                    result=removal_error(entry,attempted,diagnostic(exc) or 'Safety check did not complete.')
                except Exception as exc:
                    # No third-party exception payloads or file paths in logs.
                    log.error('Recovery cleanup item failed (%s)',type(exc).__name__)
                    result=removal_error(entry,attempted,'Unexpected cleanup error. Review before trying again.')
                else:result={**entry,'status':'released','message':'Recorded recovery item released.'}
                results.append(result)
                row.details={**d,'results':results}
                row.save(update_fields=['details','updated_at'])
            counts={status:sum(v['status']==status for v in results)
                    for status in ('released','skipped','partial','uncertain')}
            row.state=('interrupted' if len(results)!=len(d['items']) else
                       'succeeded' if counts['released']==len(results) else
                       'partial' if counts['partial'] or counts['released'] else 'failed')
            row.details={**d,'results':results,**counts}
            row.save(update_fields=['state','details','updated_at'])
        except Exception:
            # The item cleanup journals remain authoritative if progress
            # recording itself fails. Never silently replay deletions.
            MaintenanceEvent.objects.filter(pk=row.pk,state='running').update(state='interrupted')
            raise
