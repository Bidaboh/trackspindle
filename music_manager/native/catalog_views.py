"""Manual internal identity maintenance; no media edits and no removal of historical entities."""
import uuid
from contextlib import contextmanager
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse,HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.http import require_POST
from . import identity,matching,retention,restore_dispatch
from .artist_browse import artists, artist_detail, artist_merge
from .album_browse import groups, group_detail, group_merge
from .models import Album,Artist,ArtistAlias,Control,Edition,Event,ExternalIdentity,FileOperation,Job,MaintenanceEvent,Recording,Track

def maintenance_blockers(control):
    """Advisory on GET. Repeated under the shared control lock for writes."""
    from .metadata_requests import active
    reasons = []
    if not control.paused:
        reasons.append('Pause processing before saving.')
    if Job.objects.filter(state='running').exists():
        reasons.append('Wait for active jobs to finish.')
    if FileOperation.objects.filter(state__in=['pending', 'conflict']).exists():
        reasons.append('Resolve unfinished file operations.')
    if MaintenanceEvent.objects.filter(state__in=['queued', 'running']).exclude(kind='permanent_reconcile').exists():
        reasons.append('Wait for maintenance to finish.')
    if active().exists():
        reasons.append('Finish or stop active metadata requests first.')
    return reasons


@contextmanager
def maintenance(actor_id, *, reconciled=False):
    # Prevent path edits and discovery while catalog references change. The
    # Control row serializes admission/resume; no worker may still be running.
    with retention.resource_lock('native-discovery-settings'),transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if not restore_dispatch.staff_allowed(actor_id, reconciled=reconciled):
            raise ValueError('Staff access or database restore status changed. Reopen the page before saving.')
        blockers = maintenance_blockers(control)
        if blockers:
            raise ValueError(' '.join(blockers))
        identity.lock_key('native-catalog-identity')
        yield

def manual(row,fields,actor):
    row.manual_fields=sorted(set(row.manual_fields)|set(fields))
    row.provenance={**row.provenance,'last_manual_edit_by':actor}

def artist_plan(name, choice=''):
    """Resolve wording for a preview only. The signed decision identifies the artist."""
    from .metadata_fields import safe_display
    from .identification_evidence import digest
    if not safe_display(name) or len(name)>512:
        raise ValueError('Enter a safe artist credit of at most 512 characters.')
    if choice.casefold()=='new':
        return dict(name=name, target='', provider='')
    matches=Artist.objects.filter(name=name,merged_into__isnull=True)
    if choice:
        try:identifier=uuid.UUID(choice)
        except ValueError:raise ValueError('Enter an artist UUID or “new”.') from None
        matches=matches.filter(pk=identifier)
    artists=list(matches.order_by('pk')[:2])
    if not artists:
        if choice:raise ValueError('The artist ID must match an active artist with this exact credit.')
        return dict(name=name, target='', provider='')
    if len(artists)>1:
        raise ValueError('Several artists have this name. Enter the intended artist UUID or “new” for a separate artist.')
    artist=artists[0]
    ids=list(ExternalIdentity.objects.filter(kind='artist',provider='musicbrainz',entity_id=artist.pk)
             .order_by('external_id').values_list('external_id',flat=True).distinct()[:2])
    provider='Multiple mappings' if len(ids)>1 else (safe_display(ids[0]) or 'Unavailable') if ids else ''
    return dict(name=name,target=str(artist.pk),provider=provider,
                revision=digest([ids,artist.manual_fields,artist.provenance.get('credit')]))


def apply_artist(plan):
    """Only after comparing the complete proposal under the catalog lock."""
    if plan['target']:
        artist=Artist.objects.filter(pk=plan['target'],name=plan['name'],merged_into__isnull=True).first()
        if artist is None:raise ValueError('The artist changed. Review the choice again.')
        return artist
    return Artist.objects.create(name=plan['name'],normalized_name=matching.normalize(plan['name'])[:512],
                                 provenance={'source':'manual'})

