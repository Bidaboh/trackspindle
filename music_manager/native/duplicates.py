"""Read-only competing-source directory and guarded, explicit single-track preference."""
from datetime import datetime, timezone as utc
from hashlib import sha256
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import connections, transaction
from django.db.models import Count, Exists, F, IntegerField, OuterRef, Q, Subquery, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Lower, NullIf
from django.http import HttpResponse, HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from .configuration import effective
from .library_browse import library_page, page_size
from .models import AudioAsset, Control, Edition, Event, Location, MaintenanceEvent, MetadataCopy, Track
from . import upgrades, retention, metadata, conversion, restore_dispatch
from .discovery import checked_path
from .identification_evidence import digest
from .preview import CheckedAudio, observation_current

SORTS = {'track': 'Track title', 'artist': 'Album artist', 'album': 'Edition title',
         'versions': 'Number of versions', 'id': 'Track ID'}
PREFERENCES = {'': 'Any preference state', 'none': 'No recorded preference',
    'available': 'Preference among cataloged versions', 'missing': 'Preference not among cataloged versions',
    'recorded': 'Any recorded preference'}
CONFIRM_SALT = 'native-duplicate-preference'


def eligible(config):
    from .placement_proof import uncontested
    return uncontested(Location.objects.filter(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,
        asset__quality__lossless__album_eligible=True,track__isnull=False))


def preference_text(field='provenance'):
    return NullIf(KeyTextTransform('preferred_pre_share_asset', field),
                  Value('', output_field=TextField()), output_field=TextField())


def choice(data, key, allowed, default=''):
    value=data.get(key, default)
    return value if value in allowed else default


def exact_uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def filters_for(data):
    return {'q': data.get('q', '').strip()[:512],
            'preference': choice(data, 'preference', PREFERENCES),
            'sort': choice(data, 'sort', SORTS, 'track'),
            'direction': choice(data, 'direction', ('asc','desc'), 'asc'),
            'size': page_size(data)}


def scoped(data, filters):
    params=QueryDict(urlencode(filters), mutable=True)
    token=data.get('cursor', '')
    if token and len(token)<=4096:
        params['cursor']=token
    return params.urlencode()


def index_back(raw):
    data=QueryDict(raw[:16384])
    return scoped(data, filters_for(data))


def detail_filters(data):
    asset=exact_uuid(data.get('asset',''))
    return {'size':page_size(data), 'back':index_back(data.get('back','')),
            'asset':str(asset) if asset else '', 'versions_back':data.get('versions_back','')[:16384] if asset else ''}


def detail_back(raw):
    data=QueryDict(raw[:32768])
    filters=detail_filters(data)
    if filters['asset'] and filters['versions_back']:
        # Return only to this track's comparison route with canonical filters;
        # never accept a client URL or nested unbounded return scopes.
        parent=QueryDict(filters['versions_back'][:16384])
        filters['versions_back']=scoped(parent, {'size':page_size(parent), 'back':index_back(parent.get('back','')),
                                          'asset':'','versions_back':''})
    return scoped(data, filters)


def path(name, args=(), **params):
    return reverse(name,args=args)+('?' + urlencode(params) if params else '')


def directory(config):
    locations=eligible(config)
    groups=locations.order_by().values('track_id').annotate(
        versions=Count('asset_id',distinct=True)).filter(versions__gt=1)
    preferred=locations.filter(track_id=OuterRef('pk')).alias(
        asset_text=Cast('asset_id',TextField())).filter(asset_text=OuterRef('preferred_text'))
    return Track.objects.filter(pk__in=Subquery(groups.values('track_id'))).annotate(
        preferred_text=preference_text()).annotate(preferred_present=Exists(preferred))


