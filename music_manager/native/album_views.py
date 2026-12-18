"""Paginated album completeness and publication management."""
from uuid import UUID
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.core import signing
from pathlib import Path
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery, CharField, Case, When, BooleanField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.http import Http404,HttpResponse, HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.http import require_POST
from .configuration import effective
from .models import Artwork,Control,Edition,Event,Job,Location,Profile,Publication,Track,FileOperation,MaintenanceEvent,Review
from . import publication,conversion,upgrades
from .pagination import page as keyset_page

@login_required
def albums(request):
    config=effective()
    qs=Edition.objects.select_related('album_artist','album').annotate(has_cover=Exists(Artwork.objects.filter(edition_id=OuterRef('pk'))))
    query=request.GET.get('q','').strip()
    if query:
        qs=qs.filter(Q(title__icontains=query)|Q(album_artist_credit__icontains=query))
    page=keyset_page(qs,request,('pk',))
    rows=list(page.object_list)
    counts={r['edition_id']:r for r in Track.objects.filter(edition_id__in=[e.pk for e in rows]).values('edition_id').annotate(total=Count('id',distinct=True),retained=Count('id',filter=Q(location__role='pre-share',location__root=config['PRE_SHARE_DIRECTORY_PATH'],location__present=True,location__asset__quality__lossless__album_eligible=True),distinct=True))}
    for edition in rows:
        edition.total=counts.get(edition.pk,{}).get('total',0)
        edition.retained=counts.get(edition.pk,{}).get('retained',0)
    page.object_list=rows
    return render(request,'native/albums.html',{'page':page,'query':query,'section':'albums'})

def linked_reviews(config):
    """Pending confirmed placements; holds outlive a replaced raw observation."""
    roots=Q()
    for role,setting in (('raw','RAW_FILES_DIRECTORY_PATH'),('pre-share','PRE_SHARE_DIRECTORY_PATH'),
                         ('jellyfin','JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'),('share','SHARE_DIRECTORY_PATH')):
        roots |= Q(job__location__role=role,job__location__root=config[setting])
    base=Review.objects.filter(state='pending',job__state='review',job__kind__in=['raw','adopt'])
    current=base.filter(job__location__present=True,job__generation=F('job__location__generation')).filter(roots)
    held=base.filter(held_location__role='hold',held_location__root=config['PRE_SHARE_DIRECTORY_PATH'],
        held_location__present=True).annotate(recorded_track=KeyTextTransform('track_id','job__result'))
    return current,held


