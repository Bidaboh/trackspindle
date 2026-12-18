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
    if key == "date":
        return expected.startswith(existing) or existing.startswith(expected)
    if key in ("tracknumber", "discnumber", "tracktotal", "disctotal"):
        existing = existing.split("/")[0].strip() if key in ("tracknumber", "discnumber") else existing.strip()
        expected = expected.split("/")[0].strip() if key in ("tracknumber", "discnumber") else expected.strip()
        return number_key(existing) == number_key(expected)
    if key.startswith("musicbrainz_"):
        return existing.lower() == expected.lower()
    return normalize(existing) == normalize(expected)

def number_key(value):
    value = str(value or '').split('/')[0].strip()
    return str(int(value)) if value.isdecimal() else value.casefold()


