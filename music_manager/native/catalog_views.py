"""Manual internal identity maintenance; no media edits and no removal of historical entities."""
import uuid
from contextlib import contextmanager
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse,HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.http import require_POST
from . import identity,matching,retention
from .pagination import page as keyset_page
from .models import Album,Artist,ArtistAlias,Control,Edition,Event,ExternalIdentity,FileOperation,Job,MaintenanceEvent,Recording,Track

@contextmanager
def maintenance():
    # Prevent path edits and discovery while catalog references change. The
    # Control row serializes admission/resume; no worker may still be running.
    with retention.resource_lock('native-discovery-settings'),transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if not control.paused or Job.objects.filter(state='running').exists() or FileOperation.objects.filter(state__in=['pending','conflict']).exists() or MaintenanceEvent.objects.filter(state__in=['queued','running']).exclude(kind='permanent_reconcile').exists():
            raise ValueError('Pause and drain processing and finish pending maintenance/file operations first')
        from .metadata_requests import active
        if active().exists():raise ValueError('Finish or stop active metadata requests first')
        identity.lock_key('native-catalog-identity')
        yield

def manual(row,fields,actor):
    row.manual_fields=sorted(set(row.manual_fields)|set(fields))
    row.provenance={**row.provenance,'last_manual_edit_by':actor}

def named_artist(name):
    if not name or len(name)>512:
        raise ValueError('A nonempty artist credit of at most 512 characters is required')
    matches=list(Artist.objects.filter(name=name,merged_into__isnull=True)[:2])
    if len(matches)>1:
        raise ValueError('Several artists have this name; use the artist merge page to resolve them')
    return matches[0] if matches else Artist.objects.create(name=name,normalized_name=matching.normalize(name)[:512],provenance={'source':'manual'})

@login_required
def artists(request):
    q=request.GET.get('q','').strip()
    qs=Artist.objects.filter(merged_into__isnull=True)
    if q:
        qs=qs.filter(Q(normalized_name__startswith=matching.normalize(q)[:512])|Q(artistalias__normalized_name__startswith=matching.normalize(q)[:512])).distinct()
    page=keyset_page(qs,request,('normalized_name','pk'))
    return render(request,'native/artists.html',{'page':page,'query':q,'section':'artists'})

@login_required
def artist_detail(request,pk):
    row=get_object_or_404(Artist,pk=pk)
    if row.merged_into_id:
        return redirect('artist',pk=row.merged_into_id)
    editions=Edition.objects.filter(album_artist=row).order_by('pk')
    page=Paginator(editions,50).get_page(request.GET.get('page'))
    return render(request,'native/artist.html',{'artist':row,'page':page,'section':'artists'})

@login_required
def groups(request):
    q=request.GET.get('q','').strip()
    qs=Album.objects.filter(merged_into__isnull=True).select_related('artist')
    if q:qs=qs.filter(Q(title__icontains=q)|Q(artist__name__icontains=q))
    page=keyset_page(qs,request,('pk',))
    return render(request,'native/groups.html',{'page':page,'query':q,'section':'albums'})

@login_required
def group_detail(request,pk):
    row=get_object_or_404(Album.objects.select_related('artist'),pk=pk)
    if row.merged_into_id:
        return redirect('album-group',pk=row.merged_into_id)
    page=Paginator(Edition.objects.filter(album=row).order_by('pk'),50).get_page(request.GET.get('page'))
    return render(request,'native/group.html',{'album':row,'page':page,'section':'albums'})

