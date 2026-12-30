"""Explicit same-folder searches. These requests can append evidence, never decisions."""
from itertools import islice

from django.core import signing
from django.db import transaction
from django.shortcuts import redirect, render

from . import group_approval as desk, identity, reviews
from .configuration import effective
from .models import Control, Event, Location, ReviewCandidate


class SourceUnavailable(Exception):
    """Leave missing, changed and unreadable sources for the ordinary review sweep."""


def eligible(cases):
    return cases.filter(job__step='identity_review', job__result__analysis__has_keys=['tags', 'technical'])


def versions(cases):
    return cases.order_by('pk').values_list(
        'pk', 'updated_at', 'job_id', 'job__updated_at', 'job__generation', 'job__signature',
        'job__location_id', 'job__location__relative_path', 'job__location__generation',
        'job__location__signature', 'held_location_id', 'held_location__generation',
        'held_location__signature')


def scope(loc, prefix):
    return desk.digest([loc.pk, loc.root, loc.role, prefix, loc.generation, loc.signature])


def invitation(request, release, origin, loc, prefix, cases, page):
    query = eligible(cases)
    visible = {str(v[0]): desk.digest(v) for v in versions(query.filter(pk__in=[r['pk'] for r in page]))}
    for case in page:
        case['addable'] = str(case['pk']) in visible
    if not visible and not query.exists():
        return ''
    return signing.dumps([scope(loc, prefix), visible],
                         salt=desk.salt(request, release, 'invite.' + origin), compress=True)


def preview(request, release, ctx, config):
    post = request.POST
    origin = ctx['origin']
    if len(post.getlist('folder_token')) != 1 or len(post.getlist('mode')) != 1:
        raise desk.Changed
    expected, visible = signing.loads(post['folder_token'],
        salt=desk.salt(request, release, 'invite.' + origin), max_age=1800)
    loc, prefix, cases = desk.folder_scope(release, origin)
    if scope(loc, prefix) != expected:
        raise desk.Changed
    mode = post['mode']
    selected = [] if mode == 'all' else post.getlist('files') if mode == 'selected' else [mode]
    if mode != 'all' and (not selected or len(set(selected)) != len(selected)
                          or any(pk not in visible for pk in selected)):
        raise desk.Changed
    qs = eligible(cases)
    if selected:
        qs = qs.filter(pk__in=selected)
    # Stream version stamps. The ticket carries one digest per batch, no source paths.
    chunks, names, total = [], [], 0
    stream = versions(qs).iterator(chunk_size=250)
    while batch := list(islice(stream, desk.LIMIT)):
        if selected and any(visible[str(v[0])] != desk.digest(v) for v in batch):
            raise desk.Changed
        if not chunks:
            names = [v[7][len(prefix):] for v in batch]
        chunks.append([len(batch), desk.digest(batch)])
        total += len(batch)
    if not total or (selected and total != len(selected)):
        raise desk.Changed
    ticket = signing.dumps([desk.digest(config), expected, selected, chunks],
                           salt=desk.salt(request, release, 'add.' + origin), compress=True)
    return render(request, 'native/group_folder.html', dict(ctx, names=names, total=total,
                  whole=not selected, folder=prefix[:-1] or 'Top level', folder_ticket=ticket))


def current_batch(release, origin, expected, selected, size, stamp, *, lock=False):
    loc, prefix, cases = desk.folder_scope(release, origin)
    if scope(loc, prefix) != expected:
        raise desk.Changed
    query = eligible(cases)
    if selected:
        query = query.filter(pk__in=selected)
    items = list(versions(query)[:size])
    if desk.digest(items) != stamp:
        raise desk.Changed
    ids = [v[0] for v in items]
    rows = desk.pending_rows(ids, lock=lock)
    if lock:
        Location.objects.select_for_update().get(pk=loc.pk)
        loc, prefix, cases = desk.folder_scope(release, origin)
        if scope(loc, prefix) != expected or desk.digest(list(versions(eligible(cases).filter(pk__in=ids)))) != stamp:
            raise desk.Changed
    return rows


def source_stamp(row):
    return desk.digest([row.job.result, desk.location_state(row.job.location),
                        desk.location_state(row.held_location)])


def save_batch(request, release, rows, options, origin):
    for row in rows:
        choices = options[row.pk]
        ReviewCandidate.objects.bulk_create(
            [ReviewCandidate(review=row, evidence=c, score=c['score']) for c in choices],
            batch_size=250)
        Event.objects.create(job=row.job, kind='group_lookup', message='Folder release search',
            data={'actor':request.user.pk, 'review':str(row.pk), 'origin':origin,
                  'release':release, 'added':len(choices)})


def add(request, release, ctx):
    saved = 0
    origin = ctx['origin']
    problem = 'The folder, selection or review changed, or the request expired. Refresh and select eligible files again.'
    source_problem = ('A source could not be verified. Pending sources are being checked. '
                      'Wait for the scan to finish before making another decision.')
    try:
        if not origin or desk.paused(Control.objects.get(pk=1)):
            raise desk.Changed
        config = effective()
        post = request.POST
        if 'folder_ticket' not in post:
            return preview(request, release, ctx, config)
        if len(post.getlist('folder_ticket')) != 1 or 'folder_token' in post:
            raise desk.Changed
        def ticket():
            return signing.loads(post['folder_ticket'], salt=desk.salt(request, release, 'add.' + origin),
                                 max_age=900)
        signature, expected, selected, chunks = ticket()
        if signature != desk.digest(config):
            raise desk.Changed
        try:
            manifest = identity.release_detail(config, release)
            if not manifest:
                raise ValueError
        except (ValueError, OSError):
            problem = 'A complete release tracklist is unavailable. Check MusicBrainz status and try again later.'
            raise desk.Changed
        for size, stamp in chunks:
            ticket()
            if desk.paused(Control.objects.get(pk=1)) or effective() != config:
                raise desk.Changed
            args = (release, origin, expected, selected, size, stamp)
            rows = current_batch(*args)
            options = {}
            for row in rows:
                try:
                    choices, _, _ = identity.candidates(config, row.job.result['analysis'],
                        extra_release=release, validated_release=manifest)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    problem = 'Analysis is incomplete. Open Review Audio for the affected files.'
                    raise desk.Changed
                if not choices:
                    raise desk.Changed
                options[row.pk] = choices
            observations=reviews.sources_current(rows,config)
            if not observations:
                raise SourceUnavailable
            with transaction.atomic():
                control = Control.objects.select_for_update().get(pk=1)
                if desk.paused(control) or not reviews.staff_current(request.user,config):
                    raise desk.Changed
                locked = current_batch(*args, lock=True)
                # Discovery can clear present without changing a folder
                # version. Check the actual verified source before rejecting
                # other changes to the job or its unused fallback locations.
                if not reviews.sources_locked(locked, observations):
                    raise SourceUnavailable
                if any(source_stamp(r) != source_stamp(old) for r, old in zip(locked, rows)):
                    raise desk.Changed
                ticket()
                save_batch(request, release, locked, options, origin)
            saved += size
        request.session['folder_added'] = [release, origin, saved]
        return redirect(ctx['directory_url'] + '&recount=1')
    except (Location.DoesNotExist, SourceUnavailable):
        # Persist the sweep after this batch rolls back. Earlier batches
        # already committed. Only the sweep can mark a source missing.
        reviews.begin_source_sweep()
        problem = source_problem
    except (desk.Changed, signing.BadSignature):
        pass
    return render(request, 'native/group_folder.html', dict(ctx, problem=problem, saved=saved), status=409)
