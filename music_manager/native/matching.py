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
        if medley_relation(existing, expected) == 'different':
            return False
    if key in ('artist','albumartist') and discovery_text(existing) and discovery_text(existing)==discovery_text(expected):
        return True
    if key == "date":
        from .edition_date import valid_date
        if not valid_date(existing) or not valid_date(expected):
            return None
        if existing == expected:
            return True
        return expected.startswith(existing+'-') or existing.startswith(expected+'-')
    if key == "releasecountry":
        from .edition_date import valid_territory
        if (not isinstance(existing, str) or not existing.isascii()
                or not valid_territory(existing.upper()) or not valid_territory(expected)):
            return None
        return existing.upper() == expected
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


_BRACKET = re.compile(r'[\[(]([^\[\]()]{1,240})[\])]')
_DASH = re.compile(r'\s+[-–—]\s+')


def version_descriptions(value):
    """Read each version phrase once, retaining original wording for review."""
    text = str(value or '')[:2048]
    found = []

    def bracket(hit):
        if not QUALIFIER.search(hit[1]):
            return hit[0]
        found.append(hit[1].strip())
        return ' '

    # A parenthesized remix inside "Album - Song (Artist remix)" belongs
    # to the parentheses, not to a second mix called "Song (Artist remix)".
    parts = _DASH.split(_BRACKET.sub(bracket, text).strip())
    found.extend(part.strip() for part in parts[1:] if QUALIFIER.search(part))
    base = parts[0].strip()
    tail = re.search(r'\s+((?:live (?:at|from|in)|radio edit|extended mix|'
                     r'(?:\d{4} )?remastered|demo version|instrumental version)\b.*)$', base, re.I)
    bare = re.search(r'\s+(live|acoustic|demo|instrumental|mono|stereo|clean|explicit|karaoke|unplugged)$',
                     base, re.I)
    if tail or bare:
        found.append((tail or bare)[1])
    return list(dict.fromkeys(found))


def versions(value):
    return sorted({version_key(item) for item in version_descriptions(value)})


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


_MEDLEY = re.compile(r'(?<=\s)[/+](?=\s)')


def medley_relation(left, right):
    """Only substitute spaced separators between the same ordered components."""
    if not left or not right or left == right or not _MEDLEY.search(left) or not _MEDLEY.search(right):
        return None
    a, b = _MEDLEY.split(left), _MEDLEY.split(right)
    if len(a) != len(b):
        return 'different'
    for first, second in zip(a,b):
        first, second = first.strip(), second.strip()
        if versions(first) != versions(second):
            return 'version difference'
        if not discovery_text(first) or discovery_text(first) != discovery_text(second):
            return 'different'
    return 'same'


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
    medley = medley_relation(source, proposed)
    if medley == 'version difference' or (medley == 'different' and versions(source) != versions(proposed)):
        return 'version difference'
    if medley:
        return medley
    if left==right:
        return 'same'
    # Limit compatibility to title spelling. Never fold artist IDs or version descriptions.
    fold = str.maketrans({'œ':'oe','æ':'ae'})
    if (left.translate(fold) == right.translate(fold)
            and versions(source) == versions(proposed)):
        return 'same'
    if versions(source)!=versions(proposed):
        return 'version difference'
    if versions(source) and version_key(source)==version_key(proposed):
        return 'same'
    if str(source).rstrip().endswith(('...', '…')) and len(left) >= 4 and right.startswith(left):
        return 'fragment'
    return 'different'


def filename_omits_version(hint, proposed):
    """Recognize only the unqualified base of a named, terminal version."""
    if not hint or QUALIFIER.search(hint) or len(proposed) > 2048:
        return False
    bracket = next((hit for hit in _BRACKET.finditer(proposed)
                    if hit.end() == len(proposed) and QUALIFIER.search(hit[1])), None)
    if bracket:
        base = proposed[:bracket.start()]
    else:
        parts = _DASH.split(proposed)
        if len(parts) != 2 or not QUALIFIER.search(parts[1]):
            return False
        base = parts[0]
    return bool(discovery_text(base)) and discovery_text(hint) == discovery_text(base)