def overview(request, base, config):
    # Global, sampled group counts, not new live inventory or quality checks.
    key=sha256(config['PRE_SHARE_DIRECTORY_PATH'].encode()).hexdigest()
    now=timezone.now().timestamp()
    sample=request.session.get('duplicate_directory_sample',{})
    if (sample.get('scope')!=key or now-sample.get('at',0)>60 or request.GET.get('recount')=='1'):
        totals=base.aggregate(total=Count('pk'),
            no_preference=Count('pk',filter=Q(preferred_text__isnull=True)),
            recorded=Count('pk',filter=Q(preferred_text__isnull=False)),
            unavailable=Count('pk',filter=Q(preferred_text__isnull=False,preferred_present=False)))
        sample={'scope':key,'at':now,**totals}
        request.session['duplicate_directory_sample']=sample
    return {**sample,'sampled_at':datetime.fromtimestamp(sample['at'],tz=utc.utc)}


def directory_query(base, config, filters):
    qs=base.select_related('edition').only('id','title','disc','position','edition_id',
        'edition__title','edition__album_artist_credit')
    q=filters['q']
    if q:
        identifier=exact_uuid(q)
        if identifier:
            qs=qs.filter(Q(pk=identifier)|Q(edition_id=identifier)|Q(recording_id=identifier)|
                         Q(edition__album_id=identifier)|Q(edition__album_artist_id=identifier))
        else:
            qs=qs.filter(Q(title__icontains=q)|Q(recording__title__icontains=q)|
                Q(edition__title__icontains=q)|Q(edition__album_artist_credit__icontains=q))
    pref=filters['preference']
    if pref=='none':
        qs=qs.filter(preferred_text__isnull=True)
    elif pref=='available':
        qs=qs.filter(preferred_text__isnull=False,preferred_present=True)
    elif pref=='missing':
        qs=qs.filter(preferred_text__isnull=False,preferred_present=False)
    elif pref=='recorded':
        qs=qs.filter(preferred_text__isnull=False)
    sort=filters['sort']
    prefix='-' if filters['direction']=='desc' else ''
    if sort=='id':
        return qs,(prefix+'pk',)
    if sort=='versions':
        counts=eligible(config).filter(track_id=OuterRef('pk')).order_by().values('track_id').annotate(
            n=Count('asset_id',distinct=True)).values('n')[:1]
        qs=qs.annotate(sort_value=Coalesce(Subquery(counts),Value(0),output_field=IntegerField()))
    else:
        field={'track':'title','artist':'edition__album_artist_credit','album':'edition__title'}[sort]
        qs=qs.annotate(sort_value=Lower(field))
    return qs,(prefix+'sort_value',prefix+'pk')


@login_required
@require_safe
@never_cache
def index(request):
    config=effective()
    filters=filters_for(request.GET)
    base=directory(config)
    qs,order=directory_query(base,config,filters)
    context=library_page(request,qs,order,filters)
    visible=context['page'].object_list
    ids=[row.pk for row in visible]
    locations=eligible(config).filter(track_id__in=ids)
    counts={r['track_id']:r for r in locations.order_by().values('track_id').annotate(
        versions=Count('asset_id',distinct=True),paths=Count('pk'))}
    example_fields=('pk','track_id','asset_id','generation','relative_path','role','asset__technical')
    examples={loc.track_id:loc for loc in locations.select_related('asset').only(*example_fields)
              .order_by('track_id','pk').distinct('track_id')}
    preferences=locations.alias(asset_text=Cast('asset_id',TextField()),
        recorded=preference_text('track__provenance')).filter(asset_text=F('recorded'))
    saved={loc.track_id:loc for loc in preferences.select_related('asset').only(*example_fields)
           .order_by('track_id','pk').distinct('track_id')}
    back=scoped(request.GET,filters)
    for track in visible:
        count=counts.get(track.pk,{})
        track.versions=count.get('versions',0)
        track.path_count=count.get('paths',0)
        track.example=saved.get(track.pk) or examples.get(track.pk)
        track.preference_status='available' if track.pk in saved else 'missing' if track.preferred_text else 'none'
        track.detail_url=path('duplicate',[track.pk],back=back)
    metrics=overview(request,base,config)
    for label,state in (('all_url',''),('none_url','none'),('recorded_url','recorded'),('missing_url','missing')):
        metrics[label]='?'+urlencode({**filters,'q':'','preference':state})
    return render(request,'native/duplicates.html',{**context,'filters':filters,'metrics':metrics,
        'sort_options':SORTS.items(),'preference_options':PREFERENCES.items(),'section':'duplicates'})


