# Reused pure metadata matching helpers; no catalog SQL.
import re
import unicodedata
import json
from .tag_adapter import read_normalized_tags, first_tag

def normalize(value):
    value = unicodedata.normalize("NFKD", str(value or "")).casefold()
    value = value.translate(str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "＇": "'"}))
    value = ''.join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^\w]+", " ", value.replace("_", " "), flags=re.UNICODE).strip()

def artist_credit(credit):
    result = []
    for item in credit or []:
        if isinstance(item, str):
            result.append(item)
        else:
            result.append(item.get("name") or (item.get("artist") or {}).get("name", ""))
            result.append(item.get("joinphrase", ""))
    return "".join(result).strip()


# Load the exact validated cache module from this script's directory.

def lucene_quote(value):
    value = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + value + '"'

def read_existing_tags(path):
    audio, normalized, tag_format = read_normalized_tags(path)
    keys = [
        "title", "artist", "album", "albumartist", "date", "originaldate",
        "tracknumber", "discnumber", "tracktotal", "disctotal", "releasecountry",
        "musicbrainz_trackid", "musicbrainz_recordingid", "musicbrainz_albumid",
        "musicbrainz_releasegroupid", "musicbrainz_releasetrackid",
        "musicbrainz_artistid", "musicbrainz_albumartistid", "isrc",
    ]
    existing = {key: first_tag(normalized, key) for key in keys}
    if not existing["musicbrainz_trackid"]:
        existing["musicbrainz_trackid"] = existing["musicbrainz_recordingid"]
    return audio, existing, tag_format

def get_release_tracks(release):
    tracks = []
    for medium in release.get("media", []):
        medium_number = str(medium.get("position") or 1)
        medium_tracks = medium.get("tracks") or medium.get("track") or []
        for track in medium_tracks:
            recording = track.get("recording") or {}
            tracks.append({
                "track_id": track.get("id", ""),
                "recording_id": recording.get("id", ""),
                "title": track.get("title") or recording.get("title") or "",
                "number": str(track.get("number") or ""),
                "disc_number": medium_number,
                "length": track.get("length") or recording.get("length"),
                "artist": artist_credit(recording.get("artist-credit")),
            })
    return tracks

def release_search_matches(releases, album):
    if not album:
        return list(releases)
    target = normalize(album)
    return [release for release in releases if normalize(release.get("title", "")) == target]

def track_position_match(recording, tracknumber, discnumber):
    if not tracknumber and not discnumber:
        return False
    recording_id = recording.get("id", "")
    for release in recording.get("releases", []):
        for medium in release.get("media", []):
            medium_position = str(medium.get("position") or 1)
            if discnumber and medium_position != discnumber:
                continue
            tracks = medium.get("tracks") or medium.get("track") or []
            for track in tracks:
                rec = track.get("recording") or {}
                if rec.get("id") != recording_id:
                    continue
                number = str(track.get("number") or "").split("/")[0]
                if not tracknumber or number == tracknumber.split("/")[0]:
                    return True
    return False

def candidate_assessment(recording, existing, duration_ms, minimum_score):
    mb_score = int(recording.get("score") or 0)
    title = existing["title"]
    artist = existing["artist"] or existing["albumartist"]
    album = existing["album"]
    candidate_title = recording.get("title", "")
    candidate_artist = artist_credit(recording.get("artist-credit"))
    title_match = normalize(title) == normalize(candidate_title)
    artist_match = normalize(artist) == normalize(candidate_artist)
    matching_releases = release_search_matches(recording.get("releases", []), album)
    album_match = bool(matching_releases) if album else True

    candidate_length = recording.get("length")
    duration_delta = None
    if candidate_length is not None and duration_ms:
        duration_delta = abs(float(candidate_length) - float(duration_ms))

    if mb_score < minimum_score or not title_match or not artist_match or not album_match:
        return None

    points = 30 + 25
    if album:
        points += 30
    if duration_delta is not None:
        if duration_delta <= 1000:
            points += 15
        elif duration_delta <= 2000:
            points += 12
        elif duration_delta <= 5000:
            points += 8
        elif duration_delta <= 10000:
            points += 3
        else:
            points -= 15

    position_match = track_position_match(recording, existing["tracknumber"], existing["discnumber"])
    if position_match:
        points += 10

    release_date_match = False
    if existing["date"]:
        for release in matching_releases:
            release_date = release.get("date", "")
            if release_date and (release_date.startswith(existing["date"]) or existing["date"].startswith(release_date)):
                release_date_match = True
                break
    if release_date_match:
        points += 10

    return {
        "recording": recording,
        "musicbrainz_score": mb_score,
        "internal_score": points,
        "title_match": title_match,
        "artist_match": artist_match,
        "album_match": album_match,
        "duration_delta_ms": duration_delta,
        "position_match": position_match,
        "date_match": release_date_match,
        "matching_releases": matching_releases,
    }

