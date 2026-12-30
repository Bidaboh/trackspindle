"""Read-only artist directory, recorded associations and explicit merge selection."""
import re
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.db.models import Exists, OuterRef, Q, Subquery
from django.http import HttpResponseBadRequest, HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from . import matching
from .library_browse import library_page, page_size
from .models import Artist, ArtistAlias, Edition, ExternalIdentity, Recording, Track
from .pagination import page as keyset_page


def choice(data, key, allowed, default=''):
    value = data.get(key, default)
    return value if value in allowed else default


def directory_filters(data):
    return {'q': data.get('q', '').strip()[:512],
            'association': choice(data, 'association', ('album', 'recording')),
            'evidence': choice(data, 'evidence', ('musicbrainz', 'composite', 'none')),
            'size': page_size(data)}


def scoped_params(data, filters, cursors=('cursor',)):
    params = QueryDict(urlencode(filters), mutable=True)
    for name in cursors:
        token = data.get(name, '')
        if token and len(token) <= 4096:
            params[name] = token
    return params


def directory_return(raw):
    # Return only to the local directory with allowlisted filters/cursor.
    data = QueryDict(raw[:16384])
    return scoped_params(data, directory_filters(data)).urlencode()


def artist_url(pk, back='', tab='albums'):
    return reverse('artist', args=[pk]) + '?' + urlencode({'tab': tab, 'back': back})


def current_aliases():
    # Historical observations can repeat the same spelling. Keep them all
    # while presenting a single stable representative for each artist.
    earlier = ArtistAlias.objects.filter(artist_id=OuterRef('artist_id'), name=OuterRef('name'),
        normalized_name=OuterRef('normalized_name'), pk__lt=OuterRef('pk'))
    return ArtistAlias.objects.filter(~Exists(earlier))


def summaries(qs, normalized=''):
    aliases = current_aliases().filter(artist_id=OuterRef('pk')).exclude(name='').order_by('normalized_name', 'pk')
    mappings = ExternalIdentity.objects.filter(kind='artist', entity_id=OuterRef('pk'))
    qs = qs.annotate(
        has_albums=Exists(Edition.objects.filter(album_artist_id=OuterRef('pk'))),
        has_recordings=Exists(Recording.objects.filter(artist_id=OuterRef('pk'))),
        has_musicbrainz=Exists(mappings.filter(provider='musicbrainz')),
        has_composite=Exists(mappings.filter(provider='musicbrainz-credit')),
        has_other_mapping=Exists(mappings.exclude(provider__in=('musicbrainz', 'musicbrainz-credit'))),
        has_mapping=Exists(mappings),
        alias_first=Subquery(aliases.values('name')[:1]),
        alias_second=Subquery(aliases.values('name')[1:2]),
        alias_more=Subquery(aliases.values('pk')[2:3]))
    if normalized:
        qs = qs.annotate(matched_alias=Subquery(aliases.filter(
            normalized_name__startswith=normalized).values('name')[:1]))
    return qs


def directory_queryset(filters, exclude=None):
    qs = Artist.objects.filter(merged_into__isnull=True).only('id', 'name', 'normalized_name')
    if exclude is not None:
        qs = qs.exclude(pk=exclude)
    q = filters['q']
    normalized = matching.normalize(q)[:512] if q else ''
    if q:
        try:
            exact = UUID(q)
        except ValueError:
            if not normalized:
                qs = qs.none()
            else:
                aliases = ArtistAlias.objects.filter(artist_id=OuterRef('pk'), normalized_name__startswith=normalized)
                qs = qs.filter(Q(normalized_name__startswith=normalized) | Exists(aliases))
        else:
            qs = qs.filter(pk=exact)
    qs = summaries(qs, normalized)
    if filters['association']:
        qs = qs.filter(**{'has_albums' if filters['association'] == 'album' else 'has_recordings': True})
    if filters['evidence']:
        key = {'musicbrainz': 'has_musicbrainz', 'composite': 'has_composite', 'none': 'has_mapping'}[filters['evidence']]
        qs = qs.filter(**{key: filters['evidence'] != 'none'})
    return qs


@login_required
@require_safe
@never_cache
def artists(request):
    filters = directory_filters(request.GET)
    context = library_page(request, directory_queryset(filters), ('normalized_name', 'pk'), filters)
    back = scoped_params(request.GET, filters).urlencode()
    for row in context['page']:
        row.detail_url = artist_url(row.pk, back)
    return render(request, 'native/artists.html', {**context, 'filters': filters, 'section': 'artists'})


def mapping_display(row):
    # Only expose known, validated identity values; never expose raw provider
    # evidence or arbitrary provider identifiers/URLs.
    row.display_provider = 'Other recorded provider'
    row.display_value = 'Identifier not displayed'
    if row.provider == 'musicbrainz':
        row.display_provider = 'MusicBrainz artist'
        try:
            row.display_value = str(UUID(row.external_id))
        except ValueError:
            row.display_value = 'Invalid recorded artist identifier'
    elif row.provider == 'musicbrainz-credit':
        row.display_provider = 'Composite credit'
        row.display_value = row.external_id if re.fullmatch('[0-9a-f]{64}', row.external_id) else 'Invalid recorded credit key'
    return row


