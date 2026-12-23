"""Staff-confirmed page-sized cleanup of recorded recovery items.

Selection is read-only until confirmation. The existing maintenance
supervisor runs the confirmed batch while processing is paused, preserving
per-item outcomes even if a browser disconnects. No direct paths from POST.
"""
import hashlib
import json
import logging
import uuid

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


def candidates(kind):
    if kind=='hold':
        return Location.objects.filter(role='hold',present=True,review__state='resolved').exclude(
            review__state__in=['pending','preparing','approved','retrying']).distinct()
    if kind=='archive':
        return FileOperation.objects.filter(state='done').filter(Q(details__kind='track_upgrade')|(
            Q(details__old_manifest__isnull=False,details__archive__isnull=False)&
            ~Q(details__old_manifest=None)&~Q(details__archive=None))).filter(
                Q(details__archive_cleaned__isnull=True)|Q(details__archive_cleaned=False))
    if kind=='stage':
        return MaintenanceEvent.objects.filter(kind='publication_stage',state__in=['staging','abandoned'])
    if kind=='metadata':
        return MaintenanceEvent.objects.filter(kind='metadata_stage',state__in=['recorded','abandoned'],
            details__source_asset__isnull=False).filter(Q(details__sha256__isnull=False)|Q(state='abandoned'))
    raise ValueError('Unknown cleanup category')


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
            detail.extend([row.destination,row.expected_sha256])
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


def apply(kind,row,config,actor):
    if kind=='hold':return cleanup.remove_hold(row,config,actor)
    if kind=='archive':return cleanup.remove_archive(row,config,actor)
    if kind=='stage':return cleanup.remove_stage(row,config,actor)
    if kind=='metadata':return cleanup.remove_metadata_stage(row,config,actor)
    raise ValueError('Unknown cleanup category')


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
                try:
                    current=candidates(d['category']).filter(pk=entry['id']).first()
                    if current is None or item(d['category'],current)!=entry:
                        raise ValueError('Recorded item changed or is no longer eligible.')
                    apply(d['category'],current,config,d['actor'])
                except (ValueError,OSError,KeyError,TypeError,ValidationError,ObjectDoesNotExist) as exc:
                    result={**entry,'status':'retained','message':diagnostic(exc) or 'Safety check did not complete.'}
                except Exception as exc:
                    # No third-party exception payloads or file paths in logs.
                    log.error('Recovery cleanup item failed (%s)',type(exc).__name__)
                    result={**entry,'status':'retained','message':'Unexpected cleanup error; review before trying again.'}
                else:result={**entry,'status':'released','message':'Recorded recovery item released.'}
                results.append(result)
                row.details={**d,'results':results}
                row.save(update_fields=['details','updated_at'])
            released=sum(v['status']=='released' for v in results)
            row.state=('interrupted' if len(results)!=len(d['items']) else
                       'succeeded' if released==len(results) else 'partial' if released else 'failed')
            row.details={**d,'results':results,'released':released,'retained':len(results)-released}
            row.save(update_fields=['state','details','updated_at'])
        except Exception:
            # The item cleanup journals remain authoritative if progress
            # recording itself fails. Never silently replay deletions.
            MaintenanceEvent.objects.filter(pk=row.pk,state='running').update(state='interrupted')
            raise
