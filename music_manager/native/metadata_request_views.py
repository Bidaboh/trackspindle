"""Staff metadata request control center; existing services own every mutation."""
from datetime import datetime, timezone as utc
from hashlib import sha256
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from . import live_status, metadata_requests
from .configuration import effective
from .models import Artist, Control, Edition, MetadataRequest, MetadataRequestItem, MetadataRequestTask, Track
from .pagination import page as keyset_page

MODES = {'enrich': 'Enrich catalog only', 'apply': 'Apply existing catalog metadata', 'enrich_apply': 'Enrich, then apply'}
SCOPES = {'track': 'Track', 'edition': 'Album edition', 'artist': 'Artist', 'library': 'Managed library'}
STATES = ('queued', 'running', 'succeeded', 'partial', 'failed', 'stopped', 'held')
OUTCOMES = ('pending', 'succeeded', 'partial', 'failed', 'skipped', 'stopped')
ITEM_KINDS = {'track': 'Track', 'edition': 'Edition', 'artist': 'Artist lookup'}
TASK_KINDS = {'enrich': 'Enrich track', 'apply': 'Apply metadata', 'artist': 'Enrich artist', 'share': 'Refresh existing share'}
TASK_OUTCOMES = ('planned', 'active', 'succeeded', 'failed', 'blocked', 'review', 'cancelled', 'superseded', 'skipped')
PHASES = {'ready': 'Ready for dispatch', 'open': 'Finding edition tracks', 'artist_wait': 'Waiting for artist lookup',
          'enrich_wait': 'Waiting for enrichment', 'plan_apply': 'Planning managed groups',
          'apply_wait': 'Applying metadata', 'share_wait': 'Waiting for share refresh', 'done': 'Finished'}
SIZES = (25, 50, 100, 200)
ISSUES = ('partial', 'failed', 'skipped', 'stopped')


def options(values):
    return [(v, v.replace('_', ' ').capitalize()) for v in values]


def pick(data, key, allowed, default=''):
    value = data.get(key, default)
    return value if value in allowed else default


def page_size(data):
    try:
        value = int(data.get('size', 50))
    except (TypeError, ValueError):
        value = 50
    return value if value in SIZES else 50


def list_filters(data):
    return {'state': pick(data, 'state', STATES), 'scope': pick(data, 'scope', SCOPES),
            'mode': pick(data, 'mode', MODES), 'size': page_size(data)}


def canonical_params(filters, data):
    params = QueryDict(urlencode(filters), mutable=True)
    cursor = data.get('cursor', '')
    if cursor and len(cursor) <= 4096:
        params['cursor'] = cursor
    return params


def history_return(raw):
    data = QueryDict(raw[:8192])
    return canonical_params(list_filters(data), data).urlencode()


def history_url(raw):
    return reverse('metadata-requests') + ('?' + history_return(raw) if raw else '')


def request_rows():
    return MetadataRequest.objects.select_related('track', 'edition', 'artist').only(
        'id', 'scope', 'mode', 'refresh_share', 'restart_failed', 'state', 'expanded', 'counts',
        'details', 'created_at', 'updated_at', 'finished_at', 'track__title', 'edition__title', 'artist__name')


