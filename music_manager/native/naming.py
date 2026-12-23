"""Independent role-relative naming; no expressions or filesystem writes."""
import json
import re
from pathlib import Path
from string import Formatter

KEYS={'jellyfin':'JELLYFIN_NAMING_POLICY','pre-share':'PRE_SHARE_NAMING_POLICY','share':'SHARE_NAMING_POLICY'}
LEGACY={'preset':'legacy','folder':'','filename':''}
DEFAULT_CUSTOM={'folder':'{album_artist}/{album} ({year})','filename':'{disc}-{track} - {title}'}
EDITION_TOKENS={'album_artist','album','year','edition_id'}
TRACK_TOKENS=EDITION_TOKENS|{'disc','track','title','track_artist'}
INVALID=re.compile(r'[\\/:*?"<>|\x00-\x1f]')
RESERVED=re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)',re.I)

def part(value):
    if not value or value.startswith('.') or value != value.strip(' .') or INVALID.search(value) or RESERVED.match(value) or len(value.encode())>240:
        raise ValueError('Unsafe, reserved, empty or oversized destination component')
    return value

def token_value(value, fallback='Unknown'):
    value=re.sub(r'\s+',' ',INVALID.sub('_',str(value or '').strip())).strip(' .')
    return part(value or fallback)

def fields(template, allowed):
    result=set()
    if not template or len(template)>1000:
        raise ValueError('Provide a relative template of at most 1000 characters')
    for literal, name, spec, conversion in Formatter().parse(template):
        if INVALID.search(literal) or '{' in literal or '}' in literal:
            raise ValueError('Only safe filename characters and approved tokens are allowed')
        if name is not None:
            if name not in allowed or spec or conversion:
                raise ValueError('Unknown token or unsupported formatting')
            result.add(name)
    return result

def validate(value):
    if isinstance(value,str):
        value=json.loads(value)
    if not isinstance(value,dict) or set(value)-{'preset','folder','filename'}:
        raise ValueError('Naming policy must contain preset, folder and filename')
    if value.get('preset')=='legacy':return dict(LEGACY)
    if value.get('preset')!='custom':raise ValueError('Select Legacy layout or Custom layout')
    folder=value.get('folder');filename=value.get('filename')
    if not isinstance(folder,str) or not isinstance(filename,str):
        raise ValueError('Folder and filename templates are required')
    pieces=folder.split('/')
    if not 1<=len(pieces)<=5:raise ValueError('Use one to five relative folder components')
    folder_tokens=set()
    for piece in pieces:
        folder_tokens |= fields(piece,EDITION_TOKENS)
        part(piece.format_map({key:'Example' for key in EDITION_TOKENS}))
    if not {'album_artist','album'}<=folder_tokens:
        raise ValueError('Folder must include album artist and album tokens')
    if not {'disc','track'}<=fields(filename,TRACK_TOKENS):
        raise ValueError('Filename must include disc and track tokens to separate positions')
    part(filename.format_map({key:'Example' for key in TRACK_TOKENS})+'.flac')
    return {'preset':'custom','folder':folder,'filename':filename}

def policy(config,role):
    return config[KEYS[role]]

def folder_year(edition):
    """Only a folder label. Never store this fallback in the catalog or tags."""
    if not edition.date:
        return 'Unknown year'
    if not re.match(r'^\d{4}(?:-|$)', edition.date):
        raise ValueError('Invalid release year')
    return edition.date[:4]

def edition_values(edition):
    if not edition.album_artist_credit.strip():raise ValueError('Album artist is missing')
    if not edition.title.strip():raise ValueError('Album title is missing')
    return {'album_artist':token_value(edition.album_artist_credit),'album':token_value(edition.title),
            'year':edition.date[:4] if re.match(r'^\d{4}(?:-|$)',edition.date or '') else 'Unknown year',
            'edition_id':str(edition.pk)}

def folder(edition, rule):
    values=edition_values(edition)
    parts=[piece.format_map(values) for piece in rule['folder'].split('/')]
    if edition.local_state:
        # Never remove the stable edition separation even when custom tokens omit UUID.
        parts[-1]+=' [Local '+str(edition.pk)+']'
    return Path(*(part(piece) for piece in parts))

def filename(track,ext,rule):
    from .local_identity import track_artist
    if not re.fullmatch(r'\.[a-zA-Z0-9]{1,8}',ext):
        raise ValueError('Unsupported output extension')
    values={**edition_values(track.edition),'disc':str(track.disc),'track':f'{track.position:02d}',
            'title':token_value(track.title,'Unknown title'),'track_artist':token_value(track_artist(track),'Unknown artist')}
    return part(rule['filename'].format_map(values)+ext.lower())

def relative(track,ext,rule):
    return str(folder(track.edition,rule)/filename(track,ext,rule))
