"""Staff catalog workspace. Searching and previewing never change the tracklist."""
import uuid
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from . import extended_editions, local_editions as catalog, local_identity, manual_desk, retention
from .configuration import effective
from .library_browse import SIZES, library_page, page_size
from .models import (Album, Artwork, Control, Edition, Event, Location, MaintenanceEvent,
                     Recording, Track)

KINDS = {'album': 'album groups', 'recording': 'recordings',
         'draft': 'destination drafts', 'source': 'source editions'}
ACTIONS = {'create': 'Create draft', 'copy': 'Copy into new draft',
           'import': 'Import entire tracklist', 'add': 'Add track',
           'continue': 'Add and continue', 'confirm': 'Confirm expected tracklist'}


def term(request):
    return request.GET.get('q', '').replace('\x00', '').strip()[:512]


def picker(request, kind, base):
    query = term(request)
    artist = 'artist__name'
    if kind == 'album':
        rows = Album.objects.filter(merged_into=None).select_related('artist')
    elif kind == 'recording':
        rows = Recording.objects.select_related('artist')
    else:
        artist = 'album_artist_credit'
        rows = Edition.objects.filter(album__merged_into=None)
        if base:
            rows = rows.exclude(pk=base.pk)
        if kind == 'draft':
            rows = rows.filter(local_state='draft')
        else:
            rows = rows.filter(Exists(Track.objects.filter(edition_id=OuterRef('pk'))))
    ident = manual_desk.identifier(query)
    if ident:
        rows = rows.filter(pk=ident)
    elif query:
        rows = rows.filter(Q(title__icontains=query) | Q(**{artist + '__icontains': query}))
    elif kind != 'draft':
        rows = rows.none()
    filters = dict(find=kind, q=query, size=page_size(request.GET) if 'size' in request.GET else 25)
    ctx = library_page(request, rows, ('pk',), filters)
    ids = [item.pk for item in ctx['page']]
    counts = {}
    if kind == 'album':
        counts = {a['album_id']: a['n'] for a in Edition.objects.filter(
            album_id__in=ids).values('album_id').annotate(n=Count('pk'))}
        covers = dict(Artwork.objects.filter(edition__album_id__in=ids).order_by(
            'edition__album_id', '-pk').distinct('edition__album_id').values_list(
                'edition__album_id', 'edition_id'))
    elif kind in ('source', 'draft'):
        counts = {a['edition_id']: a['n'] for a in Track.objects.filter(
            edition_id__in=ids).values('edition_id').annotate(n=Count('pk'))}
    for item in ctx['page']:
        item.amount = counts.get(item.pk, 0)
        if kind in ('album', 'recording'):
            item.subtitle = item.artist.name if item.artist else 'Unknown artist'
            item.cover = covers.get(item.pk) if kind == 'album' else None
            if kind == 'recording':
                item.subtitle += ' · ' + manual_desk.duration(item.duration_ms)
            item.href = '?' + urlencode({kind: str(item.pk)})
        else:
            item.subtitle = f"{item.album_artist_credit} · {item.date or 'Undated'}"
            if kind == 'draft':
                item.href = reverse('local-import', args=[base.pk, item.pk])
            elif base and base.local_state == 'draft' and request.resolver_match.url_name == 'local-tracklist':
                item.href = reverse('local-import', args=[item.pk, base.pk])
            else:
                item.href = reverse('local-copy', args=[item.pk])
    ctx.update(kind=kind, label=KINDS[kind], q=query, section='albums', back=request.path)
    template = 'edition_results' if request.headers.get('X-Edition') else 'edition_picker'
    return render(request, 'native/' + template + '.html', ctx)


