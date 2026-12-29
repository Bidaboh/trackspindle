"""Explicit, transient Discogs release comparisons. Never write external content."""
from http.client import HTTPSConnection, HTTPException
import json
import math
import re
import unicodedata
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db import connections
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables, sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import identity, provider_keys, providers, reviews
from .configuration import effective
from .metadata_fields import safe_display
from .models import Control, MaintenanceEvent, Review

MAX_BYTES = 2 * 1024 * 1024


class Notice(Exception):
    pass


def text(value):
    if isinstance(value, str) and len(value) <= 512 and value.isprintable():
        return safe_display(value) or ''
    return ''


def identifier(value):
    value = str(value)
    if not re.fullmatch('[1-9][0-9]{0,14}', value):
        raise ValueError
    return value


def summary(item):
    formats = item.get('format', [])
    if not isinstance(formats, list):
        raise ValueError
    return {'id': identifier(item['id']), 'title': text(item.get('title')),
            'country': text(item.get('country')), 'year': text(str(item.get('year') or '')),
            'format': ', '.join(filter(None, map(text, formats))), 'catalog': text(item.get('catno'))}


def parse(body, release, page):
    if not isinstance(body, dict):
        raise ValueError
    if not release:
        pagination = body['pagination']
        if not isinstance(body['results'], list) or pagination['page'] != page:
            raise ValueError
        results = [summary(item) for item in body['results'] if item['type'] == 'release']
        return {'results': results, 'page': page, 'previous': page - 1,
                'next': page + 1 if page < pagination['pages'] else None}
    if identifier(body['id']) != release or not isinstance(body['tracklist'], list):
        raise ValueError
    tracks = []
    simple = True
    for row in body['tracklist']:
        if row.get('type_') == 'heading':
            continue
        if row.get('type_') != 'track' or row.get('sub_tracks'):
            simple = False
        tracks.append({'position': text(row.get('position')), 'title': text(row.get('title')),
                       'duration': text(row.get('duration'))})
    if not tracks:
        raise ValueError
    metadata=summary(body)
    labels=body.get('labels') or []
    codes=body.get('identifiers') or []
    if isinstance(labels,list):
        metadata['labels']=', '.join(sorted({text(v.get('name')) for v in labels if isinstance(v,dict)}-{''}))
        metadata['catalog']=', '.join(sorted({text(v.get('catno')) for v in labels if isinstance(v,dict)}-{''}))
    if isinstance(codes,list):
        metadata['barcodes']=', '.join(sorted({text(v.get('value')) for v in codes
            if isinstance(v,dict) and v.get('type')=='Barcode'}-{''}))
    return {'release': metadata, 'tracks': tracks, 'simple': simple,
            'artist': ', '.join(filter(None, (text(a.get('name')) for a in body.get('artists', []))))}


@sensitive_variables()
def lookup(config, path, release, page):
    token, _ = provider_keys.read('discogs')
    if not token:
        raise Notice('Save a readable Discogs token in Settings first.')
    wait = providers.reserve('discogs', 2)
    if wait:
        raise Notice(f'Wait {math.ceil(wait)} seconds before another request.')
    connections.close_all()
    client = HTTPSConnection('api.discogs.com', timeout=config['PROVIDER_REQUEST_TIMEOUT_SECONDS'])
    try:
        client.request('GET', path, headers={'Authorization': 'Discogs token=' + token,
                       'User-Agent': 'MusicManager/0.3 (https://github.com/Bidaboh/trackspindle)',
                       'Accept': 'application/json', 'Cache-Control': 'no-cache'})
        with client.getresponse() as response:
            if response.status != 200:
                providers.http_status('discogs', response.status, response.getheader('Retry-After'))
                raise Notice({401: 'Check the Discogs token in Settings.', 403: 'Discogs denied access.',
                              404: 'Release not found.'}.get(response.status, 'Discogs lookup failed. See System.'))
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError
            result = parse(json.loads(raw.decode('utf-8')), release, page)
    except providers.ProviderWait:
        raise
    except (OSError, HTTPException):
        providers.observe('discogs', 'unavailable')
        raise Notice('Discogs is unavailable. You can still review MusicBrainz candidates.') from None
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        providers.observe('discogs', 'invalid response')
        raise Notice('The Discogs response was too large, incomplete or inconsistent.') from None
    finally:
        client.close()
    providers.observe('discogs', 'ok', code=200)
    return result