@login_required
@require_POST
def merge(request,kind,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='MERGE':return HttpResponse('Confirm the action to confirm identity consolidation',status=400)
    if kind not in ('artist','album'):return HttpResponse('Unknown entity type',status=400)
    model=Artist if kind=='artist' else Album
    try:
        target_id=uuid.UUID(request.POST.get('target',''))
        if target_id==pk:raise ValueError('Source and destination must differ')
        with maintenance():
            source=get_object_or_404(model.objects.select_for_update(),pk=pk,merged_into__isnull=True)
            target=get_object_or_404(model.objects.select_for_update(),pk=target_id,merged_into__isnull=True)
            from .metadata_facts import preserve_manual_merge
            preserve_manual_merge(source,target,request.user.pk)
            # Preserve the old entity and identity observations. Provider
            # mappings follow the explicitly chosen canonical target.
            if kind=='artist':
                affected=Edition.objects.filter(Q(album_artist=source)|Q(track__recording__artist=source)).values('pk')
                Edition.objects.filter(pk__in=affected).update(publication_dirty=True)
                ArtistAlias.objects.get_or_create(artist=target,name=source.name,normalized_name=source.normalized_name)
                ArtistAlias.objects.filter(artist=source).update(artist=target)
                Recording.objects.filter(artist=source).update(artist=target)
                Album.objects.filter(artist=source).update(artist=target)
                # Edition display credit stays exactly as established/manual.
                Edition.objects.filter(album_artist=source).update(album_artist=target)
            else:
                # Merge release groups only, never collapse two editions or
                # their track placements, publication or review histories.
                Edition.objects.filter(album=source).update(album=target,publication_dirty=True)
            ExternalIdentity.objects.filter(kind=kind,entity_id=source.pk).update(entity_id=target.pk)
            model.objects.filter(merged_into=source).update(merged_into=target)
            source.merged_into=target
            source.provenance={**source.provenance,'merged_into':str(target.pk),'merged_by':request.user.pk}
            source.save(update_fields=['merged_into','provenance'])
            Event.objects.create(kind='catalog_merge',message=kind+' identities merged',data={'source':str(source.pk),'target':str(target.pk),'actor':request.user.pk})
    except (ValueError,TypeError) as exc:return HttpResponse(str(exc),status=409)
    return redirect('artist' if kind=='artist' else 'album-group',pk=target_id)

@login_required
@require_POST
def edit_track(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    title=request.POST.get('title','').strip()
    credit=request.POST.get('recording_artist','').strip()
    if not title:return HttpResponse('Track title is required',status=400)
    try:
        with maintenance():
            track=get_object_or_404(Track.objects.select_for_update().select_related('recording'),pk=pk)
            recording=Recording.objects.select_for_update().get(pk=track.recording_id)
            old={'track_title':track.title,'recording_artist':str(recording.artist_id or '')}
            if track.edition.local_state:
                from .metadata_fields import safe_display
                credit = request.POST.get('track_credit','').strip()
                if 'track_credit' not in request.POST or not safe_display(title) or (credit and not safe_display(credit)):
                    raise ValueError('Enter a safe local title and optional track credit')
                old['track_credit'] = track.provenance.get('track_artist_credit','')
                track.title = title
                track.provenance = {**track.provenance, 'track_artist_credit':credit}
                manual(track, ['title','artist'], request.user.pk)
                track.save(update_fields=['title','manual_fields','provenance'])
                Edition.objects.filter(pk=track.edition_id).update(publication_dirty=True)
                Event.objects.create(kind='track_edit', message='Local placement corrected',
                    data={'track':str(track.pk), 'previous':old, 'title':title,
                          'track_credit':credit, 'actor':request.user.pk})
                return redirect('album',pk=track.edition_id)
            artist=named_artist(credit)
            track.title=title;manual(track,['title'],request.user.pk)
            track.save(update_fields=['title','manual_fields','provenance'])
            recording.artist=artist;manual(recording,['artist'],request.user.pk)
            recording.save(update_fields=['artist','manual_fields','provenance'])
            Edition.objects.filter(track__recording=recording).update(publication_dirty=True)
            Event.objects.create(kind='track_edit',message='Track title and recording artist corrected',data={'track':str(track.pk),'recording':str(recording.pk),'previous':old,'title':title,'artist':credit,'actor':request.user.pk})
    except ValueError as exc:return HttpResponse(str(exc),status=409)
    return redirect('album',pk=track.edition_id)