def edition_tracks(edition,config):
    """Availability and explicitly linked source work, not guessed placements."""
    eligible=Location.objects.filter(track_id=OuterRef('pk'),role='pre-share',
        root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,asset__quality__lossless__album_eligible=True)
    jellyfin=Location.objects.filter(track_id=OuterRef('pk'),role='jellyfin',
        root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'],present=True,asset__isnull=False)
    roots=Q()
    for role,setting in (('raw','RAW_FILES_DIRECTORY_PATH'),('pre-share','PRE_SHARE_DIRECTORY_PATH'),
                         ('jellyfin','JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'),('share','SHARE_DIRECTORY_PATH')):
        roots |= Q(location__role=role,location__root=config[setting])
    jobs=Job.objects.filter(location__track_id=OuterRef('pk'),generation=F('location__generation'),
        location__present=True,kind__in=['raw','adopt']).filter(roots)
    current,held=linked_reviews(config)
    # Current source jobs use the indexed location/track relationship. A
    # pending held review's stored accepted track ID is independent of the
    # current raw path. Use an uncorrelated active-review membership set
    # instead of scanning all review history for every expected track.
    current_review=Exists(current.filter(job__location__track_id=OuterRef('pk')))
    held_tracks=held.order_by().values('recorded_track')
    blocked=jobs.filter(state='blocked').order_by('-updated_at','pk')
    failed=jobs.filter(state='failed').order_by('-updated_at','pk')
    processing=jobs.filter(state__in=['queued','running']).order_by('-updated_at','pk')
    return Track.objects.filter(edition=edition).alias(track_key=Cast('pk',output_field=CharField())).annotate(
        retained=Exists(eligible), jellyfin_copy=Exists(jellyfin),
        verified_source=Exists(eligible.filter(asset__quality__lossless__verified_genuine=True)),
        inconclusive_source=Exists(eligible.filter(asset__quality__lossless__verdict='INCONCLUSIVE',
                                                  asset__quality__lossless__scan_validated=True)),
        has_review=Case(When(current_review,then=True),
            When(track_key__in=Subquery(held_tracks),then=True),default=False,output_field=BooleanField()),
        blocked_id=Subquery(blocked.values('pk')[:1]),
        failed_id=Subquery(failed.values('pk')[:1]),
        processing_id=Subquery(processing.values('pk')[:1]),
    )


def page_sources(rows,config):
    """Show one source per visible placement without choosing among alternatives."""
    visible={row.pk:row for row in rows if row.retained}
    sources=Location.objects.filter(track_id__in=visible.keys(),role='pre-share',present=True,
        root=config['PRE_SHARE_DIRECTORY_PATH'],asset__quality__lossless__album_eligible=True
    ).select_related('asset').only('id','track_id','relative_path','asset__quality','asset__technical'
    ).order_by('track_id','asset_id','pk').distinct('track_id','asset_id')
    for loc in sources.iterator(chunk_size=100):
        if not upgrades.eligible_lossless(loc.asset):continue
        row=visible[loc.track_id]
        row.source_count=getattr(row,'source_count',0)+1
        if row.source_count==1 or str(loc.asset_id)==row.provenance.get('preferred_pre_share_asset'):
            row.source_example=loc
    for row in visible.values():
        if getattr(row,'source_count',0):
            loc=row.source_example
            row.source_preferred=str(loc.asset_id)==row.provenance.get('preferred_pre_share_asset')
            row.compatible_profiles=[pid for pid in conversion.PROFILES if conversion.catalog_plan(pid,loc)['action']!='INCOMPATIBLE']


def page_reviews(rows,config):
    """Choose the latest linked case per visible track without per-row queries."""
    if not rows:return {}
    ids=[row.pk for row in rows]
    current,held=linked_reviews(config)
    latest={}
    for field,qs in (('job__location__track_id',current.filter(job__location__track_id__in=ids)),
                     ('recorded_track',held.filter(recorded_track__in=[str(pk) for pk in ids]))):
        for item in qs.order_by('-created_at','pk').values('pk','reason','created_at',field).iterator(chunk_size=200):
            key=str(item[field])
            previous=latest.get(key)
            if previous is None or item['created_at']>previous['created_at'] or (item['created_at']==previous['created_at'] and item['pk']<previous['pk']):
                latest[key]=item
    return latest


@login_required
def detail(request,pk):
    edition=get_object_or_404(Edition.objects.select_related('album_artist','album'),pk=pk)
    config=effective()
    tracks=edition_tracks(edition,config)
    attention=Q(has_review=True)|Q(blocked_id__isnull=False)|Q(failed_id__isnull=False)
    blocked_or_failed=Q(blocked_id__isnull=False)|Q(failed_id__isnull=False)
    in_progress=Q(processing_id__isnull=False)
    no_linked_issue=Q(retained=False)&~(attention|in_progress)
    filters=[
        ('all','All tracks',Q()),('retained','Retained',Q(retained=True)),
        ('not_retained','Not retained',Q(retained=False)),('review','Needs review',Q(has_review=True)),
        ('blocked','Blocked / failed',blocked_or_failed),('processing','In progress',in_progress),
        ('missing','No lossless source — no linked job',no_linked_issue),
    ]
    aggregate=tracks.aggregate(total_count=Count('pk'),playable_count=Count('pk',filter=Q(jellyfin_copy=True)|Q(retained=True)),retained_count=Count('pk',filter=Q(retained=True)),
        verified_source_count=Count('pk',filter=Q(verified_source=True)),
        inconclusive_only_count=Count('pk',filter=Q(inconclusive_source=True,verified_source=False)),
        not_retained_count=Count('pk',filter=Q(retained=False)),review_count=Count('pk',filter=Q(has_review=True)),
        blocked_count=Count('pk',filter=blocked_or_failed),processing_count=Count('pk',filter=in_progress),
        missing_count=Count('pk',filter=no_linked_issue),attention_count=Count('pk',filter=attention))
    counts={key.removesuffix('_count'):value for key,value in aggregate.items()}
    selected=request.GET.get('status','all')
    if 'track' in request.GET:
        try:
            focus=UUID(request.GET['track'])
        except ValueError:
            raise Http404
        if not Track.objects.filter(pk=focus,edition=edition).exists():
            raise Http404
        selected='focus'
        counts['focus']=1
        filters.append(('focus','Selected track',Q(pk=focus)))
    if selected not in {key for key,_,_ in filters}:selected='all'
    tabs=[{'key':key,'label':label,'count':counts['total' if key=='all' else key],
           'selected':key==selected} for key,label,_ in filters]
    predicate=next(condition for key,_,condition in filters if key==selected)
    page=Paginator(tracks.filter(predicate).select_related('recording__artist').order_by('disc','position'),100).get_page(request.GET.get('page'))
    # Only retrieve the job/review details referenced on this page. Counts
    # above cover the entire edition and do not depend on pagination.
    rows=list(page.object_list)
    job_ids={job_id for row in rows for job_id in (row.blocked_id,row.failed_id,row.processing_id) if job_id}
    page_sources(rows,config)
    # A bounded visible-page projection. Only offer an unambiguous role source;
    # competing versions remain explicit choices in Audio catalog.
    ids=[row.pk for row in rows]
    candidates=Location.objects.filter(track_id__in=ids,present=True,asset__isnull=False).filter(
        Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'])|
        Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],asset__quality__lossless__album_eligible=True))
    grouped=candidates.values('track_id','role').annotate(count=Count('pk'),location=Subquery(
        candidates.filter(track_id=OuterRef('track_id'),role=OuterRef('role')).order_by('pk').values('pk')[:1]))
    by_role={(v['track_id'],v['role']):v for v in grouped}
    selections={}
    for row in rows:
        item=by_role.get((row.pk,'jellyfin')) or by_role.get((row.pk,'pre-share'))
        if item and item['count']==1:selections[row.pk]=item['location']
    playback=Location.objects.only('pk','generation','asset_id','relative_path','role').in_bulk(selections.values())
    for row in rows:row.playback=playback.get(selections.get(row.pk))

    review_details=page_reviews(rows,config)
    job_details=Job.objects.only('id','step','state').in_bulk(job_ids)
    for row in rows:
        row.pending_review=review_details.get(str(row.pk))
        row.blocked_job=job_details.get(row.blocked_id)
        row.failed_job=job_details.get(row.failed_id)
        row.processing_job=job_details.get(row.processing_id)
    page.object_list=rows
    percent=counts['retained']*100//counts['total'] if counts['total'] else 0
    publications=list(Publication.objects.filter(edition=edition).select_related('profile').order_by('profile_id'))
    relocation_preview={}
    naming_errors=[]
    if request.user.is_staff and config['MEDIA_WRITE_ENABLED'] and edition.local_state!='draft':
        from . import naming
        root=Path(config['SHARE_DIRECTORY_PATH'])
        rule=naming.policy(config,'share')
        for pub in publications:
            if not pub.profile.enabled or not pub.details.get('manifest') or not pub.details.get('directory'):continue
            try:
                old=pub.details['directory']
                new=str(root/publication.album_relative(edition,pub.profile_id,config))
                if old!=new:
                    change={'old':old,'new':new,'manifest':publication.manifest_hash(pub.details['manifest'])}
                    if rule['preset']=='custom':change['naming']=rule
                    relocation_preview[pub.profile_id]=change
            except ValueError as exc:naming_errors.append(str(exc))
    relocation_ticket=signing.dumps(relocation_preview,salt=f'native.share-layout.{request.user.pk}.{request.session.session_key}.{edition.pk}') if relocation_preview else ''
    return render(request,'native/album.html',{'edition':edition,'page':page,'counts':counts,
        'completion_percent':percent,'complete':bool(edition.local_state != 'draft' and counts['total'] and not counts['not_retained']),
        'status_tabs':tabs,'filter_key':'status','filter_value':selected,
        'automatic_publication':config['AUTOMATIC_ALBUM_COMPLETION'],
        'publications':publications,'relocation_preview':relocation_preview,'relocation_ticket':relocation_ticket,'naming_errors':naming_errors,
        'cover_record':Artwork.objects.filter(edition=edition).order_by('-pk').first(),
        'metadata_requests':MaintenanceEvent.objects.filter(kind='album_metadata_request',details__edition=str(edition.pk)).order_by('-pk')[:5],
        'enrichment_requests':MaintenanceEvent.objects.filter(kind='album_enrichment_request',details__edition=str(edition.pk)).order_by('-pk')[:5],
        'recent_jobs':Job.objects.filter(edition=edition,kind__in=['publish','metadata_update','enrich']).order_by('-created_at')[:10],
        'section':'albums','writes':config['MEDIA_WRITE_ENABLED']})