def representatives(rows):
    """One deterministic first path for each distinct byte asset at this placement."""
    ids=rows.order_by('asset_id','pk').distinct('asset_id').values('pk')
    return rows.filter(pk__in=Subquery(ids))


def compare_rows(track, config, rows, page_rows):
    """Read one track's recorded alternatives, never hash files or load the entire catalog.

    Preference guards are evaluated against all distinct competing byte assets,
    including off-page candidates. Page size limits rendered locations/actions,
    not the evidence used for a decision.
    """
    from .publication import catalog_source_choice, source_eligibility_issue
    assets={}
    screens={}
    for loc in representatives(rows).select_related('asset').only(
            'pk','asset_id','track_id','relative_path','asset__id','asset__technical',
            'asset__quality','asset__pcm_sha256').order_by('pk').iterator():
        assets[loc.asset_id]=loc
        if not source_eligibility_issue(loc.asset):
            screens[loc.asset_id]=loc
    parents={}
    if len(screens)>1:
        links=MetadataCopy.objects.filter(track_id=track.pk,output_id__in=Subquery(rows.order_by().values('asset_id')))
        for source,output in links.values_list('source_id','output_id').iterator():
            if output in screens:
                parents.setdefault((track.pk,output),set()).add(source)
    selected,decision=catalog_source_choice(track,screens,parents)
    preferred=track.provenance.get('preferred_pre_share_asset') or ''
    preferred_id=exact_uuid(preferred)
    saved=assets.get(preferred_id) if str(preferred_id)==preferred else None
    reference=saved if preferred else next(iter(assets.values()),None)
    old=(saved.asset if saved else AudioAsset.objects.filter(pk=preferred_id).first()
         if preferred_id and str(preferred_id)==preferred else None)
    ids={loc.asset_id for loc in page_rows}
    related=metadata.equivalent_ids(reference.asset_id,track.pk,ids) if reference and ids else set()
    old_related=metadata.equivalent_ids(old.pk,track.pk,ids) if old and ids else set()
    counts={r['asset_id']:r['paths'] for r in rows.filter(asset_id__in=ids).order_by().values('asset_id')
            .annotate(paths=Count('pk'))}
    preference_issues={}
    for loc in page_rows:
        asset=loc.asset
        tech=asset.technical
        loc.path_count=counts.get(loc.asset_id,0)
        loc.profiles=[pid for pid in conversion.PROFILES if conversion.catalog_plan(pid,loc)['action']!='INCOMPATIBLE']
        loc.seconds=(tech.get('duration_ms') or 0)/1000
        channels=tech.get('channels')
        loc.inspection_channels=range(1,channels+1) if type(channels) is int and 1<=channels<=32 else ()
        loc.verified=upgrades.verified_genuine(asset)
        loc.eligible=upgrades.eligible_lossless(asset)
        loc.screening_issue=source_eligibility_issue(asset)
        loc.selected=str(loc.asset_id)==preferred
        loc.catalog_choice=bool(selected and selected.asset_id==loc.asset_id)
        if not reference:
            loc.comparison='Saved preferred source is not among cataloged versions' if preferred else 'No reference available'
        elif loc.asset_id==reference.asset_id:
            loc.comparison='Recorded preference' if preferred else 'First cataloged version — reference only'
        elif loc.asset_id in related:
            loc.comparison='Verified metadata copy of the same audio'
        else:
            loc.comparison=upgrades.comparison(asset,reference.asset)[1]

        # A location list may contain many paths for one asset; reuse its
        # comparison guard, but each Play/Prefer still binds the exact path.
        if loc.asset_id in preference_issues:
            loc.preference_issue=preference_issues[loc.asset_id]
            loc.can_prefer=not loc.preference_issue and not loc.selected
            continue
        issue=''
        if not loc.eligible:
            issue='Selected audio lacks validated lossless evidence.'
        elif preferred and not loc.selected:
            if old is None:
                issue='Prior preference evidence is missing.'
            elif upgrades.authenticity_downgrade(asset,old):
                issue='Would replace verified genuine audio with weaker evidence.'
            elif loc.asset_id not in old_related:
                better,reason=upgrades.comparison(asset,old)
                if not better:
                    issue=reason
        if not issue:
            for candidate in assets.values():
                if candidate.asset_id!=loc.asset_id and upgrades.better(candidate.asset,asset):
                    issue='A better eligible competing source exists.'
                    break
        preference_issues[loc.asset_id]=issue
        loc.preference_issue=issue
        loc.can_prefer=not issue and not loc.selected

    return {'preferred':preferred,'saved':saved,'reference':reference,
        'version_count':len(assets),'screened_count':len(screens),'catalog_choice':selected,
        'decision':decision,'decision_tone':'good' if selected else 'warning' if assets else 'neutral'}


