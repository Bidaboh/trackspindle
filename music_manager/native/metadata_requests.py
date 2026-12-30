"""Explicit bounded metadata requests over the ordinary persistent job queue.

One dispatcher request at a time; tracks, exact current byte groups and
edition markers are durable. Only Job workers perform provider or file work.
No catalog-wide snapshot, provider calls or media I/O inside these transactions.
"""
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from . import enrichment, metadata_update, restore_dispatch
from .models import (Artist, Control, Edition, Event, FileOperation, Job, Location,
                     MaintenanceEvent, MetadataFact, MetadataRequest, MetadataRequestItem,
                     MetadataRequestTask, Publication, Track)

ACTIVE=('queued','running')
MODES=('enrich','apply','enrich_apply')
WINDOW=100
PAGE=25


def roots(config):
    return {k:config[k] for k in ('PRE_SHARE_DIRECTORY_PATH','JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH','SHARE_DIRECTORY_PATH')}


def active():
    return MetadataRequest.objects.filter(state__in=ACTIVE)


def subject(scope,pk=None):
    if scope=='library' and pk is None:return None
    model={'track':Track,'edition':Edition,'artist':Artist}.get(scope)
    if not model or pk is None:raise ValueError('Select a recognized metadata scope')
    row=model.objects.get(pk=pk)
    if scope=='artist' and row.merged_into_id:raise ValueError('Choose the current canonical artist')
    return row


@transaction.atomic
def create(scope,pk,mode,refresh_share,restart_failed,actor,config, *, report_created=False):
    Control.objects.select_for_update().get(pk=1)
    if not restore_dispatch.staff_allowed(actor, config, reconciled=True):
        raise ValueError('Staff access, settings or restore status changed. Reopen the request after inventory finishes.')
    if mode not in MODES:raise ValueError('Choose a metadata action')
    if mode!='enrich' and not config['MEDIA_WRITE_ENABLED']:raise ValueError('Media writes are disabled')
    refresh_share=bool(refresh_share and mode!='enrich')
    restart_failed=bool(restart_failed and mode!='enrich')
    row=subject(scope,pk)
    params={scope:row} if row else {}
    # An identical outstanding request is not queued twice.
    existing=active().filter(scope=scope,mode=mode,refresh_share=refresh_share,restart_failed=restart_failed,**params).order_by('created_at').first()
    if existing:return (existing, False) if report_created else existing
    details={'roots':roots(config)}
    if scope=='artist':
        try:details['artist_mbid']=enrichment.unique_id('artist',row.pk)
        except ValueError:pass
    request=MetadataRequest.objects.create(scope=scope,mode=mode,refresh_share=bool(refresh_share and mode!='enrich'),
        restart_failed=bool(restart_failed and mode!='enrich'),actor=actor,details=details,**params)
    Event.objects.create(kind='metadata_request',message='Explicit metadata request queued',data={'request':str(request.pk),'scope':scope,'mode':mode,'actor':actor})
    return (request, True) if report_created else request


def eligible_tracks(req,config):
    if req.scope=='track':return Track.objects.filter(pk=req.track_id)
    managed=metadata_update.managed(config).filter(track_id=OuterRef('pk'),stable_since__lte=req.created_at)
    qs=Track.objects.filter(Exists(managed))
    if req.scope=='edition':return qs.filter(edition_id=req.edition_id)
    if req.scope=='artist':
        predicate=Q(recording__artist_id=req.artist_id)|Q(edition__album_artist_id=req.artist_id)
        mid=req.details.get('artist_mbid')
        if mid:
            # Current selected ordered credits, not arbitrary historical
            # contributor links or names. Respect manual core corrections.
            # A withheld placement credit still supersedes the recording credit.
            selected=MetadataFact.objects.filter(field='artist_credit',selected=True)
            credits=selected.filter(rights='allowed',values__contains=[{'artist_id':mid}])
            qs=qs.annotate(has_track_credit=Exists(selected.filter(track_id=OuterRef('pk'))),
                           track_credit=Exists(credits.filter(track_id=OuterRef('pk'))),
                           recording_credit=Exists(credits.filter(recording_id=OuterRef('recording_id'))),
                           edition_credit=Exists(credits.filter(edition_id=OuterRef('edition_id'))))
            predicate|=((Q(track_credit=True)|Q(recording_credit=True,has_track_credit=False))
                        &~Q(manual_fields__contains=['artist'])&~Q(recording__manual_fields__contains=['artist']))
            predicate|=Q(edition_credit=True)&~Q(edition__manual_fields__contains=['album_artist'])
        return qs.filter(predicate)
    return qs


