"""Typed music metadata registry, independent of on-disk tag formats.

Core identity remains authoritative in existing catalog models. The fact store
holds supplementary values and evidence; it is not a raw tag or provider dump.
A registry entry does not imply that a format can write that field.
"""
from dataclasses import dataclass
from datetime import date
import math
import ipaddress
import json
import re
import uuid
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class Field:
    label: str
    category: str
    scopes: tuple
    kind: str = 'text'
    multiple: bool = True


FIELDS = {}


def fields(category, scopes, names, kind='text', multiple=True):
    for key, label in names.items():
        FIELDS[key] = Field(label, category, tuple(scopes.split()), kind, multiple)


fields('core', 'track', {'title': 'Title', 'artist': 'Artist'}, multiple=False)
fields('core', 'edition', {'album': 'Album', 'albumartist': 'Album artist'}, multiple=False)
fields('core', 'edition', {'date': 'Release date'}, 'date', False)
fields('core', 'edition', {'releasecountry': 'Release country'}, multiple=False)
fields('core', 'track', {'tracknumber': 'Track number', 'discnumber': 'Disc number',
                        'tracktotal': 'Tracks on disc', 'disctotal': 'Total discs'}, 'integer', False)
fields('core', 'recording', {'musicbrainz_recordingid': 'MusicBrainz recording ID',
                            'musicbrainz_trackid': 'MusicBrainz recording ID (legacy alias)'}, 'uuid', False)
fields('core', 'track', {'musicbrainz_releasetrackid': 'MusicBrainz release track ID'}, 'uuid', False)
fields('core', 'edition', {'musicbrainz_albumid': 'MusicBrainz release ID'}, 'uuid', False)
fields('core', 'album', {'musicbrainz_releasegroupid': 'MusicBrainz release group ID'}, 'uuid', False)
fields('core', 'recording track', {'musicbrainz_artistid': 'MusicBrainz artist IDs'}, 'uuid')
fields('core', 'edition', {'musicbrainz_albumartistid': 'MusicBrainz album artist IDs'}, 'uuid')
fields('core', 'asset', {'lossless_check': 'LOSSLESS_CHECK'}, multiple=False)
fields('extended', 'album edition recording', {'originaldate': 'Original release date',
       'recordingdate': 'Recording date'}, 'date', False)
fields('extended', 'album edition', {'originalyear': 'Original release year'}, 'integer', False)
fields('extended', 'track recording', {'titlesort': 'Title sort', 'version': 'Version',
       'alternatetitle': 'Alternate title', 'discsubtitle': 'Disc subtitle', 'media': 'Media format'})
fields('extended', 'album edition', {'albumsort': 'Album sort', 'releasetype': 'Release type',
       'releasestatus': 'Release status', 'language': 'Language', 'script': 'Script'})
fields('extended', 'edition', {'compilation': 'Compilation'}, 'boolean', False)
fields('extended', 'artist recording track edition', {'artistsort': 'Artist sort', 'albumartistsort': 'Album artist sort'})
fields('extended','work',{'workalias':'Alternate work title','worklanguage':'Work language'})
fields('extended','recording',{'recordingplace':'Recording location'})
fields('extended', 'recording', {'studio': 'Studio', 'venue': 'Venue'})
fields('industry', 'edition', {'label': 'Label', 'catalognumber': 'Catalog number',
       'barcode': 'Barcode', 'publisher': 'Publisher', 'copyright': 'Copyright', 'license': 'License'})
fields('industry', 'recording track', {'isrc': 'ISRC', 'iswc': 'ISWC', 'copyright': 'Copyright'})
fields('industry', 'edition recording', {'phonographiccopyright': 'Phonographic copyright'})
fields('industry', 'recording', {'acoustid_id': 'AcoustID'}, 'uuid')
fields('credits', 'edition track recording', {'artist_credit': 'Ordered artist credit'}, 'credit')
fields('credits', 'recording track edition', {'composer': 'Composer', 'writer': 'Writer',
       'lyricist': 'Lyricist', 'arranger': 'Arranger', 'conductor': 'Conductor', 'producer': 'Producer',
       'engineer': 'Engineer', 'mixer': 'Mixer', 'remixer': 'Remixer', 'performer': 'Performer',
       'instrument': 'Instrument', 'vocals': 'Vocals', 'ensemble': 'Ensemble', 'work': 'Work',
       'movement': 'Movement'})
fields('credits', 'recording track', {'movementnumber': 'Movement number',
       'movementtotal': 'Total movements'}, 'integer', False)
fields('credits', 'recording track', {'showmovement': 'Show work and movement instead of track title'}, 'boolean', False)
fields('extended', 'medium', {'discsubtitlesort': 'Disc subtitle sort order'}, multiple=False)
fields('credits', 'recording track', {'musicbrainz_workid': 'MusicBrainz work IDs'}, 'uuid')
fields('genres', 'album edition recording track artist', {'genre': 'Genre', 'style': 'Style', 'mood': 'Mood'})
fields('analysis', 'asset', {'bpm': 'Tempo (BPM)', 'replaygain_track_gain': 'Track gain (dB)',
       'replaygain_track_peak': 'Track peak', 'loudness': 'Integrated loudness (LUFS)',
       'true_peak': 'True peak (dBTP)', 'dynamicrange': 'Dynamic range'}, 'number', False)