def preview_sources(edition,params):
    decisions={}
    tracks,selected,missing,conflicts,reasons=publication.source_map(edition,effective(),preview=True,decisions=decisions)
    missing=set(missing)
    conflicts=set(conflicts)
    enabled=list(Profile.objects.filter(enabled=True,name__in=conversion.PROFILES).order_by('name')
                 .values_list('name',flat=True))
    compare=params.get('compare','')
    if compare not in enabled:compare=''
    counts=dict.fromkeys(enabled,0)
    rows=[]
    for track in tracks:
        key=str(track.pk)
        loc=selected.get(track.pk)
        blocked={}
        if loc:
            for name in enabled:
                plan=conversion.catalog_plan(name,loc)
                if plan['action']=='INCOMPATIBLE':
                    counts[name]+=1
                    blocked[name]=conversion.explanation(plan)
        state='missing' if key in missing else 'conflict' if key in conflicts else 'selected'
        rows.append({'track':track,'state':state,'reason':reasons.get(key),'location':loc,'blocked':blocked,
                     **decisions.get(track.pk,{})})
    filters=[('all','All tracks',len(rows)),('conflict','Source conflicts',len(conflicts)),
             ('missing','Missing sources',len(missing))]
    filters.append(('multiple','Multiple eligible versions',sum(r.get('versions',0)>1 for r in rows)))
    filters.extend((name,name+' incompatible',count) for name,count in counts.items())
    focus=params.get('show','all')
    if focus in ('missing','conflict'):
        rows=[r for r in rows if r['state']==focus]
    elif focus=='multiple':
        rows=[r for r in rows if r.get('versions',0)>1]
    elif focus in counts:
        rows=[r for r in rows if focus in r['blocked']]
    else:
        focus='all'
    page=Paginator(rows,50).get_page(params.get('page'))
    for row in page.object_list:
        if row['location']:
            row['plans']=[(pid,conversion.explanation(conversion.catalog_plan(pid,row['location'])))
                          for pid in enabled if pid not in row['blocked']]
    warning=publication.compare_manifest(edition,compare,tracks,page) if compare else ''
    return {'filters':filters,'focus':focus,'total':len(tracks),'ready':len(selected),
            'compare':compare,'comparison_warning':warning,
            'complete':bool(edition.local_state != 'draft' and tracks and not reasons),'enabled':enabled,
            'page':page}


