"""Prospective, read-only hints. Never infer identity from a name."""
from pathlib import Path
import re
from .matching import compare_tag, discovery_text, versions
from .metadata_fields import safe_display

DISC = re.compile(r'(?:cd|disc|disk)[ _.-]*(\d{1,3})', re.I)
TECH = re.compile(r'\s*[\[(](?:\d{2}\s*-?bit(?:[/ ,_-]+\d+(?:\.\d+)?\s*kHz)?|\d+\s*kbps|FLAC|MP3|AIFF|lossless|\d+(?:\.\d+)?\s*kHz)[\])]\s*$', re.I)
SEP = r'(?:\s*[-_.–—]\s*|\s+)'
PAIR = re.compile(r'(?:CD|Disc|Disk)?\s*(\d{1,3})[-_.–—](\d{1,3})'+SEP+r'(.+)', re.I)
SINGLE = re.compile(r'(\d{1,3})'+SEP+r'(.+)')
SIDE = re.compile(r'([A-Za-z][0-9]{1,3})(?:\s*[-_.–—]\s*|\s+)(\S.*)')
FIELDS = {'disc':'discnumber', 'track':'tracknumber', 'year':'date'}


def album_directory(path):
    parent = Path(path).parent
    return parent.parent if DISC.fullmatch(parent.name) else parent


def combined_position(prefix, tags, folder):
    """Read DTT only when both embedded positions already establish the split."""
    if not re.fullmatch(r'[1-9][0-9]{2}', prefix) or prefix.endswith('00'):
        return False
    disc = DISC.fullmatch(folder)
    if disc and int(disc[1]) != int(prefix[0]):
        return False
    for field, number in (('disc', int(prefix[0])), ('track', int(prefix[1:]))):
        values = tags.get(field+'number') or []
        if len(values) != 1:
            return False
        hit = re.fullmatch(r'([0-9]{1,9})(?:\s*/\s*([0-9]{1,9}))?', values[0].strip())
        if not hit or int(hit[1]) != number:
            return False
        totals = list(tags.get(field+'total') or [])
        if hit[2]:
            totals.append(hit[2])
        if any(not re.fullmatch(r'[0-9]{1,9}', v.strip()) for v in totals):
            return False
        if totals and (len(set(map(int, totals))) != 1 or int(totals[0]) < number):
            return False
    return True