def mix_parts(title):
    """Keep the original text for display. Components alone never authorize a match."""
    if not isinstance(title, str) or len(title) > 768:
        return None
    hit = re.fullmatch(r'([^()\[\]]{1,512})\s+\(([^()\[\]]{1,240})\)', title.strip())
    if not hit or not hit[1].strip() or versions(hit[1]) or _MEDLEY.search(hit[1]):
        return None
    description = hit[2].strip()
    suffix = re.fullmatch(r'(.+?) (mix|remix)', description, re.I)
    by = re.fullmatch(r'(remix) by (.+)', description, re.I)
    if not suffix and not by:
        return None
    credit, term = (suffix[1], suffix[2]) if suffix else (by[2], by[1])
    named = re.fullmatch(r"""(.+?) ("[^"]+"|“[^”]+”|'[^']+'|‘[^’]+’)""", credit)
    return dict(base=hit[1].strip(), description=description,
                credit=named[1] if named else credit, name=named[2] if named else '', term=term)


def remix_relation(artist, placement, recording, remixers=()):
    """Classify a release-track/recording discrepancy before evidence checks."""
    expanded = expanded_mix(placement,recording,remixers)
    if expanded:
        return expanded
    def parsed(value):
        parts = mix_parts(value)
        if not parts and isinstance(value,str) and value.lower().endswith(' re-mix)'):
            parts = mix_parts(value[:-8] + ' remix)')
            if parts:
                parts['description'] = value.rsplit('(',1)[1][:-1]
        return parts
    left, right = parsed(placement), parsed(recording)
    if not left or not right:
        return ''
    # Accept a hyphen in the literal remix label only. A separate exact
    # remixer credit must identify the entire preceding phrase.
    if (isinstance(remixers,(tuple,list)) and len(remixers)==1 and isinstance(remixers[0],str)
            and remixers[0].strip() and not QUALIFIER.search(remixers[0])
            and left['base'].casefold() == right['base'].casefold()
            and {left['description'].casefold(),right['description'].casefold()} ==
                {remixers[0].strip().casefold() + ending for ending in (' remix',' re-mix')}):
        return 'remix hyphen'
    if not mix_parts(placement) or not mix_parts(recording):
        return ''
    # A single explicit remixer must confirm the entire credit in both
    # word orders. Never discard a mix name, qualifier or additional artist.
    if (isinstance(remixers, (tuple,list)) and len(remixers) == 1
            and isinstance(remixers[0], str) and remixers[0].strip()
            and left['base'].casefold() == right['base'].casefold()
            and left['term'].lower() == right['term'].lower() == 'remix'
            and not left['name'] and not right['name']
            and left['credit'].casefold() == right['credit'].casefold() == remixers[0].strip().casefold()
            and not QUALIFIER.search(left['credit'])
            and left['description'].lower().startswith('remix by ') !=
                right['description'].lower().startswith('remix by ')):
        return 'remixer word order'
    if remix_alias(artist, placement, recording):
        return 'alias'
    if remix_spelling(placement, recording, remixers):
        return 'spelling'
    return mix_credit_relation(left, right, remixers)


def mix_credit_key(value):
    """Collapse only complete runs of initials, including a DJ prefix."""
    value = ' '.join(value.casefold().split())
    value = re.sub(r'^d(?:\. ?| )j\.?(?= )', 'dj', value)
    if re.fullmatch(r'[a-z](?:(?:\. ?| )[a-z]){1,5}\.?', value):
        return re.sub('[. ]', '', value)
    return value


def mix_credit_relation(left, right, remixers):
    # No fuzzy credit expansion, number removal or qualifier substitution.
    if (left['base'].casefold() != right['base'].casefold() or left['name'] or right['name']
            or any(p['description'].casefold().startswith('remix by ') for p in (left, right))):
        return ''
    first, second = left['credit'], right['credit']
    key = mix_credit_key(first)
    if not key or key != mix_credit_key(second) or not re.fullmatch('[a-z ]+', key):
        return ''
    if QUALIFIER.search(key) or set(key.split()) & {
            'original', 'club', 'radio', 'main', 'album', 'single', 'dance', 'extended',
            'short', 'long', 'instrumental', 'vocal', 'dub', 'edit', 'lp', 'alt', 'vip',
            'instrument', 'bonus', 'full', 'length', 'clean', 'explicit', 'video', 'version'}:
        return ''
    if remixers and (not isinstance(remixers, (list, tuple)) or len(remixers) != 1
                     or not isinstance(remixers[0], str) or mix_credit_key(remixers[0]) != key):
        return ''
    initials = first.casefold() != second.casefold() and any(
        '.' in c or re.fullmatch(r'[a-z](?: [a-z]){1,5}', c, re.I) for c in (first, second))
    terms = left['term'].casefold() != right['term'].casefold()
    if not (initials or terms):
        return ''
    # A plain phrase such as "Club mix" is not evidence of a remixer.
    if not (remixers or re.fullmatch(r'dj [a-z]{2,}', key)
            or re.fullmatch('[a-z]{2,6}', key) and any(
                '.' in c or initials or re.fullmatch(r'[A-Z](?: [A-Z]){1,5}', c)
                for c in (first, second))):
        return ''
    return 'initials and terminology' if initials and terms else 'initials' if initials else 'terminology'


