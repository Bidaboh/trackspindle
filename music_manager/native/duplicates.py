"""Explicit selection among competing pre-share sources, without deleting any version."""
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count,Q,OuterRef,Subquery
from django.http import HttpResponse,HttpResponseForbidden
from django.shortcuts import get_object_or_404,render,redirect
from django.views.decorators.http import require_POST
from .configuration import effective
from .models import AudioAsset, Edition, Event, Location, Track
from . import upgrades,retention,metadata,conversion
from .discovery import checked_path

def eligible(config):
    return Location.objects.filter(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'],present=True,
        asset__quality__lossless__album_eligible=True,track__isnull=False)

@login_required
def index(request):
    config=effective()
    ids=eligible(config).values('track_id').annotate(versions=Count('asset_id',distinct=True)).filter(versions__gt=1).order_by('track_id')
    page=Paginator(ids,50).get_page(request.GET.get('page'))
    rows=Track.objects.filter(pk__in=[v['track_id'] for v in page]).select_related('edition__album_artist','recording')
    by={t.pk:t for t in rows}
    examples=eligible(config).filter(track_id__in=by).only('pk','track_id','asset_id','generation','relative_path','role').order_by('track_id','pk').distinct('track_id')
    example_by={loc.track_id:loc for loc in examples}
    page.object_list=[{'track':by[v['track_id']],'versions':v['versions'],'example':example_by.get(v['track_id'])} for v in page]
    return render(request,'native/duplicates.html',{'page':page,'section':'duplicates'})

@login_required
def detail(request,pk):
    track=get_object_or_404(Track.objects.select_related('edition__album_artist'),pk=pk)
    rows=eligible(effective()).filter(track=track).select_related('asset').order_by('pk')
    page=Paginator(rows,50).get_page(request.GET.get('page'))
    preferred=track.provenance.get('preferred_pre_share_asset','')
    reference=rows.filter(asset_id=preferred).first() if preferred else rows.first()
    related=metadata.equivalent_ids(reference.asset_id,track.pk,[loc.asset_id for loc in page]) if reference else set()
    for loc in page:
        loc.profiles=[pid for pid in conversion.PROFILES if conversion.catalog_plan(pid,loc)['action']!='INCOMPATIBLE']
        loc.seconds=(loc.asset.technical.get('duration_ms') or 0)/1000
        loc.unavailable=not upgrades.eligible_lossless(loc.asset)
        if not reference:
            loc.comparison='Preferred source is no longer present'
        elif loc.pk==reference.pk:
            loc.comparison='Comparison reference'
        elif loc.asset_id!=reference.asset_id and loc.asset_id in related:
            loc.comparison='Verified metadata copy of the same audio'
        else:
            loc.comparison=upgrades.comparison(loc.asset,reference.asset)[1]
        if preferred and reference and str(loc.asset_id)!=preferred:
            if upgrades.authenticity_downgrade(loc.asset,reference.asset):
                loc.preference_issue='Would replace verified genuine audio with weaker evidence'
            elif loc.asset_id not in related and not upgrades.better(loc.asset,reference.asset):
                loc.preference_issue=loc.comparison
    return render(request,'native/duplicate.html',{'track':track,'page':page,'section':'duplicates',
        'preferred':preferred,'reference':reference})


@login_required
@require_POST
def choose(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    config=effective()
    track=get_object_or_404(Track,pk=pk)
    with retention.resource_lock('native-edition:'+str(track.edition_id)),retention.resource_lock('native-track:'+str(track.pk)):
        track.refresh_from_db()
        selected=get_object_or_404(eligible(config).select_related('asset'),pk=request.POST.get('location'),track=track)
        options=eligible(config).filter(track=track).select_related('asset')
        try:
            if not upgrades.eligible_lossless(selected.asset):
                raise ValueError('The selected audio no longer has validated lossless evidence')
            path=checked_path(selected,config)
            if retention.digest(path)!=selected.asset.sha256:
                raise ValueError('Selected source changed')
            # Never allow an explicit preferred source to lower known precision,
            # rate or channel count versus the existing selected source.
            old_id=track.provenance.get('preferred_pre_share_asset')
            if old_id and old_id!=str(selected.asset_id):
                old=AudioAsset.objects.filter(pk=old_id).first()
                if not old:raise ValueError('Prior preference evidence is missing')
                if issue:=upgrades.preference_issue(selected.asset,old,track.pk):
                    raise ValueError('Cannot replace the preferred source. '+issue)
            for loc in options:
                if loc.asset_id!=selected.asset_id and upgrades.better(loc.asset,selected.asset):
                    raise ValueError('A better eligible competing source exists; select that version instead')
        except (OSError,ValueError) as exc:
            return HttpResponse(str(exc),status=409)
        with transaction.atomic():
            row=Track.objects.select_for_update().get(pk=pk)
            if row.edition_id!=track.edition_id or row.provenance.get('preferred_pre_share_asset')!=old_id:
                return HttpResponse('Placement or preference changed. Reload the comparison.',status=409)
            if not Location.objects.select_for_update().filter(pk=selected.pk,present=True,generation=selected.generation,
                    track=row,asset_id=selected.asset_id,root=selected.root,relative_path=selected.relative_path).exists():
                return HttpResponse('Source changed. Reload the comparison.',status=409)
            row.provenance={**row.provenance,'preferred_pre_share_asset':str(selected.asset_id),'preferred_by':request.user.pk}
            row.manual_fields=sorted(set(row.manual_fields)|{'preferred_pre_share_asset'})
            row.save(update_fields=['provenance','manual_fields'])
            Edition.objects.filter(pk=row.edition_id).update(publication_dirty=True)
            Event.objects.create(kind='preferred_source',message='Preferred lossless source selected',data={'track':str(row.pk),'asset':str(selected.asset_id),'actor':request.user.pk})
    return redirect('duplicate',pk=pk)

@login_required
def preview(request,pk,location):
    config=effective()
    loc=get_object_or_404(eligible(config).select_related('asset'),pk=location,track_id=pk)
    try:
        path=checked_path(loc,config)
        if retention.digest(path)!=loc.asset.sha256:
            return HttpResponse('Permanent audio changed; reconcile before preview',status=409)
        from .preview import audio,fallback
        return fallback(request,path,config) if request.GET.get('compatible')=='1' else audio(request,path)
    except (OSError,ValueError):
        return HttpResponse('Permanent audio unavailable',status=409)