def merge_revision(kind, source, target):
    """Stream the identities of the rows that would participate in this merge.

    xmin is a conservative change detector, never an ordering or persistent ID.
    Each outer query uses one table, including when its filter is a subquery.
    """
    import hashlib
    from django.db.models.expressions import RawSQL
    from .models import MetadataFact
    ids = [source.pk, target.pk]
    fingerprint = hashlib.sha256()
    counts = []

    def include(label, rows):
        n = 0
        fingerprint.update(label.encode() + b'\0')
        versions = rows.order_by('pk').values_list('pk', RawSQL('xmin::text', ()))
        for pk, version in versions.iterator(chunk_size=1000):
            fingerprint.update(f'{pk}/{version}\n'.encode())
            n += 1
        counts.append((label, str(n)))

    model = Artist if kind == 'artist' else Album
    include('Compared identities', model.objects.filter(pk__in=ids))
    include('Prior consolidations', model.objects.filter(merged_into_id__in=ids))
    include('Provider mappings', ExternalIdentity.objects.filter(kind=kind, entity_id__in=ids))
    include('Selected fields', MetadataFact.objects.filter(selected=True, **{kind+'_id__in':ids}))
    if kind == 'artist':
        include('Aliases', ArtistAlias.objects.filter(artist_id__in=ids))
        include('Album groups', Album.objects.filter(artist_id__in=ids))
        recordings = Recording.objects.filter(artist_id__in=ids)
        include('Recordings', recordings)
        related = Track.objects.filter(recording_id__in=recordings.values('pk'))
        editions = Edition.objects.filter(Q(album_artist_id__in=ids) | Q(pk__in=related.values('edition_id')))
    else:
        groups = Album.objects.filter(pk__in=ids)
        include('Group artists', Artist.objects.filter(pk__in=groups.values('artist_id')))
        editions = Edition.objects.filter(album_id__in=ids)
    include('Editions', editions)
    include('Placements on those editions', Track.objects.filter(edition_id__in=editions.values('pk')))
    return fingerprint.hexdigest(), counts


def consolidate_aliases(source, target):
    # Keep every old observation. Only one representative for each new
    # spelling moves to the canonical artist. Prior duplicates are harmless.
    aliases = ArtistAlias.objects.filter(artist=target)
    if not aliases.filter(name=source.name, normalized_name=source.normalized_name).exists():
        ArtistAlias.objects.create(artist=target, name=source.name, normalized_name=source.normalized_name)
    from django.db.models import Exists, OuterRef
    existing = aliases.filter(name=OuterRef('name'), normalized_name=OuterRef('normalized_name'))
    incoming = ArtistAlias.objects.filter(artist=source).filter(~Exists(existing))
    representatives = incoming.order_by('normalized_name','name','pk').distinct('normalized_name','name')
    ArtistAlias.objects.filter(pk__in=representatives.values('pk')).update(artist=target)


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
        with maintenance(request.user.pk):
            source=get_object_or_404(model.objects.select_for_update(),pk=pk,merged_into__isnull=True)
            target=get_object_or_404(model.objects.select_for_update(),pk=target_id,merged_into__isnull=True)
            revision, _ = merge_revision(kind, source, target)
            if request.POST.get('merge_revision') != revision:
                raise ValueError('The identities or affected references changed. Compare both sides again.')
            from .publication import external
            previous_mapping = external(kind, target.pk)
            from .metadata_facts import preserve_manual_merge
            preserve_manual_merge(source,target,request.user.pk)
            # Preserve the old entity and identity observations. Provider
            # mappings follow the explicitly chosen canonical target.
            if kind=='artist':
                affected=Edition.objects.filter(Q(album_artist=source)|Q(track__recording__artist=source)).values('pk')
                Edition.objects.filter(pk__in=affected).update(publication_dirty=True)
                consolidate_aliases(source, target)
                Recording.objects.filter(artist=source).update(artist=target)
                Album.objects.filter(artist=source).update(artist=target)
                # Edition display credit stays exactly as established/manual.
                Edition.objects.filter(album_artist=source).update(album_artist=target)
            else:
                # Merge release groups only, never collapse two editions or
                # their track placements, publication or review histories.
                Edition.objects.filter(album=source).update(album=target,publication_dirty=True)
            ExternalIdentity.objects.filter(kind=kind,entity_id=source.pk).update(entity_id=target.pk)
            if previous_mapping != external(kind, target.pk):
                # A new or ambiguous core provider ID affects existing
                # destination releases too. Supplementary facts alone
                # continue to require an explicit metadata request.
                if kind == 'artist':
                    affected=Edition.objects.filter(Q(album_artist=target)|Q(track__recording__artist=target))
                    Edition.objects.filter(pk__in=affected.values('pk')).update(publication_dirty=True)
                else:
                    Edition.objects.filter(album=target).update(publication_dirty=True)
            model.objects.filter(merged_into=source).update(merged_into=target)
            source.merged_into=target
            source.provenance={**source.provenance,'merged_into':str(target.pk),'merged_by':request.user.pk}
            source.save(update_fields=['merged_into','provenance'])
            Event.objects.create(kind='catalog_merge',message=kind+' identities merged',data={'source':str(source.pk),'target':str(target.pk),'actor':request.user.pk})
    except (ValueError,TypeError) as exc:return HttpResponse(str(exc),status=409)
    return redirect('artist' if kind=='artist' else 'album-group',pk=target_id)