def compare_tag(key, existing, expected):
    if not existing or not expected:
        return None
    if key=='albumartist' and {discovery_text(existing),discovery_text(expected)} <= {'various artists','various'}:
        return True
    if key=='title':
        relation=title_relation(existing,expected)
        if relation=='version difference':
            return False
        if relation=='same':
            return True
    if key in ('artist','albumartist') and discovery_text(existing) and discovery_text(existing)==discovery_text(expected):
        return True
    if key == "date":
        if existing==expected:
            return True
        if not all(re.fullmatch(r'\d{4}(?:-\d\d(?:-\d\d)?)?',v) for v in (expected,existing)):
            return False
        return expected.startswith(existing+'-') or existing.startswith(expected+'-')
    if key in ("tracknumber", "discnumber", "tracktotal", "disctotal"):
        existing = existing.split("/")[0].strip() if key in ("tracknumber", "discnumber") else existing.strip()
        expected = expected.split("/")[0].strip() if key in ("tracknumber", "discnumber") else expected.strip()
        return number_key(existing) == number_key(expected)
    if key.startswith("musicbrainz_"):
        return existing.lower() == expected.lower()
    return normalize(existing) == normalize(expected)

def number_key(value):
    value = str(value or '').split('/')[0].strip()
    return str(int(value)) if value.isdecimal() and len(value)<64 else value.casefold()




# Discovery only. compare_tag remains the stricter automation boundary.
QUALIFIER = re.compile(
    r'\b(?:live|studio|demo|acoustic|instrumental|radio edit|edit|extended|'
    r'remaster(?:ed)?|re[- ]?mix|mix|mono|stereo|version|karaoke|alternate|'
    r'clean|explicit|dub|unplugged|rerecorded|sped up|slowed|choir|choral|strings|orchestral|piano|reprise|arrangement|vocal|alternate take)\b', re.I)


def discovery_text(value):
    text = unicodedata.normalize('NFKC', str(value or '')).casefold()
    text = re.sub(r'\b(?:ft|feat|featuring)\b\.?', ' feat ', text)
    return normalize(text.replace('&', ' and ').translate(str.maketrans('', '', "'’‘ʼ")))


def credit_matches(credit, value):
    target = discovery_text(value)
    if not target or not isinstance(credit, list):
        return False
    if any(not isinstance(item,(str,dict)) or isinstance(item,dict) and (
            not isinstance(item.get('artist') or {},dict) or
            any(not isinstance(v,str) for v in (item.get('name') or '',item.get('joinphrase') or '',
                                                  (item.get('artist') or {}).get('name') or ''))) for item in credit):
        return False
    canonical = ''.join(item if isinstance(item, str) else
                        ((item.get('artist') or {}).get('name') or item.get('name') or '') +
                        (item.get('joinphrase') or '') for item in credit)
    return target in (discovery_text(artist_credit(credit)), discovery_text(canonical))


def version_key(value):
    key=discovery_text(value)
    key=re.sub(r'\bremastered\b','remaster',key)
    return re.sub(r'\bremaster (\d{4})\b',r'\1 remaster',key)