def remix_spelling(placement, recording, remixers=()):
    """Compare a named mix only when its credit boundary is independently clear."""
    def split(title):
        parts = mix_parts(title)
        if not parts:
            return None
        description = parts['description'].casefold().replace('’', "'").replace('‘', "'")
        body, _, term = description.rpartition(' ')
        if term not in ('mix', 'remix'):
            return None
        credit, sep, name = body.rpartition(' ')
        if not sep or not credit.strip() or QUALIFIER.search(credit):
            return None
        quoted = (name[0:1], name[-1:]) in (('"', '"'), ('“', '”'), ("'", "'"))
        if quoted:
            name = name[1:-1]
        if (not re.fullmatch('[a-z]{8,64}', name) or QUALIFIER.search(name)
                or name in {'original', 'clubhouse', 'explicit', 'extended', 'uncensored',
                            'instrumental', 'acappella', 'orchestral', 'remastered', 'alternative'}):
            return None
        return parts['base'].casefold().replace('’', "'").replace('‘', "'"), credit, term, name, quoted

    left, right = split(placement), split(recording)
    if not left or not right or left[:3] != right[:3]:
        return False
    # Without a quoted name or a separate remixer tag, the final word
    # might be part of a person's name. Never guess that boundary.
    if remixers:
        if (not isinstance(remixers, (list, tuple)) or len(remixers) != 1
                or not isinstance(remixers[0], str) or remixers[0].strip().casefold() != left[1]):
            return False
    elif not (left[4] or right[4]):
        return False
    a, b = left[3], right[3]
    return (len(a) == len(b) and a[:2] == b[:2] and a[-1] == b[-1]
            and sum(x != y for x, y in zip(a, b)) == 1)


def remix_alias(artist, placement, recording):
    """Recognize wording only. Never infer a shared mix from similar names."""
    def split(title):
        parts = mix_parts(title)
        if not parts:
            return '', ''
        return parts['base'].casefold(), parts['description'].casefold().replace('’', "'")

    base, left = split(placement)
    other, right = split(recording)
    if not base or base != other or left == right:
        return False
    # Named mixes need a documented pair scoped to the artist and song.
    # Never generalize nicknames or discard the name of another mix.
    if (artist.casefold() == 'daft punk' and base == 'revolution 909' and
            {left, right} == {'roger sanchez & junior sanchez remix',
                              "roger & junior's revolutionary war mix"}):
        return True
    # A credit can precede "remix" or follow "remix by". Preserve every
    # character of the credit and decline any extra version qualifier.
    for first, second in ((left, right), (right, left)):
        if first.endswith(' remix'):
            credit = first[:-6].strip()
            if credit and not QUALIFIER.search(credit) and second == 'remix by ' + credit:
                return True
    return False


def compare_titles(tags, hints, placement, recording=None):
    """Return the decision relation and the inputs responsible for version warnings."""
    titles = tags.get('title') or []
    tagged = titles[0] if titles else ''
    hint = hints.get('title_hint') or ''
    relation = title_relation(tagged or hint, placement, hints.get('fragment_hint'))
    sources = []
    if tagged and relation == 'version difference':
        sources.append('tag')
    if hint and title_relation(hint, placement) == 'version difference':
        # An omitted suffix is not a competing mix. Keep the ordinary filename
        # mismatch, including strict policy and explicit filename-review checks.
        if (len(titles) == 1 and relation == 'same' and
                filename_omits_version(hint, placement)):
            sources.append('omission')
        else:
            sources.append('filename')
    if recording and title_relation(placement, recording) == 'version difference':
        sources.append('recording')
    if any(source != 'omission' for source in sources):
        relation = 'version difference'
    return relation, sources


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


# Match the characteristic of a version description, not every word in it.
# For example "Live at Studio One" describes a live recording, not a studio cut.
_VERSION_ATTRIBUTE = re.compile(
    r'^(?:\d{4} )?(?:recorded )?(live|studio|mono|stereo|clean|explicit)'
    r'(?=$| (?:at|from|in|on|edit|version|mix|remix|recording|remaster(?:ed)?|'
    r'cut|session|take|performance|album|radio|audio|lyrics|edition|\d{4})\b)')