def track_revision(track, edition):
    from .identification_evidence import digest
    recording = track.recording
    artist = recording.artist
    return digest([str(track.pk), track.title, track.disc, track.position, track.manual_fields,
                   track.provenance.get('track_artist_credit'), track.provenance.get('track_credit_members'),
                   str(edition.pk), edition.local_state, str(edition.album_id), edition.title,
                   edition.album_artist_credit, str(edition.album_artist_id), edition.date, edition.manual_fields,
                   str(recording.pk), recording.title, recording.manual_fields,
                   recording.provenance.get('recording_credit_members'), str(recording.artist_id),
                   [artist.name, artist.manual_fields, str(artist.merged_into_id)] if artist else None])


def track_editor(track, edition, actor):
    from django.core import signing
    from .metadata_fields import safe_display
    from .local_identity import track_artist
    artist = track.recording.artist
    original = (track.provenance.get('track_artist_credit', '') if edition.local_state
                else artist.name if artist else '')
    track.edit_title = safe_display(track.title) or ''
    track.edit_credit = safe_display(original) or ''
    track.display_credit = safe_display(track_artist(track)) or ''
    track.hidden_credit = bool(original and not track.edit_credit)
    if actor.is_staff:
        track.edit_snapshot = signing.dumps(track_revision(track, edition),
                                            salt=f'native.track-edit.{actor.pk}.{track.pk}')