fields('analysis', 'asset', {'initialkey': 'Musical key', 'timesignature': 'Time signature'}, multiple=False)
# Album/profile measurements are stored in the publication manifest, not selected asset facts.
fields('analysis', 'asset', {'replaygain_album_gain': 'Album gain (dB)',
       'replaygain_album_peak': 'Album peak'}, 'number', False)
fields('lyrics_notes', 'recording track', {'lyrics': 'Lyrics', 'syncedlyrics': 'Synchronized lyrics',
       'musicnotes': 'Music notes'})
fields('lyrics_notes','recording track',{'lyrics_detail':'Lyrics (language and description)'},'lyrics_detail')
fields('lyrics_notes','recording track',{'timed_lyrics':'Timed lyrics (millisecond segments)'},'timed_lyrics')
fields('credits','recording track edition',{'performer_credit':'Performer / instrument credit'},'performer_credit')
fields('credits','recording track edition',{'contributor_credit':'Contributor / involvement role'},'performer_credit')
fields('links', 'artist album edition recording work', {'website': 'Official music website'}, 'url')
fields('extended', 'work', {'worktitle': 'Work title'}, multiple=False)
fields('extended', 'work', {'worktype': 'Work type'}, multiple=False)
fields('extended', 'medium', {'mediumtitle': 'Medium title'}, multiple=False)
fields('extended', 'medium', {'mediumtrackcount': 'Medium track count'}, 'integer', False)
fields('industry', 'work', {'workiswc': 'Work ISWC'})
fields('industry', 'artist', {'isni': 'ISNI', 'ipi': 'IPI'})
fields('extended', 'artist', {'artistalias': 'Artist alias'})
fields('credits', 'work', {'workcomposer': 'Work composer', 'workwriter': 'Work writer', 'worklyricist': 'Work lyricist', 'workarranger': 'Work arranger'})
FIELDS['media'] = Field('Media format','extended',('track','medium'))


# Union scopes for fields declared at more than one entity level.
FIELDS['copyright'] = Field('Copyright', 'industry', ('edition', 'recording', 'track'))

PRIVATE = re.compile(r'(?i)(?:[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}|'
                     r'(?:^|[\s=\x22\x27(])(?:/[^\s/]+/|[A-Z]:[\\/]|\\\\|~/|\.\.[\\/])|'
                     r'(?:https?://|file://|smb://|s?ftp://|ssh://|postgres(?:ql)?://)|'
                     r'\b(?:password|passwd|api[_ -]?key|(?:access[_ -]?|refresh[_ -]?|session[_ -]?)?token|authorization|cookie|client[_ -]?secret|secret|session[_ -]?id)\s*[:=]|'
                     r'\b(?:musicmanager|music manager|bearer\s+[A-Za-z0-9._-]+)\b|'
                     r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f])')


def safe_text(value, *, url=False):
    if not isinstance(value, str):
        raise ValueError('Expected music text')
    value = value.strip()
    if not value:
        raise ValueError('Empty music text')
    if url:
        try:
            if re.search(r'[\s\\\x00-\x1f\x7f]',value):
                raise ValueError()
            parts = urlsplit(value)
            path=unquote(parts.path,errors='strict')
            if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
                    or parts.query or parts.fragment or '@' in parts.netloc
                    or any(c in path for c in '@?#%\\') or PRIVATE.search(path)
                    or parts.hostname.endswith('.') or parts.port not in (None,443)
                    or parts.hostname == 'localhost'
                    or parts.hostname.endswith(('.local', '.internal', '.lan', '.localhost'))
                    or '.' not in parts.hostname):
                raise ValueError()
            # Official music links use public domain names, not direct IPs.
            try:
                ipaddress.ip_address(parts.hostname)
            except ValueError:
                pass
            else:
                raise ValueError()
        except ValueError:
            raise ValueError('Unsafe or non-public music link') from None
    elif PRIVATE.search(value):
        raise ValueError('Potentially private or application-specific value')
    return value


def safe_display(value):
    """Conservative display filter; not a promise to detect arbitrary secrets."""
    try:
        return safe_text(value)
    except ValueError:
        return None