def filename(path, tags=None):
    path = Path(path)
    result = dict(filename=path.name, parent=path.parent.name, parser=8,
                  claims=[], warnings=[], conflicts=[])
    tags = tags or {}

    def add(field, value, source):
        value = value.strip()
        if not value:
            return
        result['claims'].append(dict(field=field, value=value, source=source))
        key = FIELDS.get(field, field)
        if field in ('disc','track') and not int(value):
            result['warnings'].append('Zero '+field+' ignored')
            return
        prior = result.setdefault(field+'_hint', value)
        if any(compare_tag(key, value, other) is False for other in [prior, *tags.get(key, [])]):
            result['conflicts'].append(key)

    stem = path.stem.strip()
    while hit := TECH.search(stem):
        add('technical_suffix', hit[0], 'Filename suffix')
        stem = stem[:hit.start()].rstrip()
    # Artist-first names must lose their credit before the position parser runs.
    # Keep complete tagged titles such as "99 Luftballons" intact.
    def tagged_title(value):
        return any(discovery_text(value) == discovery_text(v) for v in tags.get('title', []) if v)

    # A position may precede both credit and album. Require the complete
    # tagged prefix, preserving separators inside any of the three names.
    def tagged_layout(value):
        albums = {v.strip().casefold() for v in tags.get('album', []) if v.strip()}
        credits = {v.strip().casefold() for key in ('artist', 'albumartist')
                   for v in tags.get(key, []) if v.strip()}
        if len(albums) != 1 or not credits or tagged_title(value):
            return None
        album = next(iter(albums))
        matches = []
        for credit in credits:
            prefix = credit + ' - ' + album + ' - '
            if not value.casefold().startswith(prefix):
                continue
            parts = value.split(' - ', prefix.count(' - '))
            artist_end = credit.count(' - ') + 1
            rest = ' - '.join(parts[artist_end:])
            if parts[-1].strip() and not tagged_title(rest):
                matches.append((' - '.join(parts[:artist_end]),
                                ' - '.join(parts[artist_end:-1]), parts[-1].strip()))
        return matches[0] if len(matches) == 1 else None

    def side_prefix(value):
        hit = SIDE.fullmatch(value)
        if (not hit or not int(hit[1][1:]) or tagged_title(value)
                or any(discovery_text(hit[1])==discovery_text(credit)
                       for key in ('artist','albumartist') for credit in tags.get(key,[]))):
            return None
        # Plain whitespace can be part of a real title. Require an independent
        # title in that case, and never split competing position prefixes.
        separator=value[len(hit[1]):hit.start(2)]
        if (separator.isspace() and not tagged_title(hit[2])) or SIDE.fullmatch(hit[2]):
            return None
        return hit

    position = PAIR.fullmatch(stem) or SINGLE.fullmatch(stem) or side_prefix(stem)
    layout = tagged_layout(position.groups()[-1]) if position and not tagged_title(stem) else None
    artist_first = False
    if not layout and ' - ' in stem and not tagged_title(stem):
        credit, rest = stem.split(' - ', 1)
        lead = PAIR.fullmatch(rest) or SINGLE.fullmatch(rest) or side_prefix(rest)
        known = {discovery_text(v) for k in ('artist','albumartist') for v in tags.get(k, [])}
        if (lead and discovery_text(credit) and not (SINGLE.fullmatch(stem) and discovery_text(credit) not in known) and
                (discovery_text(credit) in known or tagged_title(lead.groups()[-1]))):
            add('artist', credit, 'Filename credit')
            stem = rest.strip()
            artist_first = True
    flat = re.fullmatch(r'(.+?)\s+-\s+(?:\((\d{4})\)\s+)?(.+?)\s+-\s+((?:\d{1,3}[-_.])?\d{1,3}\s+-\s+.+)', stem)
    if (not layout and flat and not tagged_title(stem) and not side_prefix(stem)
            and (flat[2] or not PAIR.fullmatch(stem) and not SINGLE.fullmatch(stem))):
        add('artist', flat[1], 'Filename credit')
        add('year', flat[2] or '', 'Filename year')
        add('album', flat[3], 'Filename album')
        stem = flat[4]
    # Explicit disc labels and track markers take precedence over numeric fallback.
    stem=re.sub(r'^(?:disc|disk|cd)\s*(\d{1,3})\s*[-_. ]+\s*(?:track|trk)\s*(\d{1,3})(?=\s|[-_.])',
                r'\1-\2',stem,flags=re.I)
    explicit_track = re.match(r'^(?:track|trk)[ _.-]*\d', stem, re.I)
    stem=re.sub(r'^(?:track|trk)[ _.-]*(\d{1,3})(?=\s|[-_.])',r'\1',stem,flags=re.I)
    title = stem
    if tagged_title(stem):
        pass
    elif (re.fullmatch(r'[A-Za-z][0-9]{1,3}',stem) and int(stem[1:])
          and len(tags.get('title',[]))==1
          and all(discovery_text(stem)!=discovery_text(credit)
                  for key in ('artist','albumartist') for credit in tags.get(key,[]))):
        add('side', stem.upper(), 'Side and track label')
        title = ''
    elif hit := side_prefix(stem):
        # Keep the printed label intact. B1 need not be track 1 or disc 2.
        add('side', hit[1].upper(), 'Side and track label')
        title = hit[2]
    elif hit := PAIR.fullmatch(stem):
        add('disc', hit[1], 'Disc and track prefix')
        add('track', hit[2], 'Disc and track prefix')
        title = hit[3]
    elif hit := SINGLE.fullmatch(stem):
        if not explicit_track and combined_position(hit[1], tags, path.parent.name):
            add('packed', hit[1], 'Combined disc and track prefix')
            add('disc', hit[1][0], 'Disc confirmed by tags')
            add('track', hit[1][1:], 'Track confirmed by tags')
        else:
            add('track', hit[1], 'Track prefix')
        title = hit[2]
    elif hit := re.fullmatch(r'(?:track|audio)[ _.-]*(\d{1,3})', stem, re.I):
        add('track', hit[1], 'Placeholder number')
    title = title.strip()
    if layout:
        credit, album, title = layout
        add('artist', credit, 'Filename credit confirmed by tags')
        add('album', album, 'Filename album confirmed by tags')
    elif ' - ' in title and not flat and not artist_first and not tagged_title(title):
        credit,rest=title.split(' - ',1)
        known={discovery_text(v) for k in ('artist','albumartist') for v in tags.get(k,[])}
        if (discovery_text(credit) in known or
                any(compare_tag('title',rest,v) is True for v in tags.get('title',[]))):
            add('artist',credit,'Credit confirmed by tags')
            title=rest.strip()
        elif title==stem and not any(compare_tag('title',title,v) for v in tags.get('title',[])) and not versions(title):
            result['warnings'].append('Artist and title roles unclear')
            title=''
    result['versions']=versions(title)
    if re.fullmatch(r'(?:track|audio)[ _.-]*\d+|unknown|untitled|\d+', title, re.I) and not (title.isdecimal() and tagged_title(title)):
        result['warnings'].append('Placeholder or numeric title ignored')
    elif title.endswith(('...', '…')):
        add('fragment', title.rstrip('.…'), 'Possible truncated title')
        result['warnings'].append('Partial title for comparison only')
    else:
        add('title', title, 'Filename')
    if disc := DISC.fullmatch(path.parent.name):
        add('disc', disc[1], 'Disc folder')
    folder = album_directory(path)
    before = re.fullmatch(r'\((\d{4})\)\s+(.+)', folder.name)
    after = re.fullmatch(r'(.+?)\s+\((\d{4})\)', folder.name)
    artist = folder.parent.name
    generic = {'raw','incoming','downloads','music','unsorted','unknown','various','misc','audio','new'}
    def useful(value):
        return (value and not value.startswith('.') and discovery_text(value) not in generic
                and not value.isdecimal() and safe_display(value))

    # Folder depth cannot distinguish an artist from an import directory.
    # A track credit is only a local clue, especially on compilations.
    credits = {discovery_text(v) for v in tags.get('albumartist', []) if v}
    track_credits = {discovery_text(v) for v in tags.get('artist', []) if v}
    confirmed = bool(useful(artist) and credits == {discovery_text(artist)})
    possible = bool(useful(artist) and not credits and track_credits == {discovery_text(artist)})
    if before or after:
        add('album', before[2] if before else after[1], 'Album folder')
        add('year', before[1] if before else after[2], 'Album folder')
        if confirmed:
            add('albumartist', artist, 'Artist folder confirmed by album artist')
        elif possible:
            add('folder_artist', artist, 'Folder agrees with track artist only')
    else:
        dated=re.fullmatch(r'(?:\[(\d{4})\]|(\d{4})\s*[-–—])\s*(.+)',folder.name)
        album=dated[3] if dated else folder.name
        if useful(album) and useful(artist):
            add('folder_album',album,'Possible album folder')
            if confirmed or possible:
                add('folder_artist',artist,'Folder agrees with artist tags')
            if dated:
                add('year',dated[1] or dated[2],'Dated folder')
    result['conflicts'] = sorted(set(result['conflicts']))
    return result