def shared_artist_scope(recording, credit, choice, page=None):
    """Hash the complete ordered scope. Only retain one page for display."""
    import hashlib
    import json
    from .metadata_fields import safe_display
    artist=artist_plan(credit,choice)
    placements = Track.objects.filter(recording=recording).order_by('pk').values_list(
        'pk','edition_id','edition__title','edition__date','edition__local_state','disc','position',
        'title','manual_fields','provenance__track_artist_credit','provenance__track_credit_members')
    stamp = hashlib.sha256()
    rows = []
    total = 0
    for item in placements.iterator(chunk_size=250):
        stamp.update(json.dumps(item, sort_keys=True, default=str).encode())
        total += 1
        if page and (total-1)//50 == page-1:
            key, edition, album, date, local, disc, position, title, fields, current, _ = item
            rows.append(dict(pk=key, edition=edition, album=safe_display(album), date=safe_display(date),
                             disc=disc, position=position, title=safe_display(title),
                             protected='artist' in fields and current is not None,
                             placement_credit=safe_display(current)))
    return dict(revision=[stamp.hexdigest(), artist], target=artist['target'], artist=artist, rows=rows, total=total,
                page=page, pages=(total+49)//50)


@login_required
@require_POST
def edit_track(request,pk):
    from django.core import signing
    from .metadata_fields import safe_display
    from .identification_evidence import digest
    if not request.user.is_staff:return HttpResponseForbidden()
    salt=f'native.track-edit.{request.user.pk}.{pk}'
    token=request.POST.get('snapshot','')
    title=request.POST.get('title','').strip()
    query=Track.objects.select_related('edition','recording__artist')
    track=get_object_or_404(query,pk=pk)
    local=bool(track.edition.local_state)
    field='track_credit' if local else 'recording_artist'
    credit=request.POST.get(field,'').strip()
    try:
        revision=signing.loads(token,salt=salt)
        if revision!=track_revision(track, track.edition) or field not in request.POST:
            raise signing.BadSignature
        if not safe_display(title):
            raise ValueError('Enter a track title without private data or file paths.')
        if (credit or not local) and not safe_display(credit):
            raise ValueError('Enter an artist credit without private data or file paths.')
        track_editor(track, track.edition, request.user)
        title_changed=title!=track.edit_title
        choice=request.POST.get('performer_identity','').strip() if not local else ''
        credit_changed=credit!=track.edit_credit or bool(choice and choice!=str(track.recording.artist_id))
        if not (title_changed or credit_changed):
            return redirect('album',pk=track.edition_id)
        shared=credit_changed and not local
        if shared:
            if len(credit)>512:
                raise ValueError('The recording artist must contain at most 512 characters.')
            if request.POST.get('confirm_artist')!='1':
                try:page=max(1,int(request.POST.get('page','1')))
                except ValueError:page=1
                scope=shared_artist_scope(track.recording,credit,choice,page)
                proposal=digest([revision,title,credit,scope['revision']])
                if not scope['rows']:
                    raise signing.BadSignature
                if 'page' in request.POST:
                    approval=request.POST.get('approval','')
                    if signing.loads(approval,salt=salt+'.artist',max_age=1800)!=proposal:
                        raise signing.BadSignature
                else:
                    approval=signing.dumps(proposal,salt=salt+'.artist')
                return render(request,'native/album.html',dict(track_change=True,track=track,
                    scope=scope,title=title,credit=credit,choice=choice,snapshot=token,approval=approval,section='albums'))
        with maintenance(request.user.pk, reconciled=True):
            track=get_object_or_404(query.select_for_update(of=('self','recording','edition')),pk=pk)
            if revision!=track_revision(track, track.edition):
                raise signing.BadSignature
            recording=track.recording
            old={'track_title':track.title,'recording_artist':str(recording.artist_id or '')}
            changed=[]
            if shared:
                scope=shared_artist_scope(recording,credit,choice)
                signed=signing.loads(request.POST.get('approval',''),salt=salt+'.artist',max_age=1800)
                if signed!=digest([revision,title,credit,scope['revision']]):
                    raise signing.BadSignature
                recording.artist=apply_artist(scope['artist'])
                manual(recording,['artist'],request.user.pk)
                recording.save(update_fields=['artist','manual_fields','provenance'])
            if title_changed:
                track.title=title
                changed.append('title')
            if local and credit_changed:
                old['track_credit']=track.provenance.get('track_artist_credit','')
                track.provenance={**track.provenance,'track_artist_credit':credit}
                changed.append('artist')
            if changed:
                manual(track,changed,request.user.pk)
                track.save(update_fields=['manual_fields','provenance']+(['title'] if title_changed else []))
            editions=Edition.objects.filter(track__recording=recording) if shared else Edition.objects.filter(pk=track.edition_id)
            editions.update(publication_dirty=True)
            event={'track':str(track.pk),'recording':str(recording.pk),'previous':old,'title':track.title,
                   'actor':request.user.pk,'changed':changed+(['recording_artist'] if shared else [])}
            if local:event['track_credit']=track.provenance.get('track_artist_credit','')
            if shared:event.update(artist=credit,artist_id=str(recording.artist_id),placements=scope['total'],
                                   scope_revision=scope['revision'])
            Event.objects.create(kind='track_edit',message='Catalog correction saved',data=event)
    except (ValueError,signing.BadSignature) as exc:
        message=('The placement or affected artist changed, or confirmation expired. Review the current values.'
                 if isinstance(exc,signing.BadSignature) else str(exc))
        return render(request,'native/album.html',dict(track_change=True,track=track,issue=message,
            title=safe_display(title),credit=safe_display(credit),section='albums'),status=409)
    return redirect('album',pk=track.edition_id)