def edition(config, review, rid):
    rid = identity.valid_id(rid)
    if not review.reviewcandidate_set.filter(evidence__release_id=rid).exists():
        raise Notice('Choose a MusicBrainz release from this review.')
    release = identity.release_detail(config, rid)
    if not release:
        raise Notice('A MusicBrainz edition is no longer available.')
    tracks = []
    for medium in sorted(release['media'], key=lambda m: m['position']):
        for track in sorted(medium['tracks'], key=lambda t: t['position']):
            tracks.append({'disc': medium['position'], 'number': track['position'],
                           'title': text(track.get('title') or track['recording'].get('title')),
                           'duration_ms': track.get('length')})
    labels=release.get('label-info') or []
    return {'id': rid, 'title': text(release.get('title')), 'date': text(release.get('date')),
            'barcodes':text(release.get('barcode')),
            'labels':', '.join(sorted({text((v.get('label') or {}).get('name')) for v in labels
                                      if isinstance(v,dict) and isinstance(v.get('label') or {},dict)}-{''})),
            'catalog':', '.join(sorted({text(v.get('catalog-number')) for v in labels if isinstance(v,dict)}-{''})),
            'country': text(release.get('country')), 'tracks': tracks, 'matches': 0}


def normalized(value):
    return ' '.join(unicodedata.normalize('NFC', value).casefold().split())


def compare(data, editions):
    # Display nonstandard layouts in listed order without inferring equivalence.
    tracks = data['tracks']
    positions = []
    for track in tracks:
        match = re.fullmatch(r'(?:(\d{1,4})[-.])?(\d{1,5})', track['position'], re.ASCII)
        positions.append((int(match[1] or 1), int(match[2])) if match else None)
    aligned = data['simple'] and all(positions) and len(set(positions)) == len(positions)
    for item in editions:
        item['aligned']=bool(data['simple'] and all(positions) and len(set(positions))==len(positions)
            and positions==[(t['disc'],t['number']) for t in item['tracks']])
        item['timed']=item['duration_matches']=0
        if item['aligned']:
            for reference,track in zip(tracks,item['tracks']):
                match=re.fullmatch(r'(\d{1,4}):([0-5]\d)',reference['duration'],re.ASCII)
                length=track.get('duration_ms')
                if match and type(length) is int and length>0:
                    item['timed']+=1
                    item['duration_matches']+=abs((int(match[1])*60+int(match[2]))*1000-length)<=2000
        aligned = aligned and item['aligned']
    rows = []
    for i in range(max([len(tracks)] + [len(e['tracks']) for e in editions])):
        reference = tracks[i] if i < len(tracks) else None
        cells = []
        for item in editions:
            track = item['tracks'][i] if i < len(item['tracks']) else None
            status = ''
            if item['aligned'] and reference and track:
                if not reference['title'] or not track['title']:
                    status = 'Unknown'
                elif normalized(reference['title']) == normalized(track['title']):
                    item['matches'] += 1
                    status = 'Match'
                else:
                    status = 'Different'
            cells.append({'track': track, 'status': status})
        rows.append({'reference': reference, 'cells': cells})
    data.update(rows=rows, editions=editions, aligned=aligned)
    if aligned and len(editions) == 2:
        best, other = sorted(editions, key=lambda e: e['matches'], reverse=True)
        if best['matches'] == len(tracks) and best['matches'] > other['matches'] and all(
                t['title'] for t in other['tracks']):
            data['agreement'] = best['id']


def build(post, config, review):
    if post.get('action') == 'search':
        artist, album = text(post.get('artist')), text(post.get('album'))
        page = int(post.get('page', '1'))
        if not artist or not album or max(len(artist),len(album)) > 200 or not 1 <= page <= 999999:
            raise Notice('Enter a public artist and album title, up to 200 characters each.')
        query = urlencode(dict(type='release', artist=artist, release_title=album, page=page, per_page=10))
        return lookup(config, '/database/search?' + query, None, page)
    if post.get('action') != 'compare':
        raise Notice('Choose Search or Compare.')
    release = identifier(post.get('release'))
    ids = list(dict.fromkeys(v for v in (post.get('first'), post.get('second')) if v))
    data = lookup(config, '/releases/' + release, release, None)
    editions = [edition(config, review, rid) for rid in ids]
    compare(data, editions)
    return data


def blocked():
    return (Control.objects.get(pk=1).review_sweeping or
            MaintenanceEvent.objects.filter(kind='restore', state__in=['queued','running']).exists())


@never_cache
@login_required
@require_POST
@sensitive_post_parameters()
def preview(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    review = get_object_or_404(Review.objects.select_related('job','held_location'), pk=pk, state='pending')
    config = effective()
    if blocked():
        return reviews.conflict('Review unavailable')
    if not reviews.available(review, config):
        return reviews.missing(config)
    try:
        data = build(request.POST, config, review)
    except Notice as exc:
        data = {'error': str(exc)}
    except providers.ProviderWait:
        data = {'error': 'A provider requested a delay. See System for the next request time.'}
    except (ValueError, OSError, HTTPException, KeyError, AttributeError, TypeError, OverflowError):
        data = {'error': 'Check the release IDs and provider status. No decision was made.'}
    if blocked() or not Review.objects.filter(pk=pk, state='pending').exists():
        return reviews.conflict('Review changed')
    response = render(request, 'native/discogs_result.html', data)
    response['X-Music-Comparison'] = 'discogs'
    return response
