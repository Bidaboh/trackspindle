"""Read-only edition/group navigation, bounded summaries and guided group selection."""
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.db.models import Case, Count, Exists, F, IntegerField, OuterRef, Q, Subquery, TextField, Value, When
from django.db.models.functions import Coalesce, Lower, NullIf
from django.http import HttpResponseBadRequest, HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .configuration import effective
from .library_browse import library_page, page_size
from .models import Album, Artwork, Edition, ExternalIdentity, Location, Profile, Publication, Track
from . import edition_status, publication

ISSUES = ('failed', 'conflict', 'incomplete', 'upgrade_pending', 'withdrawal_blocked')

# Public filter keys, display labels and natural initial direction. Never
# pass arbitrary GET values into ORM ordering or annotation names.
SORTS = {
    'name': ('Album name', 'asc'),
    'artist': ('Album artist', 'asc'),
    'edition': ('Edition title', 'asc'),
    'edition_origin': ('Edition origin', 'asc'),
    'id': ('Edition ID', 'asc'),
    'date': ('Release date', 'desc'),
    'country': ('Country', 'asc'),
    'retained': ('Lossless retained (count)', 'desc'),
    'retained_percent': ('Lossless retained (%)', 'desc'),
    'publication': ('Recorded publication', 'desc'),
    'added': ('Date added', 'desc'),
    'tracks': ('Listed tracks', 'desc'),
    'available': ('Tracks available (count)', 'desc'),
    'available_percent': ('Tracks available (%)', 'desc'),
}


def choice(data, name, options):
    value = data.get(name, '')
    return value if value in options else ''


def edition_filters(data):
    sort = choice(data, 'sort', SORTS) or 'added'
    direction = choice(data, 'direction', ('asc', 'desc')) or SORTS[sort][1]
    return {'q': data.get('q', '').strip()[:512],
            'activity': choice(data, 'activity', ('active', 'inactive', 'all')) or 'active',
            'origin': choice(data, 'origin', ('provider', 'draft', 'confirmed')),
            'completion': choice(data, 'completion', ('complete', 'incomplete', 'nearly', 'draft', 'empty')),
            'publication': choice(data, 'publication', ('published', 'external', 'incompatible', 'issues', 'not_evaluated')),
            'size': page_size(data), 'sort': sort, 'direction': direction}


def group_filters(data):
    return {'q': data.get('q', '').strip()[:512], 'size': page_size(data)}


def scoped_params(data, filters):
    params = QueryDict(urlencode(filters), mutable=True)
    token = data.get('cursor', '')
    if token and len(token) <= 4096:
        params['cursor'] = token
    return params


def safe_return(raw, *, groups=False, group_detail=False):
    data = QueryDict(raw[:32768])
    filters = group_filters(data) if groups else edition_filters(data)
    if group_detail:
        filters['group_back'] = safe_return(data.get('group_back', ''), groups=True)
    return scoped_params(data, filters).urlencode()


def url(name, args=(), **params):
    return reverse(name, args=args) + ('?' + urlencode(params) if params else '')


def edition_directory(config, filters, group=None):
    qs = Edition.objects.select_related('album').only('id', 'title', 'album_artist_credit', 'date', 'country',
        'local_state', 'album_id', 'album__title', 'added_at', 'added_at_inferred')
    qs = qs.annotate(has_cover=Exists(Artwork.objects.filter(edition_id=OuterRef('pk'))))
    if group is not None:
        qs = qs.filter(album=group)
    q = filters['q']
    if q:
        try:
            exact = UUID(q)
        except ValueError:
            qs = qs.filter(Q(title__icontains=q) | Q(album_artist_credit__icontains=q) | Q(album__title__icontains=q))
        else:
            qs = qs.filter(pk=exact)
    if filters['origin']:
        qs = qs.filter(local_state={'provider': '', 'draft': 'draft', 'confirmed': 'confirmed'}[filters['origin']])
    completion = filters['completion']
    if completion == 'draft':
        qs = qs.filter(local_state='draft')
    elif completion:
        placements = Track.objects.filter(edition_id=OuterRef('pk'))
        qs = qs.exclude(local_state='draft').alias(has_placements=Exists(placements))
        if completion == 'empty':
            qs = qs.filter(has_placements=False)
        else:
            eligible = publication.eligible_sources(config).filter(track_id=OuterRef('pk'))
            missing = placements.filter(~Exists(eligible))
            qs = qs.alias(has_missing=Exists(missing)).filter(has_placements=True, has_missing=completion != 'complete')
            if completion == 'nearly':
                # One or two gaps, with at least one retained placement.
                # Stop once a third gap exists, without counting every source.
                qs = qs.filter(Exists(placements.filter(Exists(eligible))), ~Exists(missing[2:]))
    pub = filters['publication']
    if pub:
        recorded = Publication.objects.filter(edition_id=OuterRef('pk'), profile__enabled=True)
        if pub in ('published', 'external', 'incompatible'):
            qs = qs.filter(Exists(recorded.filter(state=pub)))
        elif pub == 'issues':
            qs = qs.filter(Exists(recorded.filter(state__in=ISSUES)))
        else:
            qs = qs.filter(~Exists(recorded))
    return edition_status.visible(qs, config, filters.get('activity', 'active'))