def recorded_sources(edition,params):
    # Use recorded membership only. Changes to current tracks or eligibility
    # cannot put a different track in a historical group.
    profile=params.get('profile','')
    job=None
    if 'job' in params:
        try:
            job_id=UUID(params['job'])
        except ValueError:
            raise Http404
        job=get_object_or_404(Job.objects.only('id','result'),pk=job_id,edition=edition,kind='publish')
        result=job.result
        check=result.get('profile_checks',{}).get(profile,{})
    else:
        result=get_object_or_404(Publication,edition=edition,profile_id=profile).details
        check=result.get('profile_check',{})
    group=None
    issues=result.get('source_issues',{})
    if 'group' in params:
        group=next((g for g in check.get('groups',[]) if g.get('blocked') and
                    g.get('group_id') and g['group_id']==params['group']),None)
        if not group:
            raise Http404('This source check has changed. Reopen the profile results.')
        ids=group['track_ids']
        conflicts=set()
    else:
        conflicts=set(result.get('conflicts',[]))
        ids=result.get('conflicts',[])+result.get('missing',[])
    page=Paginator(ids,50).get_page(params.get('page'))
    tracks={str(t.pk):t for t in Track.objects.filter(edition=edition,pk__in=page.object_list)
            .only('title','disc','position')}
    page.object_list=[{'track':tracks.get(key),'key':key,'reason':group['reason'] if group else issues.get(key),
                       'state':'incompatible' if group else 'conflict' if key in conflicts else 'missing'}
                      for key in page.object_list]
    return {'recorded':True,'job':job,'profile':profile,'group':group,'page':page}


