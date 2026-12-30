"""Read-only projections for one pending review. Selection never creates a candidate."""
import uuid

from django.http import QueryDict
from django.shortcuts import render

from . import review_comparison
from .models import Album, Edition, Recording, Track
from .pagination import page

WINDOW = 15
FIELDS = (
    ('album', 'Edition'), ('albumartist', 'Album credit'), ('date', 'Date'),
    ('discnumber', 'Disc'), ('tracknumber', 'Track number'), ('title', 'Track title'),
    ('artist', 'Track credit'), ('releasecountry', 'Country'),
)


def identifier(raw):
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        return None


def number(raw):
    text = str(raw).strip()
    if text.isdecimal() and len(text) <= 5 and 1 <= int(text) <= 65535:
        return int(text)
    return None


def duration(ms):
    if not isinstance(ms, int) or ms <= 0:
        return 'Unknown duration'
    seconds = ms // 1000
    return f'{seconds // 60}:{seconds % 60:02d}'


def matches(request, kind):
    term = request.GET.get('q', '').strip()[:512].replace('\x00', '')
    if kind == 'draft':
        rows = Edition.objects.filter(local_state='draft', album__merged_into=None).only(
            'title', 'album_artist_credit', 'date')
    elif kind == 'album':
        rows = Album.objects.filter(merged_into=None).select_related('artist').only('title','artist__name')
    else:
        rows = Recording.objects.select_related('artist').only('title','artist__name','duration_ms')
    if term:
        rows = rows.filter(title__icontains=term)
    elif kind != 'draft':
        rows = rows.none()
    params = QueryDict('', mutable=True)
    params['desk'] = kind
    params['q'] = term
    params['cursor'] = request.GET.get('cursor', '')[:4096]
    results = page(rows, request, ('pk',), size=25, query_params=params)
    for item in results:
        if kind == 'draft':
            item.secondary = (item.album_artist_credit or 'Unknown artist') + ' · ' + (item.date or 'Undated')
        else:
            item.secondary = item.artist.name if item.artist else 'Unknown artist'
            if kind == 'recording':
                item.secondary += ' · ' + duration(item.duration_ms)
    return render(request, 'native/manual_matches.html', dict(kind=kind, term=term, results=results))


def positions(draft_id, disc, position, start=None):
    edition = Edition.objects.filter(pk=identifier(draft_id), local_state='draft',
                                     album__merged_into=None).first() if draft_id else None
    disc, position = number(disc), number(position)
    info = dict(selected_draft=edition, selected_disc=disc, selected_position=position)
    if not edition or not disc:
        return info
    first = ((number(start) or position or 1) - 1) // WINDOW * WINDOW + 1
    last = min(first + WINDOW - 1, 65535)
    tracks = Track.objects.filter(edition=edition)
    on_disc = tracks.filter(disc=disc).only('position', 'title', 'disc')
    listed = {t.position:t for t in on_disc.filter(position__range=(first,last))}
    occupied = listed.get(position)
    if position and not first <= position <= last:
        occupied = on_disc.filter(position=position).first()
    info.update(
        first=first, last=last, occupied=occupied,
        previous=first-WINDOW if first > 1 else None, following=last+1 if last < 65535 else None,
        previous_disc=tracks.filter(disc__lt=disc).order_by('-disc').values_list('disc',flat=True).first(),
        next_disc=tracks.filter(disc__gt=disc).order_by('disc').values_list('disc',flat=True).first(),
        slots=[(n, listed.get(n)) for n in range(first,last+1)],
        tracks=sorted(listed.values(), key=lambda t:t.position))
    return info


def context(row, form):
    analysis = row.job.result['analysis']
    technical = analysis.get('technical') or {}
    data = dict(technical=technical, length=duration(technical.get('duration_ms')),
                tags=review_comparison.visible_tags(analysis))
    if form['target_mode'].value() == 'existing':
        data.update(positions(form['draft'].value(), form['disc'].value(), form['position'].value()))
    group = identifier(form['album'].value())
    recording = identifier(form['recording'].value())
    if group:
        data['selected_album'] = Album.objects.select_related('artist').filter(pk=group, merged_into=None).first()
    if recording:
        data['selected_recording'] = Recording.objects.select_related('artist').filter(pk=recording).first()
    return data


def comparison(tags, proposal):
    for key, label in FIELDS:
        yield (label, ' · '.join(tags.get(key, [])), proposal['text'].get(key, ''),
               proposal['local_comparison'].get(key) or ('missing' if not tags.get(key) else ''))