def versions(value):
    """Compare complete version descriptions, including named mixes and venues."""
    text=str(value or '')[:2048]
    descriptors=re.findall(r'[\[(]([^\[\]()]{1,240})[\])]',text)
    descriptors.extend(re.split(r'\s+[-–—]\s+',text)[1:])
    tail=re.search(r'\s+((?:live (?:at|from|in)|radio edit|extended mix|'
                   r'(?:\d{4} )?remastered|demo version|instrumental version)\b.*)$',text,re.I)
    if tail:
        descriptors.append(tail[1])
    bare=re.search(r'\s+(live|acoustic|demo|instrumental|mono|stereo|clean|explicit|karaoke|unplugged)$',text,re.I)
    if bare:
        descriptors.append(bare[1])
    return sorted({version_key(item) for item in descriptors if QUALIFIER.search(item)})


def search_credit(value):
    # Limited transliteration for local discovery only. It cannot satisfy
    # the tag comparison or select a recording.
    groups={'a':'аα','b':'бβ','v':'в','g':'гγ','d':'дδ','e':'еэε','z':'зζ',
            'i':'иіι','k':'кκ','l':'лλ','m':'мμ','n':'нν','o':'оοω','p':'пπ',
            'r':'рρ','s':'сσς','t':'тτ','u':'у','f':'фφ','h':'х','zh':'ж',
            'ch':'ч','sh':'ш','shch':'щ','yu':'ю','ya':'я','th':'θ','ps':'ψ'}
    mapping={letter:replacement for replacement,letters in groups.items() for letter in letters}
    return ''.join(mapping.get(letter,letter) for letter in discovery_text(value))


def credit_variants(value):
    raw=str(value or '')[:512].strip()
    main=re.split(r'\s+[\[(]?(?:feat(?:uring)?|ft)\.?\s+',raw,1,flags=re.I)[0].strip()
    return list(dict.fromkeys(v for v in (raw,main) if v))


def title_relation(source, proposed, fragment=''):
    left, right = discovery_text(source), discovery_text(proposed)
    if not left or not right:
        prefix = discovery_text(fragment)
        return 'fragment' if len(prefix) >= 4 and right.startswith(prefix) else 'missing'
    # A bare trailing qualifier is meaningful when the other title is its
    # exact base. Avoid treating ordinary words in a longer title as versions.
    for full, base in ((left,right),(right,left)):
        if full.startswith(base+' ') and QUALIFIER.fullmatch(full[len(base)+1:]):
            return 'version difference'
    if left==right:
        return 'same'
    if versions(source)!=versions(proposed):
        return 'version difference'
    if versions(source) and version_key(source)==version_key(proposed):
        return 'same'
    if str(source).rstrip().endswith(('...', '…')) and len(left) >= 4 and right.startswith(left):
        return 'fragment'
    return 'different'


# Never strip arbitrary parentheticals. Only full, terminal descriptions
# qualify, and only a separate evidence route can accept a difference.
_SOUNDTRACK = re.compile(
    r"(.+?)\s+(?:\((?:original (?:game |motion picture )?soundtrack|soundtrack|ost)\)"
    r"|\[(?:original (?:game |motion picture )?soundtrack|soundtrack|ost)\]"
    r"|(?:[-–—:]\s*)?(?:original (?:game |motion picture )?soundtrack|soundtrack|ost))", re.I)
_TUTORIAL = re.compile(r"(.+?)\s+(?:\(tutorial\)|\[tutorial\])", re.I)


def description_base(field, value):
    text = (value or '').strip()
    if len(text) > 512:
        return text
    hit = (_SOUNDTRACK if field == 'album' else _TUTORIAL).fullmatch(text)
    return hit[1].strip() if hit and len(discovery_text(hit[1])) >= 4 else text


def description_difference(field, left, right):
    if field not in ('title', 'album') or not left or not right:
        return False
    a, b = description_base(field, left), description_base(field, right)
    return (a.casefold() == b.casefold() and left.strip().casefold() != right.strip().casefold()
            and versions(left) == versions(right) and title_relation(left, right) != 'version difference')


def version_conflict(tags,title):
    flags={normalize(v) for v in tags.get('edition_version',[])}
    descriptors=set(versions(title))
    for pair in ({'clean','explicit'},{'live','studio'},{'mono','stereo'}):
        if flags & pair and len((flags|descriptors) & pair)>1:
            return True
    return False