@login_required
@require_safe
@never_cache
def detail(request,pk):
    track=get_object_or_404(Track.objects.select_related('edition'),pk=pk)
    config=effective()
    rows=eligible(config).filter(track=track)
    filters=detail_filters(request.GET)
    # Keep location browsing independent of the version list's signed cursor.
    canonical=detail_back(scoped(request.GET,filters))
    filters=detail_filters(QueryDict(canonical))
    assets_only=filters['asset']
    if assets_only:
        asset=get_object_or_404(AudioAsset,pk=assets_only)
        qs=rows.filter(asset=asset)
        if not qs.exists():
            return HttpResponse('This version is no longer cataloged for this track. Return to the comparison.',status=409)
    else:
        asset=None
        qs=representatives(rows)
    qs=qs.select_related('asset')
    context=library_page(request,qs,('pk',),filters)
    page_rows=context['page'].object_list
    comparison=compare_rows(track,config,rows,page_rows)
    current=scoped(request.GET,filters)
    for loc in page_rows:
        loc.locations_url=path('duplicate',[track.pk],size=filters['size'],back=filters['back'],
            asset=loc.asset_id,versions_back=current if not asset else filters['versions_back'])
    versions_url=reverse('duplicate',args=[track.pk])+'?'+(
        filters['versions_back'] if asset and filters['versions_back'] else
        urlencode({'size':filters['size'],'back':filters['back'],'asset':'','versions_back':''}))
    return render(request,'native/duplicate.html',{**context,**comparison,'track':track,
        'filters':filters,'location_asset':asset,'versions_url':versions_url,'return_query':current,
        'back_url':reverse('duplicates')+'?'+filters['back'],'section':'duplicates'})


def snapshot(track,selected,actor,return_query):
    asset=selected.asset
    return {'actor':actor,'track':str(track.pk),'edition':str(track.edition_id),'location':str(selected.pk),
        'placement':digest([str(track.recording_id),track.disc,track.position,track.title,track.edition.title]),
        'asset':str(selected.asset_id),'generation':selected.generation,'signature':selected.signature,
        'evidence':digest([asset.sha256,asset.size,asset.pcm_sha256,asset.technical,asset.quality]),
        'portable':selected.portable_signature,'managed':selected.managed,'path_key':selected.path_key,
        'role':selected.role,'root':selected.root,'relative_path':selected.relative_path,
        'preference':track.provenance.get('preferred_pre_share_asset'),'return':return_query}