def increment(req,key,n=1):
    req.counts={**req.counts,key:req.counts.get(key,0)+n}


def finish_item(req,item,outcome,message=''):
    if item.outcome!='pending':return
    item.phase='done';item.outcome=outcome;item.finished_at=timezone.now()
    if message:item.details={**item.details,'message':message}
    item.save(update_fields=['phase','outcome','finished_at','details','updated_at'])
    increment(req,item.kind+'_'+outcome)
    req.save(update_fields=['counts','updated_at'])


def attach(task,job):
    # Lock the child across outcome capture, so its terminal transition
    # cannot race registration of the request membership.
    job=Job.objects.select_for_update().get(pk=job.pk)
    task.job=job
    task.outcome='active' if job.state in ACTIVE else job.state
    if task.outcome!='active':
        task.finished_at=job.finished_at or timezone.now();task.message=job.step
    task.save(update_fields=['job','outcome','finished_at','message'])


def reject(task,message):
    task.outcome='skipped';task.message=message;task.finished_at=timezone.now()
    task.save(update_fields=['outcome','message','finished_at'])


def task_state(task):
    if task.outcome=='active' and task.job_id:
        # Normal terminal transitions snapshot outcomes in queue.finish_locked.
        # Also tolerate historical admin transitions outside that helper.
        state=Job.objects.values_list('state',flat=True).get(pk=task.job_id)
        if state not in ACTIVE:
            task.outcome=state;task.finished_at=timezone.now()
            MetadataRequestTask.objects.filter(pk=task.pk,outcome='active').update(outcome=state,finished_at=task.finished_at)
        task.refresh_from_db(fields=['outcome'])
    return task.outcome