@login_required
def source_report(request,pk):
    edition=get_object_or_404(Edition,pk=pk)
    params=request.GET.copy()
    if 'job' in params or 'profile' in params:
        context=recorded_sources(edition,params)
    else:
        context=preview_sources(edition,params)
    params.pop('page',None)
    return render(request,'native/source_report.html',{**context,'edition':edition,
                  'section':'albums','query':params.urlencode()})


@login_required
@require_POST
def request_publication(request,pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    config=effective()
    if not config['MEDIA_WRITE_ENABLED']:
        return HttpResponse('Media writes are disabled',status=409)
    relocating=request.POST.get('relocate')=='1'
    if relocating and getattr(request, 'confirmed_action', None)!='RELOCATE':
        return HttpResponse('Confirm the action to approve changed share album directories',status=400)
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        edition=get_object_or_404(Edition.objects.select_for_update(),pk=pk)
        if edition.local_state == 'draft':
            return HttpResponse('Confirm the local tracklist before publication',status=409)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
            return HttpResponse('Restore queued or running',status=409)
        if not control.adoption_scanned or control.adoption_error:
            return HttpResponse('Initial adoption must finish first',status=409)
        from .models import MetadataRequestItem
        if MetadataRequestItem.objects.filter(edition=edition,kind='edition',outcome='pending',request__state='running').exists():
            return HttpResponse('Finish or stop the active metadata request for this album first',status=409)
        if Job.objects.filter(edition=edition,kind='publish',state__in=['queued','running']).exists():
            return redirect('album',pk=pk)
        pending=FileOperation.objects.filter(job__edition=edition,job__kind__in=['publish','metadata_update'],state__in=['pending','conflict']).select_related('job').first()
        if pending:
            return redirect('job',pk=pending.job_id)
        relocation={}
        if relocating:
            from . import retention
            root=retention.role_root(config,'share')
            try:
                for pub in Publication.objects.filter(edition=edition,profile__enabled=True):
                    if not pub.details.get('manifest') or not pub.details.get('directory'):continue
                    old=publication.recorded_directory(root,pub.details['directory'],pub.profile_id)
                    new=root/publication.album_relative(edition,pub.profile_id,config)
                    if old!=new:
                        if issue:=publication.ownership_issue(pub,root,old,pub.details['manifest'],verify_legacy_bytes=False):
                            raise ValueError('Profile '+pub.profile_id+': '+issue+'; existing directory remains read-only')
                        relocation[pub.profile_id]={'old':str(old),'new':str(new),'manifest':publication.manifest_hash(pub.details['manifest'])}
                        from . import naming
                        rule=naming.policy(config,'share')
                        if rule['preset']=='custom':relocation[pub.profile_id]['naming']=rule
            except (ValueError,OSError) as exc:return HttpResponse(str(exc),status=409)
            if not relocation:return HttpResponse('No enabled published profiles have changed directories',status=409)
            try:
                reviewed=signing.loads(request.POST.get('relocation_ticket',''),
                    salt=f'native.share-layout.{request.user.pk}.{request.session.session_key}.{edition.pk}',max_age=900)
            except signing.BadSignature:
                return HttpResponse('Directory preview expired. Reopen the album and review the paths again.',status=409)
            if reviewed!=relocation:
                return HttpResponse('Naming, profile selection or publication manifest changed. Review the paths again.',status=409)
        job=Job.objects.create(kind='publish',edition=edition,step='publication_queued',result={'relocation':relocation})
        edition.publication_dirty=False;edition.save(update_fields=['publication_dirty'])
        Event.objects.create(job=job,kind='manual_publication',message='Publication relocation requested' if relocation else 'Publication requested',data={'actor':request.user.pk,'relocation':relocation})
    return redirect('job',pk=job.pk)

@login_required
def profiles(request):
    return render(request,'native/profiles.html',{'profiles':Profile.objects.order_by('name'),'section':'publication'})

@login_required
@require_POST
def change_profile(request,name):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        profile=get_object_or_404(Profile.objects.select_for_update(),pk=name)
        profile.enabled=request.POST.get('enabled')=='true'
        profile.save(update_fields=['enabled'])
        if profile.enabled:
            Edition.objects.filter(publication_dirty=False).update(publication_dirty=True)
        Event.objects.create(kind='profile_setting',message='Publication profile changed',data={'profile':name,'enabled':profile.enabled,'actor':request.user.pk})
    return redirect('profiles')

@login_required
@require_POST
def reconcile(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return HttpResponse('Restore queued or running',status=409)
        if MaintenanceEvent.objects.filter(kind='source_check',state__in=['queued','running']).exists():
            return HttpResponse('Wait for the individual file check to finish',status=409)
        if not control.paused or Job.objects.filter(state='running').exists():
            return HttpResponse('Pause processing and wait for active jobs to finish before reconciling',status=409)
        control.adoption_scanned=False;control.adoption_error=''
        control.save(update_fields=['adoption_scanned','adoption_error','updated_at'])
        Event.objects.create(kind='reconcile_requested',message='Permanent library scan requested',data={'actor':request.user.pk})
    return redirect('dashboard')

@login_required
@require_POST
def edit_album(request,pk):
    """Database-only manual corrections; do not rename adopted directories."""
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .models import Artist
    from . import retention,identity,matching
    edition=get_object_or_404(Edition,pk=pk)
    title=request.POST.get('title','').strip()
    credit=request.POST.get('album_artist','').strip()
    date=request.POST.get('date','').strip()
    import re,datetime
    try:
        if edition.local_state and not date:pass
        elif not re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?',date):raise ValueError()
        if date:datetime.date.fromisoformat(date+'-01-01' if len(date)==4 else date+'-01' if len(date)==7 else date)
    except ValueError:
        return HttpResponse('Enter a valid release date (YYYY, YYYY-MM or YYYY-MM-DD)',status=400)
    if not title or not credit or len(credit)>512:
        return HttpResponse('Album title and album artist are required',status=400)
    with retention.resource_lock('native-edition:'+str(edition.pk)),transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        from .metadata_requests import active
        if active().exists():return HttpResponse('Finish or stop active metadata requests before correcting catalog identity',status=409)
        identity.lock_key('native-catalog-identity')
        row=Edition.objects.select_for_update().get(pk=pk)
        if FileOperation.objects.filter(job__edition=row,state__in=['pending','conflict']).exists() or FileOperation.objects.filter(job__location__track__edition=row,state__in=['pending','conflict']).exists():
            return HttpResponse('Finish pending operations before editing the album',status=409)
        # Reuse an exact existing name only when unambiguous; otherwise create a
        # distinct internal artist for the explicit owner-supplied credit.
        names=list(Artist.objects.filter(name=credit,merged_into__isnull=True)[:2])
        artist=names[0] if len(names)==1 else Artist.objects.create(name=credit,normalized_name=matching.normalize(credit)[:512],provenance={'source':'manual'})
        previous={'title':row.title,'album_artist':row.album_artist_credit,'date':row.date}
        row.title=title;row.album_artist=artist;row.album_artist_credit=credit;row.date=date
        row.manual_fields=sorted(set(row.manual_fields)|{'title','album_artist','date'})
        row.provenance={**row.provenance,'last_manual_edit_by':request.user.pk}
        row.publication_dirty=True
        row.save(update_fields=['title','album_artist','album_artist_credit','date','manual_fields','provenance','publication_dirty'])
        Event.objects.create(kind='album_edit',message='Album title and album artist corrected',data={'edition':str(row.pk),'previous':previous,'current':{'title':title,'album_artist':credit,'date':date},'actor':request.user.pk})
    return redirect('album',pk=pk)

@login_required
@require_POST
def update_album_metadata(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='UPDATE ALBUM':return HttpResponse('Confirm the action to confirm',status=400)
    get_object_or_404(Edition,pk=pk)
    from .metadata_requests import create
    try:record=create('edition',pk,'apply',False,False,request.user.pk,effective())
    except ValueError as exc:return HttpResponse(str(exc),status=409)
    return redirect('metadata-request',pk=record.pk)


@login_required
@require_POST
def enrich_track(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    get_object_or_404(Track,pk=pk)
    from .metadata_requests import create
    try:record=create('track',pk,'enrich',False,False,request.user.pk,effective())
    except ValueError as exc:return HttpResponse(str(exc),status=409)
    return redirect('metadata-request',pk=record.pk)


@login_required
@require_POST
def enrich_album(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    get_object_or_404(Edition,pk=pk)
    from .metadata_requests import create
    try:record=create('edition',pk,'enrich',False,False,request.user.pk,effective())
    except ValueError as exc:return HttpResponse(str(exc),status=409)
    return redirect('metadata-request',pk=record.pk)
