"""Release Desk. Only an explicit, signed set of placements can be committed."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.db.models import Count, Exists, OuterRef
from django.db.models.fields.json import KT
from django.http import HttpResponseForbidden, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from . import acoustid, identity, review_comparison, reviews
from .configuration import effective
from .pagination import page as keyset_page
from .library_browse import library_page, page_size
from .models import (Control, Event, Job, Location, MaintenanceEvent, Review,
                     ReviewCandidate, ReviewDecision)

LIMIT = 25


class Changed(Exception):
    """The requested selection no longer matches what the operator saw."""


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def salt(request, release, stage):
    return f'group.{stage}.{release}.{request.user.pk}.{request.session.session_key}'


def context(request, release):
    inbox = request.GET.get('inbox', '') if reviews.inbox_query(request) else ''
    params = {'inbox': inbox} if inbox else {}
    try:
        origin = str(UUID(request.GET.get('origin', '')[:64]))
    except ValueError:
        origin = ''
    if request.method in ('GET', 'HEAD') and 'origin' not in request.GET:
        # Older release-only bookmarks have an unambiguous origin with one review.
        ids = list(ReviewCandidate.objects.filter(
            review__state='pending', evidence__release_id=release
        ).order_by().values_list('review_id', flat=True).distinct()[:2])
        if len(ids) == 1:
            origin = str(ids[0])
    if origin:
        params['origin'] = origin
    query = '?' + urlencode(params) if params else ''
    return dict(section='reviews', release_id=release, inbox=inbox, origin=origin,
                inbox_url=reviews.inbox_url(request, recount=True),
                directory_url=reverse('review-group', args=[release]) + query,
                action_url=reverse('approve-review-group', args=[release]) + query)


def paused(control):
    if control.review_sweeping:
        return 'Checking pending sources. Reload when the scan finishes.'
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
        return 'Database restore pending or running. Reopen Reviews after restore.'
    return ''


def position_map(matches, filters, selected):
    # Count files, even when several providers or searches repeat a suggestion.
    groups = matches.annotate(d=KT('evidence__disc'), t=KT('evidence__position')).values(
        'd', 't').annotate(files=Count('review_id', distinct=True)).order_by()
    counts = {}
    for group in groups:
        key = position({'disc': group['d'], 'position': group['t']})
        if key:
            counts[key] = group['files']
    discs = defaultdict(list)
    for (disc, track), count in sorted(counts.items()):
        slot = f'{disc}-{track}'
        url = '?' + urlencode(dict(filters, slot=slot)) + '#directory'
        discs[disc].append(dict(track=track, count=count, url=url, slot=slot,
                                active=selected == slot))
    return dict(discs), counts


def location_state(loc):
    if loc:
        return [loc.pk, loc.root, loc.role, loc.relative_path, loc.asset_id,
                loc.present, loc.generation, loc.signature, loc.track_id]


def position(evidence):
    try:
        raw = str(evidence['disc']), str(evidence['position'])
        if not all(n.isascii() and n.isdigit() and not n.startswith('0') for n in raw):
            return None
        disc, track = map(int, raw)
        if disc > 0 and track > 0:
            return disc, track
    except (ValueError, TypeError, KeyError, OverflowError):
        pass


def complete(evidence):
    if 'local_track_id' in evidence or not position(evidence):
        return False
    try:
        return all(UUID(str(evidence[key])).int for key in ('track_id', 'recording_id'))
    except (KeyError, ValueError):
        return False


def tracklist(config, release):
    """Read only a validated, unexpired release. Never reconstruct it from suggestions."""
    try:
        manifest = identity.release_detail(config, release, cache_only=True)
    except (ValueError, OSError):
        return {}
    if not manifest:
        return {}
    return {f"{m['position']}-{t['position']}": (t['id'], t['recording']['id'])
            for m in sorted(manifest['media'], key=lambda m: m['position'])
            for t in sorted(m['tracks'], key=lambda t: t['position'])}


def recommend(row, scores, roster):
    """Display-only ranking. Require independent corroboration for bulk selection."""
    strong = []
    acoustic = {mid for mid, score in scores.items() if score >= .8}
    for c in row.options:
        ev = c.evidence
        c.acoustic_conflict = bool(acoustic - {ev.get('recording_id')})
        c.roster_conflict = bool(roster and roster.get(c.coord) != (ev.get('track_id'), ev.get('recording_id')))
        c.warning |= c.acoustic_conflict or c.roster_conflict
        fields = set(ev.get('matched_fields') or ())
        c.support = (4 * int('tracknumber' in fields) + 2 * int('discnumber' in fields)
                     + 4 * int('title' in fields) + 2 * int('artist' in fields)
                     + 5 * int(bool(ev.get('placement_match'))) + 3 * int(bool(ev.get('recording_match')))
                     + 3 * int((c.acoustic_score or 0) >= .8)
                     + 2 * int(c.delta is not None and c.delta <= 2000)
                     - len(c.conflicts) - len(ev.get('filename_conflicts') or ())
                     - 4 * int(c.acoustic_conflict or c.roster_conflict))
        if (c.allowed and roster and not c.warning and ev.get('eligible')
                and c.delta is not None and c.delta <= 2000
                and {'title', 'artist', 'tracknumber', 'discnumber'} <= fields):
            strong.append(c)
    ranked = sorted((c for c in row.options if c.allowed), key=lambda c: -c.support)
    row.suggestion = None
    if ranked and ranked[0].support > 0 and (len(ranked) == 1 or ranked[0].support > ranked[1].support):
        row.suggestion = ranked[0]
    row.strong = bool(len(strong) == 1 and row.suggestion is strong[0])
    row.warning = row.suggestion.warning if row.suggestion else any(c.warning for c in row.options)
    if row.suggestion:
        best = row.suggestion
        row.concerns = list(best.conflicts)
        if best.evidence.get('filename_conflicts'):
            row.concerns.append('Filename')
        if best.acoustic_conflict:
            row.concerns.append('AcoustID recording')
        if best.roster_conflict:
            row.concerns.append('Release tracklist')
    row.tracks = sorted(ranked, key=lambda c: (position(c.evidence), c.pk))


def prepare(rows, release, *, counts=None, lock=False, roster=None):
    candidates = ReviewCandidate.objects.filter(
        review_id__in=[r.pk for r in rows], evidence__release_id=release)
    if lock:
        candidates = candidates.select_for_update()
    grouped = defaultdict(list)
    for candidate in candidates.order_by(*review_comparison.RANKING):
        grouped[candidate.review_id].append(candidate)

    counts = counts or {}
    for row in rows:
        job = row.job
        loc = job.location
        row.folder, _, row.filename = (loc.relative_path if loc else '').rpartition('/')
        row.filename = row.filename or str(row.pk)
        row.block = ''
        unavailable = (not loc or not loc.present or loc.generation != job.generation
                       or loc.signature != job.signature)
        if job.state != 'review':
            row.block = 'Job changed. Reload Reviews.'
        elif unavailable and (job.kind == 'adopt' or
                              not (row.held_location_id or job.result.get('track_id'))):
            row.block = 'Source changed or unavailable. Open Review Audio.'
        analysis = job.result.get('analysis') or {}
        tags = review_comparison.visible_tags(analysis)
        row.source = {k: identity.first(tags, k) for k in ('artist', 'title', 'discnumber', 'tracknumber')}
        row.technical = analysis.get('technical') or {}
        scores = acoustid.evidence(analysis.get('acoustid'))['scores']
        row.options = grouped[row.pk]
        placements = set()
        for candidate in row.options:
            review_comparison.explain(candidate, analysis, scores)
            candidate.warning = bool(candidate.conflicts or candidate.evidence.get('filename_conflicts'))
            valid = complete(candidate.evidence)
            candidate.allowed = not row.block and valid
            keys = review_comparison.PROVIDER_KEYS + review_comparison.POSITIONS
            placements.add(tuple(candidate.evidence[k] for k in keys) if valid else candidate.pk)
            coord = position(candidate.evidence)
            candidate.shared = counts.get(coord, 0) > 1
            candidate.coord = ''
            if coord:
                candidate.coord = f'{coord[0]}-{coord[1]}'
        recommend(row, scores, roster)
        row.placement_count = len(placements)
        row.multiple = row.placement_count > 1
        row.stamp = digest([reviews.version(row, job), row.state, row.reason,
                            job.kind, job.step, job.state, job.signature, job.generation,
                            job.result, location_state(loc), location_state(row.held_location),
                            [(c.pk, c.score, c.evidence) for c in row.options]])
        row.shared = any(c.shared for c in row.options)


def folder_scope(release, origin):
    # Resolve the original location from a review with this release on record.
    # Keep it available after that review is approved. Never accept a path from GET.
    sources = ReviewCandidate.objects.filter(
        review_id=origin, evidence__release_id=release).values('review__job__location_id')
    loc = Location.objects.filter(pk__in=sources).only('relative_path', 'role', 'root', 'generation', 'signature').first()
    if not loc or not loc.relative_path:
        raise Changed
    folder, slash, _ = loc.relative_path.rpartition('/')
    prefix = folder + slash
    # Exclude every release match, including other pages and filtered-out rows.
    cases = reviews.folder_cases(loc, prefix).filter(~Exists(
        ReviewCandidate.objects.filter(review_id=OuterRef('pk'), evidence__release_id=release)))
    return loc, prefix, cases


def folder_context(request, release, origin, filters):
    from .group_folder import invitation
    try:
        loc, prefix, cases = folder_scope(release, origin)
    except Changed:
        return {'folder_unavailable': True}
    params = QueryDict(urlencode(filters), mutable=True)
    for key in ('cursor', 'siblings_cursor'):
        params[key] = request.GET.get(key, '')[:4096]
    page = keyset_page(cases, request, ('-created_at', 'pk'), size=25,
                       param='siblings_cursor', query_params=params)
    for case in page:
        case['filename'] = case['job__location__relative_path'][len(prefix):]
    token = invitation(request, release, origin, loc, prefix, cases, page) if request.user.is_staff else ''
    return dict(source_folder=prefix[:-1] or 'Top level', siblings=page, folder_token=token)


def directory(request, release):
    ctx = context(request, release)
    blocked = paused(Control.objects.get(pk=1))
    q = request.GET.get('q', '').replace('\x00', '').strip()[:300]
    size = page_size(request.GET) if 'size' in request.GET else 25
    filters = dict(q=q, size=size, inbox=ctx['inbox'])
    if ctx['origin']:
        filters['origin'] = ctx['origin']
    matches = ReviewCandidate.objects.filter(review__state='pending', evidence__release_id=release)
    if q:
        matches = matches.filter(review__job__location__relative_path__icontains=q)
    parts = request.GET.get('slot', '').split('-')
    selected = position(dict(zip(('disc', 'position'), parts))) if len(parts) == 2 else None
    slot = f'{selected[0]}-{selected[1]}' if selected else ''
    ctx.update(clear_slot='?' + urlencode(filters) + '#directory', slot=slot)
    discs, counts = position_map(matches, filters, slot)
    if selected:
        matches = matches.annotate(d=KT('evidence__disc'), t=KT('evidence__position')).filter(
            d=parts[0], t=parts[1])
        filters['slot'] = slot
    qs = Review.objects.filter(state='pending', pk__in=matches.values('review_id')).select_related(
        'job__location', 'held_location')
    ctx.update(library_page(request, qs, ('-created_at', 'pk'), filters))
    rows = list(ctx['page'])
    if ctx['origin'] and not blocked:
        ctx.update(folder_context(request, release, ctx['origin'], filters))
    config = effective()
    roster = tracklist(config, release)
    prepare(rows, release, counts=counts, roster=roster)
    ctx.update(roster=roster, strong_count=sum(r.strong for r in rows))
    first = next((c for row in rows for c in row.options), None)
    if not first:
        first = ReviewCandidate.objects.filter(
            review__state='pending', evidence__release_id=release).first()
        if first:
            review_comparison.explain(first, {}, {})
    eligible = {str(r.pk): r.stamp for r in rows if any(c.allowed for c in r.options)}
    token = ''
    if request.user.is_staff and not blocked and eligible:
        token = signing.dumps([digest(config), eligible],
                              salt=salt(request, release, 'page'), compress=True)
    added = request.session.get('folder_added')
    if added and added[:2] == [release, ctx['origin']]:
        ctx['added'] = request.session.pop('folder_added')[2]
    notice = request.session.get('group_result')
    approved = 0
    if notice and notice[0] == release and not q and not slot:
        approved = request.session.pop('group_result')[1]
    ctx.update(rows=rows, q=q, blocked=blocked, token=token, discs=discs,
               album=first.visible_text if first else None, approved=approved,
               multiple=sum(r.multiple for r in rows), warnings=sum(r.warning for r in rows))
    return render(request, 'native/review_group.html', ctx)


def selection(request, release, config, roster):
    post = request.POST
    final = 'ticket' in post
    key = 'ticket' if final else 'page_token'
    if len(post.getlist(key)) != 1 or (final and 'page_token' in post):
        raise Changed
    signature, payload = signing.loads(
        post[key], salt=salt(request, release, 'confirm' if final else 'page'),
        max_age=900 if final else 1800)
    if signature != digest(config):
        raise Changed
    if final:
        if any(k.startswith('candidate_') for k in post):
            raise Changed
        if not isinstance(payload, list) or len(payload) != 2:
            raise Changed
        choices, snapshot = payload
        if snapshot != digest(roster):
            raise Changed
        return choices, True
    choices = {}
    for field in post:
        if not field.startswith('candidate_'):
            continue
        rid = field[10:]
        if len(post.getlist(field)) != 1:
            raise Changed
        value = post[field]
        if value:
            if rid not in payload or len(choices) >= LIMIT:
                raise Changed
            choices[rid] = [value, payload[rid]]
    return choices, False


def pending_rows(choices, *, lock=False):
    if not 1 <= len(choices) <= LIMIT:
        raise Changed
    qs = Review.objects.filter(pk__in=choices, state='pending')
    if lock:
        expected = dict(qs.values_list('id', 'job_id'))
        jobs = list(Job.objects.select_for_update().filter(pk__in=expected.values()).order_by('pk'))
        locked = list(qs.select_for_update().order_by('pk'))
        if any(expected.get(r.pk) != r.job_id for r in locked) or len(jobs) != len(choices):
            raise Changed
        locations = {j.location_id for j in jobs} | {r.held_location_id for r in locked}
        list(Location.objects.select_for_update().filter(pk__in=locations).order_by('pk'))
    rows = list(qs.select_related('job__location', 'held_location').order_by('pk'))
    if len(rows) != len(choices) or len({r.job_id for r in rows}) != len(rows):
        raise Changed
    return rows


def resolve(release, choices, *, lock=False, roster=None):
    rows = pending_rows(choices, lock=lock)
    prepare(rows, release, lock=lock, roster=roster)
    for row in rows:
        cid, stamp = choices[str(row.pk)]
        row.chosen = next((c for c in row.options if str(c.pk) == cid and c.allowed), None)
        if not row.chosen or row.stamp != stamp:
            raise Changed
    return rows


def save(request, release, rows):
    for row in rows:
        job = row.job
        ReviewDecision.objects.create(review=row, actor=request.user, decision={
            'action': 'approve', 'candidate': row.chosen.evidence, 'group_release': release})
        row.state = 'approved'
        row.save(update_fields=['state', 'updated_at'])
        job.state = 'queued'
        job.finished_at = None
        job.retry_baseline = job.attempts
        job.step = 'review_retry'
        job.available_at = timezone.now()
        job.save(update_fields=['state', 'finished_at', 'retry_baseline', 'step',
                                'available_at', 'updated_at'])
        Event.objects.create(job=job, kind='review_decision', message='Explicit grouped approval',
                             data={'actor': request.user.pk, 'release': release})


def approve(request, release):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    ctx = context(request, release)
    if 'load_roster' in request.POST:
        if not paused(Control.objects.get(pk=1)):
            try:
                if identity.release_detail(effective(), release):
                    return redirect(ctx['directory_url'])
            except (OSError, ValueError):
                pass
        return render(request, 'native/group_folder.html', dict(ctx, saved=0, lookup=True,
                      problem='Tracklist unavailable. Check provider status and maintenance before retrying.'), status=409)
    if 'folder_token' in request.POST or 'folder_ticket' in request.POST:
        from .group_folder import add
        return add(request, release, ctx)
    template = 'native/review_group_confirm.html'
    try:
        if paused(Control.objects.get(pk=1)):
            raise Changed
        config = effective()
        roster = tracklist(config, release)
        choices, final = selection(request, release, config, roster)
        rows = resolve(release, choices, roster=roster)
        if not final:
            counts = Counter(r.chosen.coord for r in rows)
            for row in rows:
                row.copies = counts[row.chosen.coord]
            covered = {r.chosen.coord for r in rows if not r.chosen.roster_conflict}
            ctx.update(rows=rows, roster=roster, covered=len(covered),
                       missing=[slot for slot in roster if slot not in covered],
                       ticket=signing.dumps(
                [digest(config), [choices, digest(roster)]], salt=salt(request, release, 'confirm'), compress=True))
            return render(request, template, ctx)
        # Audio reads stay outside the write transaction.
        try:
            current = reviews.sources_current(rows, config)
        except Location.DoesNotExist:
            current = False
        with transaction.atomic():
            control = Control.objects.select_for_update().get(pk=1)
            if paused(control) or effective() != config:
                raise Changed
            if not get_user_model().objects.select_for_update().filter(
                    pk=request.user.pk, is_active=True, is_staff=True).exists():
                raise Changed
            rows = resolve(release, choices, lock=True, roster=roster)
            # A slow source read must not extend confirmation validity.
            selection(request, release, config, tracklist(config, release))
            if not current:
                return reviews.missing(config, request)
            save(request, release, rows)
    except (signing.BadSignature, Changed):
        return render(request, template, dict(ctx, stale=True), status=409)
    request.session['group_result'] = [release, len(rows)]
    return redirect(ctx['directory_url'] + ('&' if '?' in ctx['directory_url'] else '?') + 'recount=1')