def attached():
    config = effective()
    roots = Q(role='pre-share', root=config['PRE_SHARE_DIRECTORY_PATH']) | Q(
        role='jellyfin', root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'])
    return Exists(Location.objects.filter(roots, track_id=OuterRef('pk'),
                                          asset__isnull=False, present=True))


def overlap(destination):
    return Exists(Track.objects.filter(edition=destination, disc=OuterRef('disc'),
                                       position=OuterRef('position')))


def totals(edition):
    tracks = Track.objects.filter(edition=edition)
    discs = list(tracks.values('disc').annotate(n=Count('pk'), last=Max('position')).order_by('disc'))
    total = sum(d['n'] for d in discs)
    missing = sum(d['last'] - d['n'] for d in discs)
    skipped = discs[-1]['disc'] - len(discs) if discs else 0
    audio = tracks.filter(attached()).count()
    return dict(discs=discs, total=total, gaps=missing, skipped=skipped, audio=audio,
                unattached=total-audio, ready=bool(total and not missing and not skipped))


def map_data(request, base):
    disc = manual_desk.number(request.GET.get('disc')) or 1
    start = manual_desk.number(request.GET.get('start')) or 1
    info = manual_desk.positions(base.pk, disc, None, start)
    if not info.get('selected_draft'):
        return {}
    last = Track.objects.filter(edition=base, disc=disc).aggregate(last=Max('position'))['last'] or 0
    info['map_slots'] = [(n, track, n <= last) for n, track in info['slots']]
    return info


def directory(request, base, dest, ctx):
    q = term(request)
    disc = manual_desk.number(request.GET.get('disc'))
    mode = request.GET.get('show', '')
    if mode not in ('with', 'without') and not (dest and mode == 'conflicts'):
        mode = ''
    tracks = catalog.roster(base).annotate(has_audio=attached())
    if dest:
        tracks = tracks.annotate(occupied=overlap(dest), conflict_id=Subquery(
            Track.objects.filter(edition=dest, disc=OuterRef('disc'),
                                 position=OuterRef('position')).values('pk')[:1]))
    if mode == 'conflicts':
        tracks = tracks.filter(occupied=True)
    elif mode:
        tracks = tracks.filter(has_audio=mode == 'with')
    if disc:
        tracks = tracks.filter(disc=disc)
    if q:
        match = (Q(title__icontains=q) | Q(recording__title__icontains=q) |
                 Q(recording__artist__name__icontains=q) | Q(provenance__track_artist_credit__icontains=q))
        ident = manual_desk.identifier(q)
        if ident:
            match |= Q(pk=ident) | Q(recording_id=ident)
        number = manual_desk.number(q)
        if number:
            match |= Q(position=number)
        tracks = tracks.filter(match)
    filters = dict(disc=disc or '', show=mode, q=q, size=page_size(request.GET) if 'size' in request.GET else 25)
    # Avoid replacing the old roster scan with a full count and audio
    # existence check on every Add and continue. A bounded index probe
    # decides whether to offer whole-list totals on demand.
    deferred = request.GET.get('summary') != '1' and any(
        Track.objects.filter(edition=item).order_by('disc','position')[max(SIZES):].exists()
        for item in (base, dest) if item)
    ctx.update(library_page(request, tracks, ('disc', 'position'), filters, count=not deferred))
    ctx.update(filters=filters, reset=request.path, deferred_summary=deferred)
    for track in ctx['page']:
        track.credit = local_identity.track_artist(track)
    if deferred:
        ctx['empty_source'] = not Track.objects.filter(edition=base).exists()
    else:
        summary = totals(base)
        ctx['listed'] = summary.pop('total')
        ctx.update(empty_source=not ctx['listed'], **summary)
        if dest:
            ctx['conflicts'] = Track.objects.filter(edition=base).filter(overlap(dest)).count()
            ctx['existing'] = Track.objects.filter(edition=dest).count()
    if ctx['editing']:
        ctx['position_map'] = map_data(request, base)


def blocked():
    if Control.objects.get(pk=1).review_sweeping:
        return 'Wait for the review source scan to finish.'
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
        return 'Wait for the database restore to finish and reopen the catalog.'
    return ''


def state(base, dest):
    return [catalog.fingerprint(base), catalog.fingerprint(dest)]


def proposal(action, form, base, dest):
    data = form.cleaned_data if form else {}
    detail = dict(data={k: str(v) if isinstance(v, uuid.UUID) else v for k, v in data.items()})
    if action=='copy' and data.get('extend'):
        extra=extended_editions.proposal(base)
        if not extra or data['album']!=base.album_id or data['credit']!=base.album_artist_credit:
            raise ValueError('The proposed tracks or album group changed. Reopen the source edition.')
        detail['extra']=extra
    if action in ('create','copy'):
        detail['album_artist']=catalog.artist_plan(data['credit'],data['credit_identity'])
    if action in ('create', 'copy') and data['album']:
        group = catalog.album_group(data['album'])
        detail.update(group=group.title, group_artist=group.artist.name if group.artist else '',
                      artist_id=str(group.artist_id))
    if action in ('add', 'continue'):
        if data['recording'] and (data['recording_title'] or data['performer'] or data['performer_identity']):
            raise ValueError('Clear new recording fields before reusing a recording.')
        track = catalog.placement(base, data, {}, save=False)
        recording = track.recording
        detail.update(recording_title=recording.title, duration_ms=recording.duration_ms,
                      performer_plan=catalog.recording_plan(recording,data),
                      performer=(recording.artist.name if recording.artist else '') if data['recording']
                      else data['performer'], artist_id=str(recording.artist_id),
                      length=manual_desk.duration(recording.duration_ms))
    if action in ('copy', 'import', 'confirm'):
        summary = totals(base)
        if not summary['total']:
            raise ValueError('Add tracks before copying or confirming this list.')
        if action == 'confirm' and not summary['ready']:
            raise ValueError('Fill internal gaps first. Disc and track numbers must start at 1.')
        detail.update(summary=summary)
        if action == 'confirm':
            from django.db.models.fields.json import KT
            from .models import ReviewDecision
            # Only approvals that still need registration can be invalidated.
            # Include the count in the signed detail and repeat under the gate.
            detail['outstanding'] = (ReviewDecision.objects.alias(
                approved_edition=KT('decision__candidate__edition_uuid'))
                .filter(approved_edition=str(base.pk), decision__action='approve',
                        review__state='approved', decision__candidate__local_track_id__isnull=False,
                        review__job__result__track_id__isnull=True)
                .values('review_id').distinct().count())
    if dest:
        if Track.objects.filter(edition=base).filter(overlap(dest)).exists():
            raise ValueError('Resolve occupied positions before importing. Nothing has changed.')
        detail['existing'] = Track.objects.filter(edition=dest).count()
        # Distinct positions are guaranteed by the overlap check above.
        combined = Track.objects.filter(edition__in=[base, dest]).values('disc').annotate(
            incoming=Count('pk', filter=Q(edition=base)), retained=Count('pk', filter=Q(edition=dest)),
            last=Max('position')).order_by('disc')
        detail['result'] = list(combined)
        for disc in detail['result']:
            disc['gaps'] = disc['last'] - disc['incoming'] - disc['retained']
    return detail


def commit(request, base, dest, action, data, revisions, nonce, detail, form):
    audit = dict(source='local_catalog', actor=request.user.pk)
    key = str(dest.pk if dest else base.pk if base else nonce)
    with retention.resource_lock('native-edition:' + key), transaction.atomic():
        catalog.gate()
        if not get_user_model().objects.select_for_update().filter(
                pk=request.user.pk, is_active=True, is_staff=True).exists():
            raise ValueError('Staff access is required.')
        ids = [item.pk for item in (base, dest) if item]
        locked = {e.pk:e for e in Edition.objects.select_for_update().filter(pk__in=ids).order_by('pk')}
        if base:
            base = locked.get(base.pk)
        if dest:
            dest = locked.get(dest.pk)
        if len(locked) != len(ids) or state(base, dest) != revisions:
            raise ValueError('A tracklist changed. Reopen the workspace and review it again.')
        if dest or action in ('confirm', 'add', 'continue'):
            catalog.draft_edition((dest or base).pk)
        # Serialize changes to an explicitly reused identity through the write.
        if data.get('album'):
            if not Album.objects.select_for_update().filter(pk=data['album'], merged_into=None).exists():
                raise ValueError('The album group changed. Choose the group again.')
        if data.get('recording'):
            if not Recording.objects.select_for_update().filter(pk=data['recording']).exists():
                raise ValueError('The recording changed. Choose a recording again.')
        if detail.get('extra') and extended_editions.proposal(base,lock=True)!=detail['extra']:
            raise ValueError('The proposed tracks changed. Review the new list.')
        if proposal(action, form, base, dest) != detail:
            raise ValueError('Catalog details changed. Review the selection again.')
        scope = f'edition-workspace:{request.path}:{request.user.pk}:{request.session.session_key}'
        signing.loads(request.POST['ticket'], salt=scope + ':decision', max_age=900)
        if action == 'confirm':
            edition = base
            catalog.confirm(edition, request.user.pk, revisions[0])
            audit.update(action='confirmed', revision=revisions[0])
        elif action in ('add', 'continue'):
            edition = base
            track = catalog.placement(base, data, audit, save=True,performer_plan=detail['performer_plan'])
            audit.update(action='added', track=str(track.pk), recording=str(track.recording_id))
        else:
            if base:
                audit.update(based_on=str(base.pk), revision=revisions[0])
            if detail.get('extra'):
                audit['extended_from']=str(base.pk)
            edition = dest or catalog.new_edition(data, audit, detail['album_artist'], uuid.UUID(nonce))
            if base:
                catalog.copy_list(base, edition, audit)
                if detail.get('extra'):
                    extended_editions.append(edition,detail['extra'],audit)
            audit.update(action='extended' if dest else 'created')
        Event.objects.create(kind='local_tracklist', message='Local edition ' + audit['action'],
                             data={**audit, 'edition':str(edition.pk)})
    return edition


def workspace(request, pk, clone, target):
    base = get_object_or_404(Edition, pk=pk) if pk else None
    editing = bool(base and not clone)
    if editing and (base.local_state != 'draft' or base.album.merged_into_id):
        return catalog.reviews.conflict('This tracklist is closed. Create a separate local edition.')
    if clone and not target and request.method == 'GET' and request.GET.get('target'):
        chosen = manual_desk.identifier(request.GET['target'])
        if chosen:
            return redirect('local-import', pk=pk, target=chosen)
        return catalog.reviews.conflict('Enter a valid destination draft UUID.')
    dest = Edition.objects.filter(pk=target, local_state='draft', album__merged_into=None).first() if target else None
    if target and (not dest or target == pk):
        return catalog.reviews.conflict('Select a different, unconfirmed destination draft.')
    if request.method == 'GET':
        kind = request.GET.get('find')
        if kind in KINDS and (kind != 'draft' or clone):
            return picker(request, kind, base)
        if editing and request.GET.get('map'):
            return render(request, 'native/edition_map.html', map_data(request, base))
    notice = request.session.get('edition_notice')
    message = ''
    if editing and notice and notice[0] == str(pk):
        message = request.session.pop('edition_notice')[1]
    ctx = dict(section='albums', base=base, destination=dest, editing=editing, clone=clone,
               blocked=blocked(), back=request.path, notice=message)
    initial = {}
    default = 'import' if dest else 'copy' if clone else 'add' if editing else 'create'
    allowed = ('add', 'continue', 'confirm') if editing else (default,)
    if editing:
        initial.update(disc=manual_desk.number(request.GET.get('disc')) or 1,
                       position=manual_desk.number(request.GET.get('position')),
                       recording=request.GET.get('recording', ''))
    elif clone:
        initial.update(name=base.title, credit=base.album_artist_credit, album=base.album_id)
        if not dest:
            ctx['extra']=extended_editions.proposal(base)
            if ctx['extra'] and request.GET.get('extend')=='1':
                initial.update(name=base.title+' (Local extended edition)',extend=True)
    if not editing and not dest and request.GET.get('album'):
        try:
            group = catalog.album_group(uuid.UUID(request.GET['album']))
            initial['album'] = group.pk
            if not clone:
                initial.update(name=group.title, credit=group.artist.name if group.artist else '')
        except ValueError:
            ctx['error'] = 'Select an active album group. The previous ID was unavailable.'
            initial['album'] = request.GET['album']
    form_class = catalog.PlacementForm if editing else catalog.EditionForm
    form = form_class(initial=initial)
    revisions = state(base, dest)
    scope = f'edition-workspace:{request.path}:{request.user.pk}:{request.session.session_key}'
    nonce = str(uuid.uuid4())
    if request.method == 'POST':
        if 'ticket' not in request.POST and request.POST.get('action') != 'confirm' and not dest:
            form = form_class(request.POST)
        try:
            if ctx['blocked']:
                raise ValueError(ctx['blocked'])
            final = 'ticket' in request.POST
            if final:
                previous, nonce, action, expected = signing.loads(
                    request.POST['ticket'], salt=scope + ':decision', max_age=900)
                fields = expected['data']
            else:
                previous, nonce = signing.loads(request.POST.get('page_token', ''), salt=scope, max_age=3600)
                action = request.POST.get('action', default)
                fields = request.POST
            if action not in allowed or previous != revisions:
                raise ValueError('The edition changed. Review the current tracklist before continuing.')
            needs_fields = action not in ('confirm', 'import')
            if needs_fields and final:
                form = form_class(fields)
            if not needs_fields or form.is_valid():
                active = form if needs_fields else None
                detail = proposal(action, active, base, dest)
                if not final:
                    ticket = signing.dumps([revisions, nonce, action, detail],
                                           salt=scope + ':decision', compress=True)
                    ctx.update(ticket=ticket, detail=detail, action=action, label=ACTIONS[action])
                    return render(request, 'native/edition_review.html', ctx)
                if detail != expected or request.POST.get('agree') != 'yes':
                    raise ValueError('The preview changed or was not confirmed. Review it again.')
                data = active.cleaned_data if active else {}
                edition = commit(request, base, dest, action, data, revisions, nonce, detail, active)
                if action == 'confirm':
                    return redirect('album', pk=edition.pk)
                url = reverse('local-tracklist', args=[edition.pk])
                notice = 'Draft created. Attach audio separately through Reviews.'
                if action in ('add', 'continue'):
                    disc, pos = data['disc'], data['position']
                    notice = f'Added disc {disc}, track {pos}.'
                    params = dict(disc=disc, start=pos)
                    if action == 'continue':
                        # Skip occupied positions without assuming a final count.
                        following = pos + 1
                        for n in Track.objects.filter(edition=edition, disc=disc, position__gt=pos).order_by(
                                'position').values_list('position', flat=True).iterator():
                            if n != following:
                                break
                            following += 1
                        if following <= 65535:
                            params.update(position=following, start=following)
                    url += '?' + urlencode(params) + ('#add' if action == 'continue' else '#tracks')
                elif clone:
                    notice = f"Copied {detail['summary']['total']} placements. No audio was transferred."
                    if detail.get('extra'):
                        notice+=f" Added {len(detail['extra'])} local positions. The source reviews are still open."
                request.session['edition_notice'] = [str(edition.pk), notice]
                return redirect(url)
        except (signing.BadSignature, IntegrityError):
            ctx['error'] = 'Expired or already applied. Reopen the catalog to check the current state.'
        except ValueError as exc:
            ctx['error'] = str(exc)
    if base:
        directory(request, base, dest, ctx)
    if not dest:
        field = 'recording' if editing else 'album'
        ident = manual_desk.identifier(form[field].value())
        if ident:
            rows = Recording.objects if editing else Album.objects.filter(merged_into=None)
            ctx['selected'] = rows.select_related('artist').filter(pk=ident).first()
    ctx.update(form=form, default=default, page_token=signing.dumps([revisions, nonce], salt=scope))
    return render(request, 'native/local_tracklist.html', ctx)
