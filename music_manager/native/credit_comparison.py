"""Compare embedded credits to one ordered MusicBrainz release-track credit."""
import re
import unicodedata
from uuid import UUID

from . import matching
from .metadata_fields import safe_display


def key(value):
    return ' '.join(unicodedata.normalize('NFKC', value or '').casefold().split())


def artist_id(value):
    try:
        parsed = UUID(str(value))
    except ValueError:
        return ''
    return str(parsed) if parsed.int and str(parsed) == str(value).lower() else ''


def members(credit):
    """Return only complete ordered identities. Never split an artist name."""
    rows = []
    for entry in credit or []:
        if not isinstance(entry, dict):
            return []
        artist = entry.get('artist') or {}
        external = artist_id(artist.get('id'))
        name = entry.get('name') or artist.get('name')
        join = entry.get('joinphrase') or ''
        if not external or not key(name) or not safe_display(name) or (join.strip() and not safe_display(join)):
            return []
        rows.append(dict(id=external, name=name, join=join))
    return rows


def prefix_length(value, rows):
    # Consume known names first, including literal separators such as AC/DC.
    # Never equate a role (feat., vs., remixer) with a neutral separator.
    remaining = key(value)
    for index, row in enumerate(rows):
        name = key(row['name'])
        if not remaining.startswith(name):
            return 0
        remaining = remaining[len(name):]
        if not remaining:
            return index + 1
        join = key(row['join'])
        if join in ('/', '&', '+', ',', 'and'):
            hit = re.match(r'(?:\s*[&,+/]\s*|\s+and\s+)', remaining)
        elif join in ('feat.', 'feat', 'ft.', 'ft', 'featuring'):
            hit = re.match(r'\s+(?:feat(?:uring)?|ft)\.?\s+', remaining)
        else:
            return 0
        if not hit:
            return 0
        remaining = remaining[hit.end():]
    return 0


def album_member(tags, release):
    """One named member backed by the same ID or the entire release credit."""
    source = tags.get('albumartist') or []
    ids = [artist_id(v) for v in tags.get('musicbrainz_albumartistid') or []]
    if len(source) != 1 or not ids or '' in ids or len(set(ids)) != len(ids):
        return None
    rows = members(release.get('artist-credit'))
    known = {r['id'] for r in rows}
    names = {key(r['name']) for r in rows}
    if (len(rows) < 2 or len(known) != len(rows) or len(names) != len(rows)
            or rows[-1]['join'].strip() or key(source[0]) in ('various', 'various artists')
            or any(key(r['join']) not in ('/', '&', '+', ',', 'and', 'vs', 'vs.', '•')
                   for r in rows[:-1])):
        return None
    named = next((r['id'] for r in rows if key(r['name']) == key(source[0])), None)
    if named == rows[0]['id'] and set(ids) in ({named}, known):
        return dict(named=named, ordered=[r['id'] for r in rows], supplied=sorted(ids))
    return None


def compare(tags, release, track, recording):
    credit = track.get('artist-credit') or []
    rows = members(credit)
    source = tags.get('artist') or []
    ids = {artist_id(v) for v in tags.get('musicbrainz_artistid', [])}
    known = {r['id'] for r in rows}
    names = {key(r['name']) for r in rows}
    text = matching.artist_credit(credit)
    exact = len(source) == 1 and key(source[0]) == key(text) and bool(text)
    unique = bool(rows and len(rows) == len(known) == len(names) and not rows[-1]['join'].strip())
    count = prefix_length(source[0], rows) if unique and len(source) == 1 else 0
    named = {r['id'] for r in rows[:count]}
    status = 'ambiguous'
    if rows and ids - known:
        status = 'contradictory'
    elif exact:
        status = 'exact'
    elif (count and named == ids and len(rows) > 1 and
          all(key(row['join']) in ('/', '&', '+', ',', 'and', 'feat.', 'feat', 'ft.', 'ft', 'featuring')
              for row in rows[:-1])):
        status = 'equivalent' if count == len(rows) else 'partial'
    elif count and ids and not named.issubset(ids):
        status = 'contradictory'
    elif (unique and len(source) == 1 and not count and key(source[0]) not in names
          and not matching.compare_tag('artist', source[0], text)):
        # A different supplied artist is a text disagreement. Do not infer
        # which person is missing by splitting free-form names.
        status = 'contradictory' if not ids or ids == known else 'ambiguous'
    if status == 'ambiguous' and unique and len(source) == 1 and not ids and count == len(rows):
        # Equivalent complete names need no exception for an existing exact text match.
        if matching.compare_tag('artist', source[0], text):
            status = 'equivalent'
    missing = [r['name'] for r in rows[count:]] if count else []
    unmatched = [r['name'] for r in rows if r['id'] not in ids] if ids else []
    recording_rows = members(recording.get('artist-credit'))
    recording_only = [r['name'] for r in recording_rows if r['id'] not in known] if rows else []
    return dict(status=status, members=rows, omitted=missing, recording_only=recording_only,
                listed_ids=sorted(ids - {''}), absent_ids=unmatched,
                source_names=[safe_display(v) for v in source] if all(safe_display(v) for v in source) else ['Withheld'],
                extra_ids=sorted(ids - known - {''}) if rows else [],
                track=safe_display(text), recording=safe_display(matching.artist_credit(
                    recording.get('artist-credit'))), album=safe_display(matching.artist_credit(
                    release.get('artist-credit'))),
                incomplete_ids=bool(ids and rows and ids != known))
