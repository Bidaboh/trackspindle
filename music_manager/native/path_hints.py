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
FIELDS = {'disc':'discnumber', 'track':'tracknumber', 'year':'date'}


def album_directory(path):
    parent = Path(path).parent
    return parent.parent if DISC.fullmatch(parent.name) else parent


def filename(path, tags=None):
    path = Path(path)
    result = dict(filename=path.name, parent=path.parent.name, parser=4,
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

    artist_first = False
    if ' - ' in stem and not tagged_title(stem):
        credit, rest = stem.split(' - ', 1)
        lead = PAIR.fullmatch(rest) or SINGLE.fullmatch(rest)
        known = {discovery_text(v) for k in ('artist','albumartist') for v in tags.get(k, [])}
        if (lead and discovery_text(credit) and not (SINGLE.fullmatch(stem) and discovery_text(credit) not in known) and
                (discovery_text(credit) in known or tagged_title(lead.groups()[-1]))):
            add('artist', credit, 'Filename credit')
            stem = rest.strip()
            artist_first = True
    flat = re.fullmatch(r'(.+?)\s+-\s+(?:\((\d{4})\)\s+)?(.+?)\s+-\s+((?:\d{1,3}[-_.])?\d{1,3}\s+-\s+.+)', stem)
    if flat and (flat[2] or not PAIR.fullmatch(stem) and not SINGLE.fullmatch(stem)):
        add('artist', flat[1], 'Filename credit')
        add('year', flat[2] or '', 'Filename year')
        add('album', flat[3], 'Filename album')
        stem = flat[4]
    # Explicit disc labels and track markers take precedence over numeric fallback.
    stem=re.sub(r'^(?:disc|disk|cd)\s*(\d{1,3})\s*[-_. ]+\s*(?:track|trk)\s*(\d{1,3})(?=\s|[-_.])',
                r'\1-\2',stem,flags=re.I)
    stem=re.sub(r'^(?:track|trk)[ _.-]*(\d{1,3})(?=\s|[-_.])',r'\1',stem,flags=re.I)
    title = stem
    if tagged_title(stem):
        pass
    elif hit := PAIR.fullmatch(stem):
        add('disc', hit[1], 'Disc and track prefix')
        add('track', hit[2], 'Disc and track prefix')
        title = hit[3]
    elif hit := SINGLE.fullmatch(stem):
        add('track', hit[1], 'Track prefix')
        title = hit[2]
    elif hit := re.fullmatch(r'(?:track|audio)[ _.-]*(\d{1,3})', stem, re.I):
        add('track', hit[1], 'Placeholder number')
    title = title.strip()
    if ' - ' in title and not flat and not artist_first and not tagged_title(title):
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
    if before or after:
        add('album', before[2] if before else after[1], 'Album folder')
        add('year', before[1] if before else after[2], 'Album folder')
        add('albumartist', folder.parent.name, 'Artist folder')
    else:
        dated=re.fullmatch(r'(?:\[(\d{4})\]|(\d{4})\s*[-–—])\s*(.+)',folder.name)
        album=dated[3] if dated else folder.name
        artist=folder.parent.name
        generic={'raw','incoming','downloads','music','unsorted','unknown','various','misc','audio','new'}
        def useful(value):
            return (value and not value.startswith('.') and discovery_text(value) not in generic
                    and not value.isdecimal() and safe_display(value))
        if useful(album) and useful(artist):
            # Unconfirmed parent names stay local. They are never search terms.
            add('folder_album',album,'Possible album folder')
            add('folder_artist',artist,'Possible artist folder')
            if dated:
                add('year',dated[1] or dated[2],'Dated folder')
    result['conflicts'] = sorted(set(result['conflicts']))
    return result