def preference_access(actor,config):
    """Run in a short transaction before file work and again at commit."""
    Control.objects.select_for_update().get(pk=1)
    if not restore_dispatch.staff_allowed(actor,config):
        raise ValueError('Staff access, settings or database restore status changed. Reopen the comparison.')
    if MaintenanceEvent.objects.filter(kind__in=['source_check','hold_cleanup','recovery_cleanup',
            'catalog_merge','operation_recovery'],state__in=['queued','running']).exists():
        raise ValueError('Wait for maintenance to finish before choosing a preference.')


@transaction.atomic
def save_preference(actor,config,track,selected,source,changed_at,raw,salt,return_query):
    preference_access(actor,config)
    # Analysis can revise an asset even when the location is unchanged.
    # Lock the competing assets in ID order before edition and location
    # rows, matching analysis writers. Include an absent former preference.
    rows=Location.objects.filter(role='pre-share',root=selected.root,track_id=track.pk,
                                 present=True,asset__isnull=False)
    from .placement_proof import uncontested
    rows = uncontested(rows)
    old_id=track.provenance.get('preferred_pre_share_asset')
    previous=exact_uuid(old_id)
    scope=rows.values('asset_id')
    if previous:
        scope=scope.union(AudioAsset.objects.filter(pk=previous).values('pk'),all=True)
    options=AudioAsset.objects.filter(pk__in=Subquery(scope)).select_for_update().order_by('pk')
    assets={item.pk:item for item in options.iterator()}
    edition=Edition.objects.select_for_update().only('pk','title').get(pk=track.edition_id)
    row=Track.objects.select_for_update().filter(pk=track.pk,edition=edition).first()
    if not row:
        raise ValueError('Placement changed. Reopen the comparison.')
    row.edition=edition
    ids=set(rows.select_for_update().order_by('pk').values_list('asset_id',flat=True).iterator())
    current=rows.select_for_update().filter(pk=selected.pk,asset_id=selected.asset_id).defer('observed_tags').first()
    if not current or current.asset_id not in ids or not ids.issubset(assets):
        raise ValueError('The competing sources changed. Reopen the comparison.')
    current.asset=assets[current.asset_id]
    if not upgrades.eligible_lossless(current.asset):
        raise ValueError('The selected audio no longer has validated lossless evidence.')
    if old_id and old_id!=str(current.asset_id):
        old=assets.get(previous)
        if not old or str(old.pk)!=old_id:
            raise ValueError('Prior preference evidence is missing.')
        if issue:=upgrades.preference_issue(current.asset,old,row.pk):
            raise ValueError('Cannot replace the preferred source. '+issue)
    for key in ids:
        other=assets[key]
        if (key!=current.asset_id and (other.quality.get('lossless') or {}).get('album_eligible') is True
                and upgrades.better(other,current.asset)):
            raise ValueError('A better eligible competing source exists. Select that version instead.')
    # Check the same open file and the live name after the last lock wait.
    # The full read took place before this transaction.
    source.check_current()
    if (source.path.lstat().st_ctime_ns!=changed_at
            or signing.loads(raw,salt=salt,max_age=600)!=snapshot(row,current,actor,return_query)):
        raise ValueError('Source or preference changed. Reopen the comparison.')
    row.provenance={**row.provenance,'preferred_pre_share_asset':str(current.asset_id),'preferred_by':actor}
    row.manual_fields=sorted(set(row.manual_fields)|{'preferred_pre_share_asset'})
    row.save(update_fields=['provenance','manual_fields'])
    Edition.objects.filter(pk=edition.pk).update(publication_dirty=True)
    Event.objects.create(kind='preferred_source',message='Preferred lossless source selected',
                         data={'track':str(row.pk),'asset':str(current.asset_id),'actor':actor})


def conflict(request,track,return_query,message):
    return render(request,'native/duplicate_confirm.html',{'track':track,'error':message,
        'back_url':reverse('duplicate',args=[track.pk])+'?'+return_query,'section':'duplicates'},status=409)