def identity_context(request, artist, filters):
    params = scoped_params(request.GET, filters, ('alias_cursor', 'mapping_cursor', 'merged_cursor'))
    aliases = keyset_page(current_aliases().filter(artist=artist).only('id', 'name', 'normalized_name'),
                          request, ('pk',), size=25, param='alias_cursor', query_params=params)
    mappings = keyset_page(ExternalIdentity.objects.filter(kind='artist', entity_id=artist.pk).only(
        'id', 'provider', 'external_id'), request, ('pk',), size=25, param='mapping_cursor', query_params=params)
    for row in mappings:
        mapping_display(row)
    merged = keyset_page(Artist.objects.filter(merged_into=artist).only('id', 'name'),
                         request, ('pk',), size=25, param='merged_cursor', query_params=params)
    return {'aliases': aliases, 'mappings': mappings, 'merged': merged}


@login_required
@require_safe
@never_cache
def artist_detail(request, pk):
    artist = get_object_or_404(summaries(Artist.objects.only('id', 'name', 'normalized_name', 'merged_into')), pk=pk)
    back = directory_return(request.GET.get('back', ''))
    tab = choice(request.GET, 'tab', ('albums', 'recordings', 'identity'), 'albums')
    if artist.merged_into_id:
        return redirect(artist_url(artist.merged_into_id, back, tab))
    filters = {'tab': tab, 'back': back, 'size': page_size(request.GET)}
    context = {'artist': artist, 'tab': tab, 'back': back, 'section': 'artists',
               'back_url': reverse('artists') + '?' + back,
               'merge_url': reverse('artist-merge', args=[artist.pk]) + '?' + urlencode({'back': back}),
               'tabs': [{'label': label, 'active': key == tab,
                         'url': '?' + urlencode({**filters, 'tab': key})}
                        for key, label in (('albums', 'Album artist editions'),
                                           ('recordings', 'Recording appearances'),
                                           ('identity', 'Identity & aliases'))]}
    if tab == 'identity':
        context.update(identity_context(request, artist, filters))
    else:
        filters['q'] = request.GET.get('q', '').strip()[:512]
        q = filters['q']
        if tab == 'albums':
            qs = Edition.objects.filter(album_artist=artist).only(
                'id', 'title', 'album_artist_credit', 'date', 'country', 'local_state')
            if q:
                qs = qs.filter(title__icontains=q)
        else:
            filters['appearance'] = choice(request.GET, 'appearance', ('other', 'same', 'unassigned'))
            qs = Track.objects.filter(recording__artist=artist).select_related('edition', 'recording').only(
                'id', 'title', 'disc', 'position', 'edition_id', 'recording_id', 'recording__title',
                'edition__title', 'edition__album_artist_credit', 'edition__album_artist', 'edition__date', 'edition__country')
            if q:
                qs = qs.filter(Q(title__icontains=q) | Q(edition__title__icontains=q) | Q(edition__album_artist_credit__icontains=q))
            if filters['appearance'] == 'other':
                qs = qs.filter(edition__album_artist__isnull=False).exclude(edition__album_artist_id=artist.pk)
            elif filters['appearance'] == 'same':
                qs = qs.filter(edition__album_artist_id=artist.pk)
            elif filters['appearance'] == 'unassigned':
                qs = qs.filter(edition__album_artist__isnull=True)
        context.update(library_page(request, qs, ('pk',), filters))
        context['filters'] = filters
        context['clear_url'] = '?' + urlencode({'tab': tab, 'back': back, 'size': filters['size']})
    return render(request, 'native/artist.html', context)


def comparison_evidence(row):
    mappings = ExternalIdentity.objects.filter(kind='artist', entity_id=row.pk).only(
        'id', 'provider', 'external_id').order_by('pk')[:4]
    items = [mapping_display(item) for item in mappings]
    row.mapping_preview, row.more_mappings = items[:3], len(items) > 3
    return row


@login_required
@require_safe
@never_cache
def artist_merge(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    source = get_object_or_404(summaries(Artist.objects.filter(merged_into__isnull=True).only(
        'id', 'name', 'normalized_name')), pk=pk)
    back = directory_return(request.GET.get('back', ''))
    filters = {**directory_filters(request.GET), 'back': back}
    params = scoped_params(request.GET, filters)
    context = {'source': source, 'filters': filters, 'back': back, 'section': 'artists',
               'identity_url': artist_url(source.pk, back, 'identity'),
               'selection_url': '?' + params.urlencode()}
    target = request.GET.get('target', '')
    if target:
        try:
            target = UUID(target)
        except ValueError:
            return HttpResponseBadRequest('Invalid destination artist identifier.')
        if target == source.pk:
            return HttpResponseBadRequest('Source and destination must differ.')
        destination = get_object_or_404(summaries(Artist.objects.filter(merged_into__isnull=True).only(
            'id', 'name', 'normalized_name')), pk=target)
        from .catalog_views import merge_revision
        context['merge_revision'], _ = merge_revision('artist', source, destination)
        context['source'] = comparison_evidence(source)
        context['destination'] = comparison_evidence(destination)
        context['source_evidence_url'] = artist_url(source.pk, back, 'identity')
        context['destination_evidence_url'] = artist_url(destination.pk, back, 'identity')
    else:
        # Empty search does not propose any destination. A deliberate search
        # is required; the selector never chooses or merges automatically.
        if filters['q']:
            context.update(library_page(request, directory_queryset(filters, exclude=source.pk),
                                        ('normalized_name', 'pk'), filters))
            for row in context['page']:
                row.select_url = '?' + params.urlencode() + '&' + urlencode({'target': row.pk})
    return render(request, 'native/artist_merge.html', context)