def normalized_value(kind, value):
    if kind in ('text', 'url'):
        return safe_text(value, url=kind == 'url')
    if kind == 'uuid':
        return str(uuid.UUID(str(value)))
    if kind == 'date':
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', value):
            raise ValueError('Invalid partial music date')
        date.fromisoformat(value + ('-01-01' if len(value) == 4 else '-01' if len(value) == 7 else ''))
        return value
    if kind == 'integer':
        if type(value) is not int or value < 0:
            raise ValueError('Expected nonnegative integer')
        return value
    if kind == 'number':
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError('Expected finite measurement')
        return value
    if kind == 'boolean':
        if type(value) is not bool:
            raise ValueError('Expected boolean')
        return value
    if kind == 'performer_credit':
        if not isinstance(value,dict) or set(value)!={'name','role'}:raise ValueError('Expected a named performer and role')
        return {'name':safe_text(value['name']),'role':safe_text(value['role'])}
    if kind in ('lyrics_detail','timed_lyrics'):
        keys={'lang','description','text' if kind=='lyrics_detail' else 'entries'}
        if not isinstance(value,dict) or set(value)!=keys:raise ValueError('Expected native lyric fields')
        lang=value['lang'];desc=value['description']
        if not isinstance(lang,str) or not re.fullmatch(r'[A-Za-z]{3}',lang):raise ValueError('Expected a three-letter lyric language')
        if not isinstance(desc,str) or PRIVATE.search(desc):raise ValueError('Unsafe lyric description')
        result={'lang':lang.lower(),'description':desc}
        def lyric_text(text):
            if not isinstance(text,str) or PRIVATE.search(text):raise ValueError('Unsafe lyric text')
            return text
        if kind=='lyrics_detail':
            text=lyric_text(value['text'])
            if not text.strip():raise ValueError('Empty lyrics')
            result['text']=text
        else:
            entries=value['entries']
            if not isinstance(entries,list) or not entries:raise ValueError('Expected timestamped lyric segments')
            last=-1;clean=[]
            for entry in entries:
                if not isinstance(entry,dict) or set(entry)!={'ms','text'} or type(entry['ms']) is not int or not last<=entry['ms']<=2**32-1 or entry['ms']<0:
                    raise ValueError('Invalid or unordered millisecond timestamp')
                last=entry['ms'];clean.append({'ms':last,'text':lyric_text(entry['text'])})
            if not any(v['text'].strip() for v in clean):raise ValueError('Empty timed lyrics')
            # Timing markers must not split a private string past filtering.
            if PRIVATE.search(''.join(e['text'] for e in clean)):
                raise ValueError('Unsafe timed lyric text')
            result['entries']=clean
        return result
    if kind == 'credit':
        if not isinstance(value, dict) or set(value) != {'name', 'artist_id', 'joinphrase'}:
            raise ValueError('Expected an ordered artist credit')
        join = value['joinphrase']
        if not isinstance(join, str) or PRIVATE.search(join):
            raise ValueError('Unsafe credit join phrase')
        return {'name': safe_text(value['name']),
                'artist_id': normalized_value('uuid', value['artist_id']),
                'joinphrase': join}
    raise ValueError('Unknown metadata value type')


def isrc(value):
    from .identifiers import canonical
    code = canonical('isrc', safe_text(value))
    if not code:
        raise ValueError('Invalid ISRC')
    return code


def original_year(value):
    if type(value) is not int or not date.min.year <= value <= date.max.year:
        raise ValueError('Enter a calendar year from 1 to 9999.')
    return value


def normalize(field, scope, values):
    spec = FIELDS[field]
    if scope not in spec.scopes or not isinstance(values, (list, tuple)) or not values:
        raise ValueError('Metadata field does not apply to this entity or has no value')
    if not spec.multiple and len(values) != 1:
        raise ValueError('Expected exactly one value')
    result = []
    for value in values:
        clean = normalized_value(spec.kind, value)
        if field == 'isrc':
            clean = isrc(clean)
        elif field == 'originalyear':
            clean = original_year(clean)
        if field in ('movementnumber','movementtotal') and clean < 1:
            raise ValueError('Movement numbers and totals must be positive')
        # Repeated artists can be meaningful in an ordered credit.
        if spec.kind == 'credit' or clean not in result:
            result.append(clean)
    return result


def display_values(field, values, *, credit_members=False):
    spec = FIELDS[field]
    if spec.kind=='performer_credit':
        return [v['name']+' ('+v['role']+')' for v in values]
    if spec.kind=='lyrics_detail':
        return [v['lang']+(' · '+v['description'] if v['description'] else '')+'\n'+v['text'] for v in values]
    if spec.kind=='timed_lyrics':
        return [v['lang']+(' · '+v['description'] if v['description'] else '')+'\n'+'\n'.join(
            f"{e['ms']//60000:02d}:{(e['ms']//1000)%60:02d}.{e['ms']%1000:03d} {e['text']}" for e in v['entries']) for v in values]
    if spec.kind == 'credit':
        lines = [''.join(v['name'] + v['joinphrase'] for v in values)]
        if credit_members:
            # Quote joins so an empty string and a single space stay distinct.
            for index, item in enumerate(values, 1):
                name = json.dumps(item['name'], ensure_ascii=False)
                join = json.dumps(item['joinphrase'], ensure_ascii=False)
                lines.append(f"{index}. {name} · Join phrase {join} · MusicBrainz artist ID {item['artist_id']}")
        return lines
    return [str(v) if type(v) is not bool else ('Yes' if v else 'No') for v in values]