@transaction.atomic
def expand(config):
    control=Control.objects.select_for_update().get(pk=1)
    if not control.adoption_scanned or control.adoption_error or MaintenanceEvent.objects.filter(kind='restore',state__in=ACTIVE).exists():return None
    # Previously persisted album expansion requests remain resumable history;
    # new requests never use the old global expansion barrier.
    if MaintenanceEvent.objects.filter(kind__in=['album_metadata_request','album_enrichment_request'],state__in=ACTIVE).exists():return None
    req=MetadataRequest.objects.select_for_update().filter(state='running').first()
    if req is None:
        req=MetadataRequest.objects.select_for_update().filter(state='queued').order_by('created_at','pk').first()
        if req is None:return None
        req.state='running';req.save(update_fields=['state','updated_at'])
    if req.details.get('dispatch_warning'):
        req.details={k:v for k,v in req.details.items() if k!='dispatch_warning'}
        req.save(update_fields=['details','updated_at'])
    if req.details.get('roots')!=roots(config):
        for item in req.items.filter(outcome='pending').iterator():
            item.tasks.filter(outcome='planned').update(outcome='skipped',message='Configured role paths changed',finished_at=timezone.now())
            finish_item(req,item,'failed','Configured role paths changed; submitted jobs remain in Queue')
        req.details={**req.details,'error':'Configured role paths changed; submit a fresh request'}
        req.state='failed';req.finished_at=timezone.now();req.save(update_fields=['details','state','finished_at','updated_at'])
        return None
    if req.mode!='enrich' and not config['MEDIA_WRITE_ENABLED']:
        # Do not dispatch new writes. Already queued jobs enforce the same switch.
        return None
    if req.scope=='artist' and req.mode!='apply':
        MetadataRequestItem.objects.get_or_create(request=req,kind='artist',defaults={'phase':'ready'})
    if req.expanded:return req.pk
    pending=req.items.filter(outcome='pending').count()
    room=min(PAGE,max(0,(WINDOW-pending)//2))
    if not room:return req.pk
    qs=eligible_tracks(req,config)
    if req.cursor_edition:
        qs=qs.filter(Q(edition_id__gt=req.cursor_edition)|Q(edition_id=req.cursor_edition,pk__gt=req.cursor_track))
    batch=list(qs.order_by('edition_id','pk').values_list('edition_id','pk')[:room])
    edition=req.cursor_edition
    for edition_id,track_id in batch:
        if edition!=edition_id:
            if edition:
                req.items.filter(kind='edition',edition_id=edition,phase='open',outcome='pending').update(phase='ready',updated_at=timezone.now())
            MetadataRequestItem.objects.get_or_create(request=req,kind='edition',edition_id=edition_id,defaults={'phase':'open'})
            edition=edition_id
        _,created=MetadataRequestItem.objects.get_or_create(request=req,kind='track',track_id=track_id,defaults={'edition_id':edition_id})
        if created:increment(req,'track_discovered')
        req.cursor_edition,req.cursor_track=edition_id,track_id
    if len(batch)<room:
        req.expanded=True
        if edition:req.items.filter(kind='edition',edition_id=edition,phase='open',outcome='pending').update(phase='ready',updated_at=timezone.now())
    req.save(update_fields=['counts','cursor_edition','cursor_track','expanded','updated_at'])
    return req.pk


def advance_artist(req,item):
    if item.phase=='ready':
        task,_=MetadataRequestTask.objects.get_or_create(item=item,kind='artist')
        try:
            enrichment.unique_id('artist',req.artist_id)
            attach(task,enrichment.enqueue_artist(req.artist_id,req.actor))
        except (ValueError,Artist.DoesNotExist):
            reject(task,'No unambiguous accepted artist mapping')
        item.phase='artist_wait';item.save(update_fields=['phase','updated_at'])
    else:
        task=item.tasks.get(kind='artist')
        state=task_state(task)
        if state!='active':
            finish_item(req,item,'succeeded' if state=='succeeded' else 'skipped' if state=='skipped' else 'failed',
                        '' if state=='succeeded' else 'Artist lookup did not complete; individual track lookups remain independent')


def plan_groups(req,item,config):
    qs=metadata_update.managed(config).filter(track_id=item.track_id,track__edition_id=item.edition_id)
    cursor=item.details.get('asset_cursor')
    if cursor:qs=qs.filter(asset_id__gt=cursor)
    assets=list(qs.order_by('asset_id').values_list('asset_id',flat=True).distinct()[:PAGE])
    for aid in assets:
        loc=qs.filter(asset_id=aid).order_by('pk').first()
        if loc:
            MetadataRequestTask.objects.get_or_create(item=item,kind='apply',asset_id=aid,
                defaults={'anchor':loc,'generation':loc.generation})
        else:item.details={**item.details,'lost_groups':item.details.get('lost_groups',0)+1}
        item.details={**item.details,'asset_cursor':str(aid)}
    if len(assets)<PAGE:
        if not item.tasks.filter(kind='apply').exists():
            return finish_item(req,item,'skipped','No current manager-installed permanent audio group')
        item.phase='apply_wait'
    item.save(update_fields=['details','phase','updated_at'])


def advance_apply(req,item,config):
    # At most one active group per track, in addition to the bounded active
    # track window. Group enumeration completed before changing any group.
    task=item.tasks.filter(kind='apply',outcome='active').order_by('pk').first()
    if task is not None and task_state(task)=='active':return
    task=item.tasks.filter(kind='apply',outcome='planned').order_by('pk').first()
    if task:
        loc=metadata_update.managed(config).filter(pk=task.anchor_id,track_id=item.track_id,track__edition_id=item.edition_id,
                                asset_id=task.asset_id,generation=task.generation).first()
        if not loc:
            reject(task,'Managed observation changed since group planning');return
        # An unrelated in-flight update can predate this request's enrichment
        # or settings. Wait for it, then request a fresh current group.
        outstanding=Job.objects.filter(kind='metadata_update',state__in=ACTIVE,
                     result__track_id=str(item.track_id),result__asset_id=str(task.asset_id))
        if outstanding.exists():return
        try:attach(task,metadata_update.enqueue(loc.pk, config, req.actor, restart=req.restart_failed,
                planned=(item.track_id, item.edition_id, task.asset_id, task.generation)))
        except (ValueError,Location.DoesNotExist):reject(task,'Update unavailable; resolve outstanding operations or changed observations')
        return
    tasks=item.tasks.filter(kind='apply')
    if tasks.filter(outcome__in=['planned','active']).exists():return
    unsuccessful=tasks.exclude(outcome='succeeded').exists() or item.details.get('lost_groups',0)
    success=tasks.filter(outcome='succeeded').exists()
    finish_item(req,item,'partial' if unsuccessful and success else 'failed' if unsuccessful else 'succeeded',
                'Some managed groups were not updated; see child outcomes' if unsuccessful else '')


def advance_track(req,item,config):
    if req.scope=='artist' and req.mode!='apply' and req.items.filter(kind='artist',outcome='pending').exists():return
    if not Track.objects.filter(pk=item.track_id,edition_id=item.edition_id).exists():
        return finish_item(req,item,'skipped','Track placement changed')
    if item.phase=='ready':
        if req.mode=='apply':
            item.phase='plan_apply';item.save(update_fields=['phase','updated_at']);return
        task,_=MetadataRequestTask.objects.get_or_create(item=item,kind='enrich')
        try:
            track=Track.objects.select_related('edition__album','recording').get(pk=item.track_id)
            enrichment.accepted(track)
            attach(task,enrichment.enqueue(track,req.actor))
        except (ValueError,Track.DoesNotExist):
            reject(task,'Missing or competing accepted MusicBrainz identities')
        item.phase='enrich_wait';item.save(update_fields=['phase','updated_at'])
    elif item.phase=='enrich_wait':
        state=task_state(item.tasks.get(kind='enrich'))
        if state=='active':return
        if state!='succeeded':
            return finish_item(req,item,'skipped' if state=='skipped' else 'failed','Enrichment did not succeed; no file application dispatched')
        if req.mode=='enrich':return finish_item(req,item,'succeeded')
        item.phase='plan_apply';item.save(update_fields=['phase','updated_at'])
    elif item.phase=='plan_apply':plan_groups(req,item,config)
    elif item.phase=='apply_wait':advance_apply(req,item,config)


def advance_edition(req,item,config):
    if item.phase=='open':return
    if item.phase=='share_wait':
        state=task_state(item.tasks.get(kind='share'))
        if state!='active':
            finish_item(req,item,'succeeded' if state=='succeeded' else 'failed','Share refresh did not finish successfully' if state!='succeeded' else '')
        return
    tracks=req.items.filter(kind='track',edition_id=item.edition_id)
    if tracks.filter(outcome='pending').exists():return
    if not req.refresh_share or req.mode=='enrich':
        return finish_item(req,item,'succeeded','Track processing complete; no explicit share refresh requested')
    if tracks.exclude(outcome='succeeded').exists():
        return finish_item(req,item,'skipped','Share refresh withheld because one or more selected tracks did not succeed')
    # Scope is existing recorded publications only. Worker revalidates ownership
    # and all source equivalence before any stage; no new profiles or relocation.
    profiles=list(Publication.objects.filter(edition_id=item.edition_id,profile__enabled=True,
        details__has_keys=['manifest','directory']).order_by('profile_id').values_list('profile_id',flat=True))
    if not profiles:return finish_item(req,item,'succeeded','No previously recorded enabled share profiles')
    if Job.objects.filter(edition_id=item.edition_id,kind__in=['publish','metadata_update'],state__in=ACTIVE).exists():return
    if FileOperation.objects.filter(job__edition_id=item.edition_id,state__in=['pending','conflict']).exists():
        return finish_item(req,item,'failed','Resolve pending file operations before refreshing share')
    task,_=MetadataRequestTask.objects.get_or_create(item=item,kind='share')
    job=Job.objects.create(kind='publish',edition_id=item.edition_id,priority=5,step='share_metadata_queued',
        result={'refresh_profiles':profiles,'metadata_request_id':str(req.pk)})
    Event.objects.create(job=job,kind='metadata_share_requested',message='Explicit refresh of existing managed share profiles',data={'request':str(req.pk),'actor':req.actor})
    attach(task,job)
    item.phase='share_wait';item.save(update_fields=['phase','updated_at'])


@transaction.atomic
def advance(pk,config):
    control=Control.objects.select_for_update().get(pk=1)
    if not control.adoption_scanned or control.adoption_error or MaintenanceEvent.objects.filter(kind='restore',state__in=ACTIVE).exists():return
    item=MetadataRequestItem.objects.select_for_update().get(pk=pk)
    req=MetadataRequest.objects.select_for_update().get(pk=item.request_id)
    if req.state!='running' or item.outcome!='pending' or req.details.get('roots')!=roots(config):return
    if req.mode!='enrich' and not config['MEDIA_WRITE_ENABLED']:return
    if item.kind=='artist':advance_artist(req,item)
    elif item.kind=='track':advance_track(req,item,config)
    elif item.kind=='edition':advance_edition(req,item,config)


@transaction.atomic
def complete(pk):
    Control.objects.select_for_update().get(pk=1)
    req=MetadataRequest.objects.select_for_update().get(pk=pk)
    if req.state!='running' or not req.expanded or req.items.filter(outcome='pending').exists():return
    req.state='partial' if any(v for k,v in req.counts.items() if k.endswith(('_failed','_partial','_skipped','_stopped'))) else 'succeeded'
    req.finished_at=timezone.now();req.save(update_fields=['state','finished_at','updated_at'])


def tick(config):
    pk=expand(config)
    if not pk:return
    # Each item uses a short independent transaction; worker claims and other
    # UI actions can interleave. No full-table request recount.
    ids=list(MetadataRequestItem.objects.filter(request_id=pk,outcome='pending').exclude(phase='open')
             .order_by('kind','pk').values_list('pk',flat=True)[:WINDOW])
    for item in ids:advance(item,config)
    complete(pk)


@transaction.atomic
def stop(pk,actor):
    Control.objects.select_for_update().get(pk=1)
    if not restore_dispatch.staff_allowed(actor):
        raise ValueError('Staff access or restore status changed. Reopen the metadata request.')
    req=MetadataRequest.objects.select_for_update().get(pk=pk,state__in=ACTIVE)
    # Stop only future dispatch. Existing ordinary queued/running jobs remain
    # explicitly visible/controllable in Queue; no forced mid-file cancellation.
    for item in req.items.filter(outcome='pending').iterator():
        item.tasks.filter(outcome='planned').update(outcome='skipped',message='Request dispatch stopped',finished_at=timezone.now())
        finish_item(req,item,'stopped','No further jobs dispatched; already submitted jobs remain in Queue')
    req.state='stopped';req.finished_at=timezone.now()
    req.save(update_fields=['state','finished_at','updated_at'])
    Event.objects.create(kind='metadata_request_stopped',message='Metadata request dispatch stopped',data={'request':str(pk),'actor':actor})
    return req