_VERSION_PAIRS = ({'clean','explicit'}, {'live','studio'}, {'mono','stereo'})


def _attributes(descriptions):
    return {match[1] for item in descriptions if (match := _VERSION_ATTRIBUTE.match(item))}


def version_conflict(tags, title, recording_title=''):
    flags = _attributes(discovery_text(v) for v in tags.get('edition_version', []))
    if not flags:
        return False
    # Only inspect recognized descriptors, never scan ordinary title words.
    descriptors = set()
    for name in {title, recording_title}:
        if not name:
            continue
        descriptors.update(_attributes(versions(name)))
        # Bare multiword suffixes need a version term to distinguish them
        # from lyrics and ordinary words in the track name.
        suffix = re.search(r'\s(live|studio|mono|stereo|clean|explicit) '
                           r'(?:edit|version|mix|recording|remaster(?:ed)?)(?: \d{4})?$',
                           discovery_text(name))
        if suffix:
            descriptors.add(suffix[1])
    return any(flags & pair and pair <= (flags | descriptors) for pair in _VERSION_PAIRS)


def arrangement_base(title):
    """Discovery only. Keep every original version claim intact."""
    if not isinstance(title,str) or len(title)>512:
        return ''
    base = title.strip()
    qualifier = (r'from\s+.{2,180}|(?:piano|orchestral|acoustic|instrumental|guitar|'
                 r'violin|symphonic|solo piano|string quartet) (?:rendition|version|arrangement|cover|adaptation)|'
                 r'extended (?:edition|version|mix|cut)|(?:[0-9]{4} )?(?:digital )?remaster(?:ed)?|cover(?: version| rendition)?|'
                 r'(?:piano|instrumental|orchestral) cover version|cover by .{2,80}')
    for _ in range(4):
        hit = re.fullmatch(r'(.+?)\s+(?:\(([^()]+)\)|\[([^\[\]]+)\])',base)
        if hit and re.fullmatch(qualifier,hit[2] or hit[3],re.I):
            base = hit[1].strip()
            continue
        tail = re.fullmatch(r'(.+?)\s+(' + qualifier.replace(r'from\s+.{2,180}|','') + r')',base,re.I)
        if not tail:
            break
        base = re.sub(r'\s+[-–—]$', '',tail[1].strip())
    return base if base != title.strip() and len(discovery_text(base)) >= 4 else ''


def mix_difference(placement, recording):
    """A missing credit is a review lead only. Do not infer who made a mix."""
    def parse(value):
        if isinstance(value,str) and len(value)<=768:
            return re.fullmatch(r'([^()]{1,512})\s+\(([^()]{1,200}) (dub|mix|remix)\)',value.casefold())
    a,b = parse(placement),parse(recording)
    if not a or not b or a[1]!=b[1]:
        return ''
    if a[3]!=b[3]:
        return 'mix_type'
    if a[2].endswith(' '+b[2]) or b[2].endswith(' '+a[2]):
        return 'extra_credit'
    return 'mix_name' if a[2]!=b[2] else ''


def expanded_mix(placement, recording, remixers):
    """Compare a literal named mix or dub with a separately tagged prefix."""
    if not isinstance(remixers,(tuple,list)) or len(remixers)!=1 or not isinstance(remixers[0],str):
        return ''
    credit = ' '.join(remixers[0].casefold().split())
    if not credit or len(credit)>120 or QUALIFIER.search(credit):
        return ''
    def parts(value):
        if isinstance(value,str) and len(value)<=768:
            return re.fullmatch(r'([^()\[\]]{1,512})\s+\(([^()\[\]]{1,200})\)',value.casefold())
    a,b = parts(placement),parts(recording)
    if not a or not b or a[1]!=b[1] or versions(a[1]) or _MEDLEY.search(a[1]):
        return ''
    for short, long in ((a[2],b[2]),(b[2],a[2])):
        # Accept a printed separator only between the exact embedded
        # remixer name and an otherwise identical full mix designation.
        if (long in (credit+' '+short,credit+' - '+short,credit+' – '+short) and re.fullmatch(r'[a-z]{3,32} (?:dub|mix|remix)',short)
                and not QUALIFIER.search(short.split()[0])):
            return 'expanded credit'
        words = credit.split()
        if (3<=len(words)<=6 and all(re.fullmatch('[a-z]+',w) for w in words)
                and long == credit+' remix' and short.endswith(' remix')
                and mix_credit_key(short[:-6]) == ''.join(w[0] for w in words)):
            return 'expanded initials'
    return ''