@login_required
@require_POST
@never_cache
def choose(request,pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    config=effective()
    track=get_object_or_404(Track.objects.select_related('edition'),pk=pk)
    salt=f'{CONFIRM_SALT}.{request.user.pk}.{request.session.session_key}'
    raw=request.POST.get('confirmation','')
    if not raw:
        # Prepare only, no file work or mutation. Native POST fallback shows
        # the same confirmation as the enhanced modal.
        return_query=detail_back(request.POST.get('return_query',''))
        selected=get_object_or_404(eligible(config).select_related('asset'),
            pk=exact_uuid(request.POST.get('location')),track=track)
        if (request.POST.get('expected_asset')!=str(selected.asset_id)
                or request.POST.get('expected_generation')!=str(selected.generation)
                or request.POST.get('expected_signature')!=selected.signature
                or request.POST.get('expected_preference','')!=(track.provenance.get('preferred_pre_share_asset') or '')):
            return conflict(request,track,return_query,'Source or preference changed. Reload the comparison.')
        token=signing.dumps(snapshot(track,selected,request.user.pk,return_query),salt=salt,compress=True)
        return render(request,'native/duplicate_confirm.html',{'track':track,'selected':selected,'confirmation':token,
            'back_url':reverse('duplicate',args=[pk])+'?'+return_query,'section':'duplicates'})
    try:
        payload=signing.loads(raw,salt=salt,max_age=600)
        if payload['actor']!=request.user.pk or payload['track']!=str(pk):
            raise ValueError
        return_query=detail_back(payload['return'])
    except (signing.BadSignature,KeyError,TypeError,ValueError):
        return conflict(request,track,detail_back(''),'Confirmation expired or invalid. Reopen the comparison.')
    connections.close_all()
    with retention.resource_lock('native-edition:'+str(track.edition_id)),retention.resource_lock('native-track:'+str(track.pk)):
        track.refresh_from_db()
        selected=eligible(config).select_related('asset').filter(pk=exact_uuid(payload.get('location')),track=track).first()
        if selected is None or snapshot(track,selected,request.user.pk,return_query)!=payload:
            return conflict(request,track,return_query,'Source or preference changed. Reload the comparison.')
        try:
            with transaction.atomic():
                preference_access(request.user.pk,config)
            if not upgrades.eligible_lossless(selected.asset):
                raise ValueError('The selected audio no longer has validated lossless evidence')
            from .naming import require_discoverable
            require_discoverable(selected.relative_path,config)
            # The dedicated advisory session still owns the resource locks.
            connections.close_all()
            path=checked_path(selected,config)
            changed_at=path.lstat().st_ctime_ns
            with CheckedAudio(path,selected.asset.sha256,location=selected) as source:
                save_preference(request.user.pk,config,track,selected,source,changed_at,raw,salt,return_query)
        except signing.BadSignature:
            return conflict(request,track,return_query,'Confirmation expired. Reopen the comparison.')
        except (OSError,ValueError) as exc:
            return conflict(request,track,return_query,str(exc))
    return redirect(reverse('duplicate',args=[pk])+'?'+return_query)


@login_required
@require_safe
@never_cache
def preview(request,pk,location):
    config=effective()
    loc=get_object_or_404(eligible(config).select_related('asset'),pk=location,track_id=pk)
    if (request.GET.get('generation')!=str(loc.generation) or request.GET.get('asset')!=str(loc.asset_id)):
        return HttpResponse('Catalog observation changed. Reopen the source.',status=409)
    def recheck():
        if not observation_current(eligible(effective()),loc):
            raise ValueError('Catalog changed')
    try:
        with CheckedAudio.from_location(loc,config,loc.asset.sha256) as source:
            return source.response(request,config,recheck=recheck)
    except (OSError,ValueError):
        return HttpResponse('Permanent audio unavailable or changed; reconcile before preview.',status=409)