def jellyfin_sources(config):
    return Location.objects.filter(track_id=OuterRef('pk'), role='jellyfin',
        root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'], present=True, asset__isnull=False)


def position_sources(config, available):
    retained = Exists(publication.eligible_sources(config).filter(track_id=OuterRef('pk')))
    return retained | Exists(jellyfin_sources(config)) if available else retained


def position_count(config, *, retained=False, available=False):
    placements = Track.objects.filter(edition_id=OuterRef('pk'))
    if retained or available:
        placements = placements.filter(position_sources(config, available))
    return Coalesce(Subquery(placements.order_by().values('edition_id').annotate(
        total=Count('pk')).values('total')[:1]), Value(0), output_field=IntegerField())


def edition_order(qs, config, filters):
    key = filters['sort']
    prefix = '-' if filters['direction'] == 'desc' else ''
    nullable = ()
    texts = {'name': 'album__title', 'artist': 'album_artist_credit', 'edition': 'title',
             'date': 'date', 'country': 'country'}
    if key in texts:
        qs = qs.annotate(sort_value=NullIf(Lower(texts[key]), Value(''), output_field=TextField()))
        field, nullable = 'sort_value', ('sort_value',)
    elif key == 'edition_origin':
        field = 'sort_value'
        qs = qs.annotate(sort_value=Case(When(local_state='draft', then=Value('local draft')),
            When(local_state='confirmed', then=Value('local confirmed')),
            default=Value('provider edition'), output_field=TextField()))
    elif key == 'added':
        field, nullable = 'added_at', ('added_at',)
    elif key == 'id':
        field = 'pk'
    else:
        field = 'sort_value'
        if key == 'tracks':
            qs = qs.annotate(sort_value=position_count(config))
        elif key in ('retained', 'available'):
            qs = qs.annotate(sort_value=position_count(config, retained=key == 'retained', available=key == 'available'))
        elif key in ('retained_percent', 'available_percent'):
            qs = qs.alias(sort_total=position_count(config), sort_count=position_count(config,
                retained=key == 'retained_percent', available=key == 'available_percent'))
            qs = qs.annotate(sort_value=Case(
                When(local_state='draft', then=Value(None)),
                default=F('sort_count') * 100 / NullIf(F('sort_total'), Value(0)),
                output_field=IntegerField()))
            nullable = ('sort_value',)
        else:  # Published enabled profile count, identical to visible summary.
            published = Publication.objects.filter(edition_id=OuterRef('pk'), profile__enabled=True,
                state='published').order_by().values('edition_id').annotate(total=Count('pk')).values('total')[:1]
            qs = qs.annotate(sort_value=Coalesce(Subquery(published), Value(0), output_field=IntegerField()))
    order = (prefix + field,) if field == 'pk' else (prefix + field, prefix + 'pk')
    return qs, order, nullable


def edition_page(request, config, filters, group=None):
    qs, order, nullable = edition_order(edition_directory(config, filters, group), config, filters)
    context = library_page(request, qs, order, filters, nullable=nullable, nulls_last=nullable)
    options = [{'value': key, 'label': label} for key, (label, _) in SORTS.items()]
    return {**context, 'sort_options': options}


def edition_summaries(rows, config, back, *, from_group=False, enabled=None):
    # Only summarize visible editions, never aggregate every track in the catalog.
    enabled = Profile.objects.filter(enabled=True).count() if enabled is None else enabled
    ids = [row.pk for row in rows]
    counts = {v['edition_id']: v for v in Track.objects.filter(edition_id__in=ids).values('edition_id').annotate(
        total=Count('id'), available=Count('id', filter=position_sources(config, True)))}
    pubs = {v['edition_id']: v for v in Publication.objects.filter(edition_id__in=ids, profile__enabled=True).values('edition_id').annotate(
        evaluated=Count('pk'), published=Count('pk', filter=Q(state='published')),
        external=Count('pk', filter=Q(state='external')),
        issues=Count('pk', filter=Q(state__in=ISSUES)))}
    for row in rows:
        row.total = counts.get(row.pk, {}).get('total', 0)
        row.available = counts.get(row.pk, {}).get('available', 0)
        row.percent = row.available * 100 // row.total if row.total else 0
        row.complete = bool(row.local_state != 'draft' and row.total and row.available == row.total)
        row.enabled_count = enabled
        row.published_count = pubs.get(row.pk, {}).get('published', 0)
        row.external_count = pubs.get(row.pk, {}).get('external', 0)
        row.issue_count = pubs.get(row.pk, {}).get('issues', 0)
        row.evaluated_count = pubs.get(row.pk, {}).get('evaluated', 0)
        params = {'back': back, 'from_group': '1' if from_group else ''}
        row.detail_url = url('album', [row.pk], tab='tracks', **params)
        if row.local_state != 'draft' and row.total > row.available:
            row.missing_url = url('album', [row.pk], tab='tracks', status='unavailable', **params)
        row.publication_url = url('album', [row.pk], tab='publication', **params)


@login_required
@require_safe
@never_cache
def albums(request):
    config = effective()
    filters = edition_filters(request.GET)
    context = edition_page(request, config, filters)
    edition_summaries(context['page'].object_list, config, scoped_params(request.GET, filters).urlencode())
    return render(request, 'native/albums.html', {**context, 'filters': filters, 'section': 'albums'})


def group_queryset(filters, exclude=None):
    qs = Album.objects.filter(merged_into__isnull=True).select_related('artist').only(
        'id', 'title', 'artist_id', 'artist__name')
    if exclude is not None:
        qs = qs.exclude(pk=exclude)
    q = filters['q']
    if q:
        try:
            exact = UUID(q)
        except ValueError:
            qs = qs.filter(Q(title__icontains=q) | Q(artist__name__icontains=q))
        else:
            qs = qs.filter(pk=exact)
    return qs


def group_summaries(rows):
    counts = {v['album_id']: v['total'] for v in Edition.objects.filter(album_id__in=[row.pk for row in rows])
              .values('album_id').annotate(total=Count('pk'))}
    for row in rows:
        row.edition_count = counts.get(row.pk, 0)


def group_evidence(row):
    group_summaries([row])
    mappings = ExternalIdentity.objects.filter(kind='album', entity_id=row.pk, provider='musicbrainz').order_by('pk').values_list('external_id', flat=True)[:4]
    ids = []
    for value in mappings:
        try:
            ids.append(str(UUID(value)))
        except ValueError:
            ids.append('Invalid recorded release group ID')
    row.mapping_ids, row.more_mappings = ids[:3], len(ids) > 3
    return row


@login_required
@require_safe
@never_cache
def groups(request):
    filters = group_filters(request.GET)
    context = library_page(request, group_queryset(filters), ('pk',), filters)
    rows = context['page'].object_list
    group_summaries(rows)
    back = scoped_params(request.GET, filters).urlencode()
    for row in rows:
        row.detail_url = url('album-group', [row.pk], group_back=back)
    return render(request, 'native/groups.html', {**context, 'filters': filters, 'section': 'albums'})


@login_required
@require_safe
@never_cache
def group_detail(request, pk):
    row = get_object_or_404(Album.objects.select_related('artist'), pk=pk)
    group_back = safe_return(request.GET.get('group_back', ''), groups=True)
    if row.merged_into_id:
        return redirect(url('album-group', [row.merged_into_id], group_back=group_back))
    config = effective()
    filters = {**edition_filters(request.GET), 'group_back': group_back}
    context = edition_page(request, config, filters, group=row)
    edition_summaries(context['page'].object_list, config, scoped_params(request.GET, filters).urlencode(), from_group=True)
    return render(request, 'native/group.html', {**context, 'album': group_evidence(row), 'filters': filters,
        'group_back': group_back, 'section': 'albums',
        'back_url': url('album-groups') + '?' + group_back,
        'merge_url': url('album-group-merge', [row.pk], group_back=group_back)})


@login_required
@require_safe
@never_cache
def group_merge(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    source = get_object_or_404(group_queryset({'q': ''}), pk=pk)
    group_back = safe_return(request.GET.get('group_back', ''), groups=True)
    filters = {**group_filters(request.GET), 'group_back': group_back}
    params = scoped_params(request.GET, filters)
    context = {'source': group_evidence(source), 'filters': filters, 'group_back': group_back,
               'section': 'albums', 'back_url': url('album-group', [source.pk], group_back=group_back),
               'selection_url': '?' + params.urlencode()}
    raw = request.GET.get('target', '')
    if raw:
        try:
            target = UUID(raw)
        except ValueError:
            return HttpResponseBadRequest('Invalid destination album group identifier.')
        if target == source.pk:
            return HttpResponseBadRequest('Source and destination must differ.')
        destination = get_object_or_404(group_queryset({'q': ''}), pk=target)
        from .catalog_views import merge_revision
        context['merge_revision'], _ = merge_revision('album', source, destination)
        context['destination'] = group_evidence(destination)
    elif filters['q']:
        context.update(library_page(request, group_queryset(filters, exclude=source.pk), ('pk',), filters))
        rows = context['page'].object_list
        group_summaries(rows)
        for row in rows:
            row.select_url = '?' + params.urlencode() + '&' + urlencode({'target': row.pk})
    return render(request, 'native/group_merge.html', context)