def project(req):
    """Persisted track counters, not a final selection estimate or job count."""
    req.mode_label = MODES.get(req.mode, 'Unknown action')
    req.scope_label = SCOPES.get(req.scope, 'Unknown scope')
    req.subject_label = (req.track.title if req.track_id else req.edition.title if req.edition_id
                         else req.artist.name if req.artist_id else 'Managed library')
    req.is_active = req.state in metadata_requests.ACTIVE
    req.discovered = req.counts.get('track_discovered', 0)
    req.track_metrics = [(value, value.capitalize(), req.counts.get('track_' + value, 0))
                         for value in ('succeeded', *ISSUES)]
    req.resolved = sum(count for _, _, count in req.track_metrics)
    req.pending_tracks = max(0, req.discovered - req.resolved)
    req.succeeded_tracks = req.counts.get('track_succeeded', 0)
    req.issue_tracks = sum(count for value, _, count in req.track_metrics if value in ('partial', 'failed', 'skipped'))
    req.stopped_tracks = req.counts.get('track_stopped', 0)
    req.progress_segments = []
    accumulated = 0
    for value, _, count in req.track_metrics:
        before = min(100, accumulated * 100 // req.discovered) if req.discovered else 0
        accumulated += count
        after = min(100, accumulated * 100 // req.discovered) if req.discovered else 0
        req.progress_segments.append((value, after - before))
    req.selection_label = ('Selection finished' if req.expanded else 'Selection stopped before completion'
                           if req.state == 'stopped' else 'Selection ended before completion'
                           if not req.is_active else 'Waiting to find tracks' if req.state == 'queued'
                           else 'Still finding tracks')
    req.other_outcomes = [(kind_label, value.capitalize(), req.counts.get(kind + '_' + value, 0))
                          for kind, kind_label in (('artist', 'Artist lookup'), ('edition', 'Edition'))
                          for value in ('succeeded', *ISSUES) if req.counts.get(kind + '_' + value, 0)]
    return req


def sampled_page(request, qs, filters, order, live, *, count=True):
    """Numbered signed nearby cursors with paced counts, never recount in a live poll."""
    params = canonical_params(filters, request.GET)
    page = keyset_page(qs, request, order, size=filters['size'], numbered=True, query_params=params)
    key = sha256((request.path + '?' + urlencode(filters)).encode()).hexdigest()
    samples = request.session.get('metadata_count_samples', {})
    sample = samples.get(key)
    now = timezone.now().timestamp()
    if count and not live and (not sample or now - sample['at'] > 60 or request.GET.get('recount') == '1'):
        sample = {'history': qs.count(), 'at': now}
        samples = {k: v for k, v in samples.items() if k != key}
        samples[key] = sample
        request.session['metadata_count_samples'] = dict(list(samples.items())[-8:])
    total = sample['history'] if sample else None
    pages = max(1, (total + filters['size'] - 1) // filters['size']) if total is not None else None
    stats = {'history': total, 'pages': pages,
             'sampled_at': datetime.fromtimestamp(sample['at'], tz=utc.utc) if sample else None,
             'stale': bool(sample and now - sample['at'] > 60)}
    nearby = [{'number': n, 'url': url} for n, url in page.nearby
              if n == page.number or pages is None or n <= pages or n == page.number + 1 and page.next_url]
    # Use the shared delta pager normalization (signed anchors, not token timestamps).
    return {'page': page, 'sample': stats, 'nearby': nearby, 'numbered_pager': True,
            'recount_url': '?' + params.urlencode() + '&recount=1', 'sizes': SIZES, 'params': params}


def dispatch_context(config):
    running = request_rows().filter(state='running').first()
    return {'dispatching': project(running) if running else None,
            'waiting': MetadataRequest.objects.filter(state='queued').exists(),
            'paused': Control.objects.filter(pk=1, paused=True).exists(),
            'writes': config['MEDIA_WRITE_ENABLED']}


@login_required
@require_safe
@never_cache
def index(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    live = live_status.requested(request)
    filters = list_filters(request.GET)
    qs = request_rows()
    for key in ('state', 'scope', 'mode'):
        if filters[key]:
            qs = qs.filter(**{key: filters[key]})
    context = sampled_page(request, qs, filters, ('-created_at', 'pk'), live)
    for row in context['page']:
        project(row)
    context.update(filters=filters, states=options(STATES), scopes=SCOPES.items(), modes=MODES.items(),
                   back=context['params'].urlencode(), section='metadata_requests', **dispatch_context(effective()))
    if live:
        return live_status.response(request, [
            ('metadata-dispatch', 'native/metadata_dispatch.html', context, None),
            ('metadata-history', 'native/metadata_history.html', context, None),
            ('pager', 'native/metadata_pager.html', context, None)])
    return render(request, 'native/metadata_requests.html', context)


def choose_subject(request, scope):
    """Catalog-only bounded subject choice; no media probes or request creation."""
    query = request.GET.get('q', '').strip()[:512]
    model = {'artist': Artist, 'edition': Edition, 'track': Track}[scope]
    qs = model.objects.all()
    if scope == 'artist':
        qs = qs.filter(merged_into__isnull=True)
    elif scope == 'track':
        qs = qs.select_related('edition')
    try:
        pk = UUID(query)
    except ValueError:
        pk = None
    if pk:
        qs = qs.filter(pk=pk)
    elif len(query) >= 3:
        if scope == 'artist':
            qs = qs.filter(name__icontains=query)
        elif scope == 'edition':
            qs = qs.filter(Q(title__icontains=query) | Q(album_artist_credit__icontains=query))
        else:
            qs = qs.filter(title__icontains=query)
    else:
        qs = qs.none()
    filters = {'choose': scope, 'q': query, 'size': page_size(request.GET)}
    context = sampled_page(request, qs, filters, ('pk',), False, count=len(query) >= 3)
    context.update(scope=scope, scope_label=SCOPES[scope], query=query, size=filters['size'], section='metadata_requests')
    return render(request, 'native/metadata_request_choose.html', context)


@login_required
@require_http_methods(['GET', 'POST'])
@never_cache
def launch(request, scope='library', pk=None):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if request.method == 'GET' and scope == 'library' and pk is None and request.GET.get('choose') in ('track', 'edition', 'artist'):
        return choose_subject(request, request.GET['choose'])
    try:
        subject = metadata_requests.subject(scope, pk)
    except ObjectDoesNotExist:
        raise Http404
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)
    config = effective()
    error = ''
    data = request.POST if request.method == 'POST' else request.GET
    mode = data.get('mode', 'enrich')
    refresh_share = data.get('refresh_share') == '1'
    restart_failed = data.get('restart_failed') == '1'
    if request.method == 'POST':
        if getattr(request, 'confirmed_action', None) != 'START REQUEST':
            error = 'Review and confirm the selected action first.'
        else:
            try:
                req, created = metadata_requests.create(scope, pk, mode, refresh_share, restart_failed,
                    request.user.pk, effective(), report_created=True)
                request.session['metadata_request_notice'] = {'id': str(req.pk), 'created': created}
                return redirect('metadata-request', pk=req.pk)
            except (ValueError, ObjectDoesNotExist) as exc:
                error = str(exc)
    if mode not in MODES or not config['MEDIA_WRITE_ENABLED'] and request.method == 'GET':
        mode = 'enrich'
    return render(request, 'native/metadata_request_new.html', {
        'subject': subject, 'scope': scope, 'scope_label': SCOPES[scope], 'modes': MODES.items(),
        'mode': mode, 'refresh_share': refresh_share, 'restart_failed': restart_failed,
        'writes': config['MEDIA_WRITE_ENABLED'], 'error': error, 'section': 'metadata_requests'},
        status=400 if error else 200)


@login_required
@require_safe
@never_cache
def detail(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    live = live_status.requested(request)
    req = project(get_object_or_404(request_rows(), pk=pk))
    tab = pick(request.GET, 'tab', ('outcomes', 'jobs'), 'outcomes')
    back = history_return(request.GET.get('back', '')) if request.GET.get('back') else ''
    filters = {'tab': tab, 'size': page_size(request.GET), 'back': back,
               'outcome': pick(request.GET, 'outcome', OUTCOMES),
               'item_kind': pick(request.GET, 'item_kind', ITEM_KINDS),
               'task_outcome': pick(request.GET, 'task_outcome', TASK_OUTCOMES),
               'task_kind': pick(request.GET, 'task_kind', TASK_KINDS)}
    if tab == 'outcomes':
        qs = MetadataRequestItem.objects.filter(request=req).select_related('track', 'edition').only(
            'id', 'kind', 'phase', 'outcome', 'details', 'track__title', 'edition__title')
        if filters['outcome']:
            qs = qs.filter(outcome=filters['outcome'])
        if filters['item_kind']:
            qs = qs.filter(kind=filters['item_kind'])
        order = ('pk',)
    else:
        qs = MetadataRequestTask.objects.filter(item__request=req).select_related(
            'item__track', 'item__edition', 'job', 'anchor').only(
            'id', 'item__kind', 'item__track__title', 'item__edition__title', 'kind', 'outcome', 'message',
            'anchor__relative_path', 'job__state', 'job__progress')
        if filters['task_outcome']:
            qs = qs.filter(outcome=filters['task_outcome'])
        if filters['task_kind']:
            qs = qs.filter(kind=filters['task_kind'])
        order = ('item_id', 'pk')
    context = sampled_page(request, qs, filters, order, live)
    for row in context['page']:
        if tab == 'outcomes':
            row.kind_label = ITEM_KINDS.get(row.kind, 'Unknown subject type')
            row.phase_label = PHASES.get(row.phase, 'Recorded stage')
        else:
            row.kind_label = TASK_KINDS.get(row.kind, 'Recorded action')
    config = effective()
    notice = None
    if not live:
        current = request.session.get('metadata_request_notice')
        if current and current.get('id') == str(req.pk):
            notice = request.session.pop('metadata_request_notice')
    metrics = [(v, label, count, '?' + urlencode({**filters, 'tab': 'outcomes', 'item_kind': 'track',
                                                  'outcome': '' if v == 'discovered' else v}))
               for v, label, count in [('discovered', 'Discovered', req.discovered),
                                       ('pending', 'Pending', req.pending_tracks), *req.track_metrics]]
    context.update(record=req, filters=filters, tab=tab, track_metric_links=metrics, writes=config['MEDIA_WRITE_ENABLED'],
                   paused=Control.objects.filter(pk=1, paused=True).exists(),
                   outcomes=options(OUTCOMES), item_kinds=ITEM_KINDS.items(),
                   task_outcomes=options(TASK_OUTCOMES), task_kinds=TASK_KINDS.items(),
                   history_url=history_url(back), back=back, notice=notice,
                   outcomes_url='?' + urlencode({**filters, 'tab': 'outcomes'}),
                   jobs_url='?' + urlencode({**filters, 'tab': 'jobs'}),
                   section='metadata_requests')
    if live:
        return live_status.response(request, [
            ('metadata-overview', 'native/metadata_request_overview.html', context, None),
            ('metadata-evidence', 'native/metadata_request_evidence.html', context, None),
            ('pager', 'native/metadata_pager.html', context, None)])
    return render(request, 'native/metadata_request_detail.html', context)


@login_required
@require_POST
def stop(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None) != 'STOP REQUEST':
        return HttpResponse('Confirm the action to stop dispatch', status=400)
    try:
        metadata_requests.stop(pk, request.user.pk)
    except ValueError as exc:
        return HttpResponse(str(exc), status=409)
    except MetadataRequest.DoesNotExist:
        return HttpResponse('Request no longer active', status=409)
    back = request.POST.get('back', '')
    url = reverse('metadata-request', args=[pk])
    return redirect(url + ('?' + urlencode({'back': history_return(back)}) if back else ''))
