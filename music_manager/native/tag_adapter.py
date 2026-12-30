# Adapted from archived music_tags.py; only site bootstrap and CLI removed.
#!/usr/bin/env python3
"""Format-aware metadata adapter for Music Manager.

Normalized field names are the names used by the Music Manager scripts.
Writes are conservative: ordinary metadata fields may only be added when
missing or confirmed equal; LOSSLESS_CHECK is a manager-owned field.

Supported embedded tag families:
  * Vorbis comments: FLAC, Ogg Vorbis, Ogg Opus
  * ID3: MP3, AIFF, WAV
  * MP4 atoms/freeform: M4A/MP4 containers (including AAC/ALAC)
  * APEv2: APE and WavPack
  * ASF attributes: WMA/ASF

Raw ADTS AAC (.aac) is intentionally read-only/unsupported for embedded tags.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from mutagen import File
from mutagen.aac import AAC
from mutagen.apev2 import APEBinaryValue, APEExtValue, APETextValue, APEv2File
from mutagen.asf import ASF, ASFUnicodeAttribute
from mutagen.flac import FLAC
from mutagen.id3 import (
    ID3,
    ID3NoHeaderError,
    TALB,
    TDRC,
    TDOR,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    TXXX,
    UFID,
)
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.oggflac import OggFLAC
from mutagen.mp3 import MP3
from mutagen.aiff import AIFF
from mutagen.wave import WAVE


class TagAdapterError(RuntimeError):
    pass


NORMALIZED_FIELDS = (
    "title", "artist", "album", "albumartist", "date", "originaldate",
    "tracknumber", "discnumber", "tracktotal", "disctotal",
    "releasecountry", "musicbrainz_trackid", "musicbrainz_recordingid",
    "musicbrainz_albumid", "musicbrainz_releasegroupid",
    "musicbrainz_releasetrackid", "musicbrainz_artistid",
    "musicbrainz_albumartistid", "isrc", "genre", "label", "catalognumber",
    "releasestatus", "releasetype", "originalyear", "lossless_check",
)

# Tag keys that Music Manager is permitted to add. Existing non-empty values
# are never silently overwritten (except LOSSLESS_CHECK, which is manager-owned).
WRITABLE_FIELDS = {
    "title", "artist", "album", "albumartist", "date", "originaldate", "tracknumber",
    "discnumber", "tracktotal", "disctotal", "releasecountry",
    "musicbrainz_trackid", "musicbrainz_recordingid", "musicbrainz_albumid",
    "musicbrainz_releasegroupid", "musicbrainz_releasetrackid",
    "musicbrainz_artistid", "musicbrainz_albumartistid", "lossless_check",
}

VORBIS_MAP = {
    "title": "TITLE", "artist": "ARTIST", "album": "ALBUM",
    "albumartist": "ALBUMARTIST", "date": "DATE",
    "originaldate": "ORIGINALDATE", "tracknumber": "TRACKNUMBER",
    "discnumber": "DISCNUMBER", "tracktotal": "TRACKTOTAL",
    "disctotal": "DISCTOTAL", "releasecountry": "RELEASECOUNTRY",
    "musicbrainz_trackid": "MUSICBRAINZ_TRACKID",
    "musicbrainz_recordingid": "MUSICBRAINZ_TRACKID",
    "musicbrainz_albumid": "MUSICBRAINZ_ALBUMID",
    "musicbrainz_releasegroupid": "MUSICBRAINZ_RELEASEGROUPID",
    "musicbrainz_releasetrackid": "MUSICBRAINZ_RELEASETRACKID",
    "musicbrainz_artistid": "MUSICBRAINZ_ARTISTID",
    "musicbrainz_albumartistid": "MUSICBRAINZ_ALBUMARTISTID",
    "isrc": "ISRC", "genre": "GENRE", "label": "LABEL",
    "catalognumber": "CATALOGNUMBER", "releasestatus": "RELEASESTATUS",
    "releasetype": "RELEASETYPE", "originalyear": "ORIGINALYEAR",
    "lossless_check": "LOSSLESS_CHECK",
}

APE_MAP = {
    "title": "Title", "artist": "Artist", "album": "Album",
    "albumartist": "Album Artist", "date": "Year",
    "originaldate": "Originaldate", "tracknumber": "Track",
    "discnumber": "Disc", "tracktotal": "Track", "disctotal": "Disc",
    "releasecountry": "Releasecountry",
    "musicbrainz_trackid": "Musicbrainz_Trackid",
    "musicbrainz_recordingid": "Musicbrainz_Trackid",
    "musicbrainz_albumid": "Musicbrainz_Albumid",
    "musicbrainz_releasegroupid": "Musicbrainz_Releasegroupid",
    "musicbrainz_releasetrackid": "Musicbrainz_Releasetrackid",
    "musicbrainz_artistid": "Musicbrainz_Artistid",
    "musicbrainz_albumartistid": "Musicbrainz_Albumartistid",
    "isrc": "ISRC", "genre": "Genre", "label": "Label",
    "catalognumber": "CatalogNumber", "releasestatus": "Musicbrainz_Albumstatus",
    "releasetype": "MUSICBRAINZ_ALBUMTYPE", "originalyear": "Originalyear",
    "lossless_check": "LOSSLESS_CHECK",
}

ASF_MAP = {
    "title": "Title", "artist": "Author", "album": "WM/AlbumTitle",
    "albumartist": "WM/AlbumArtist", "date": "WM/Year",
    "originaldate": "WM/OriginalReleaseTime", "tracknumber": "WM/TrackNumber",
    "discnumber": "WM/PartOfSet", "disctotal": "WM/PartOfSet", "releasecountry": "MusicBrainz/Album Release Country",
    "musicbrainz_trackid": "MusicBrainz/Track Id",
    "musicbrainz_recordingid": "MusicBrainz/Track Id",
    "musicbrainz_albumid": "MusicBrainz/Album Id",
    "musicbrainz_releasegroupid": "MusicBrainz/Release Group Id",
    "musicbrainz_releasetrackid": "MusicBrainz/Release Track Id",
    "musicbrainz_artistid": "MusicBrainz/Artist Id",
    "musicbrainz_albumartistid": "MusicBrainz/Album Artist Id",
    "isrc": "WM/ISRC", "genre": "WM/Genre", "label": "WM/Publisher",
    "catalognumber": "WM/CatalogNo", "releasestatus": "MusicBrainz/Album Status",
    "lossless_check": "LOSSLESS_CHECK",
}

MP4_ATOM_MAP = {
    "title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
    "albumartist": "aART", "date": "\xa9day", "genre": "\xa9gen",
    "label": "----:com.apple.iTunes:LABEL",
}

MP4_FREEFORM_MAP = {
    "releasecountry": "MusicBrainz Album Release Country",
    "musicbrainz_trackid": "MusicBrainz Track Id",
    "musicbrainz_recordingid": "MusicBrainz Track Id",
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_releasegroupid": "MusicBrainz Release Group Id",
    "musicbrainz_releasetrackid": "MusicBrainz Release Track Id",
    "musicbrainz_artistid": "MusicBrainz Artist Id",
    "musicbrainz_albumartistid": "MusicBrainz Album Artist Id",
    "isrc": "ISRC", "catalognumber": "CATALOGNUMBER",
    "releasestatus": "MusicBrainz Album Status",
    "releasetype": "MusicBrainz Album Type", "originaldate": "ORIGINALDATE",
    "originalyear": "ORIGINALYEAR", "lossless_check": "LOSSLESS_CHECK",
}

ID3_SIMPLE_FRAME = {
    "title": "TIT2", "artist": "TPE1", "album": "TALB", "albumartist": "TPE2",
    "date": "TDRC", "originaldate": "TDOR", "isrc": "TSRC", "genre": "TCON", "label": "TPUB",
}
ID3_TXXX_MAP = {
    "releasecountry": "MusicBrainz Album Release Country",
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_releasegroupid": "MusicBrainz Release Group Id",
    "musicbrainz_releasetrackid": "MusicBrainz Track Id",
    "musicbrainz_artistid": "MusicBrainz Artist Id",
    "musicbrainz_albumartistid": "MusicBrainz Album Artist Id",
    "releasestatus": "MusicBrainz Album Status",
    "releasetype": "MusicBrainz Album Type",
    "catalognumber": "CATALOGNUMBER",
    "lossless_check": "LOSSLESS_CHECK",
}


def ape_text_values(value: Any) -> list[str] | None:
    """Expand APE text only. The scalar .value joins entries with NUL."""
    if not isinstance(value, APETextValue):
        return None
    # Keep the original text for portable read-back, including whitespace.
    # An external reference or binary item must never become a text claim.
    return list(value)


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (APEBinaryValue, APEExtValue)):
        return ""
    if isinstance(value, APETextValue):
        # A scalar consumer may not pick a winner from competing claims.
        return value[0].strip() if len(value) == 1 else ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8").strip("\x00")
        except UnicodeDecodeError:
            return value.decode("latin-1", "replace").strip("\x00")
    if hasattr(value, "value"):
        try:
            return _decode(value.value)
        except Exception:
            pass
    if isinstance(value, (tuple, list)):
        if len(value) == 1:
            return _decode(value[0])
        return "; ".join(_decode(item) for item in value if item is not None)
    return str(value).strip()


def _values(value: Any) -> list[str]:
    if value is None:
        return []
    result = []
    items = value if isinstance(value, (tuple, list)) else (value,)
    for item in items:
        entries = item if isinstance(item, APETextValue) else (item,)
        for entry in entries:
            text = _decode(entry)
            if text:
                result.append(text)
    return result


def _dict_lookup(tags: Any, candidates: list[str]) -> list[str]:
    if tags is None:
        return []
    try:
        items = list(tags.items())
    except Exception:
        return []
    lookup = {str(key).casefold(): value for key, value in items}
    for candidate in candidates:
        if candidate.casefold() in lookup:
            found = _values(lookup[candidate.casefold()])
            if found:
                return found
    return []


def _id3_text(tags: ID3, frame_id: str) -> list[str]:
    try:
        frame = tags.get(frame_id)
    except Exception:
        frame = None
    if frame is None:
        return []
    return _values(getattr(frame, "text", None))


def _id3_txxx(tags: ID3, description: str) -> list[str]:
    target = description.casefold()
    for frame in tags.getall("TXXX"):
        if str(getattr(frame, "desc", "")).casefold() == target:
            return _values(getattr(frame, "text", None))
    return []


def _id3_ufid(tags: ID3) -> list[str]:
    for frame in tags.getall("UFID"):
        owner = str(getattr(frame, "owner", "")).lower()
        if owner in ("http://musicbrainz.org", "https://musicbrainz.org"):
            data = getattr(frame, "data", b"")
            if data:
                return [_decode(data)]
    return []


def _split_pair(value: str) -> tuple[str, str]:
    if "/" in value:
        left, right = value.split("/", 1)
        return left.strip(), right.strip()
    return value.strip(), ""


def _set_pair(existing_number: str, existing_total: str,
              new_number: str | None, new_total: str | None) -> tuple[str, str]:
    number = (new_number if new_number is not None else existing_number).strip()
    total = (new_total if new_total is not None else existing_total).strip()
    return number, total


def open_audio(path: str | Path):
    path = Path(path)
    if path.suffix.lower() == ".aac":
        audio = AAC(str(path))
        try: audio.tags = ID3(str(path))
        except ID3NoHeaderError: audio.tags = None
        return audio
    audio = File(str(path), easy=False)
    if audio is None:
        raise TagAdapterError(f"Mutagen could not identify a supported audio container: {path.suffix}")
    return audio


def format_family(audio: Any, path: str | Path = "") -> str:
    if isinstance(audio, AAC):
        return "id3-readonly"
    if isinstance(audio, FLAC):
        return "vorbis"
    if isinstance(audio, (OggVorbis, OggOpus, OggFLAC)):
        return "vorbis"
    if isinstance(audio, (AIFF, WAVE, MP3)):
        return "id3"
    if isinstance(audio, MP4):
        return "mp4"
    if isinstance(audio, ASF):
        return "asf"
    if isinstance(audio, APEv2File):
        return "ape"
    # MP3 is intentionally detected by tag object rather than extension.
    tags = getattr(audio, "tags", None)
    if isinstance(tags, ID3):
        return "id3"
    return "unsupported"


def _read_id3(audio: Any) -> dict[str, list[str]]:
    tags = getattr(audio, "tags", None)
    if tags is None:
        tags = ID3()
    if not isinstance(tags, ID3):
        raise TagAdapterError("ID3 adapter received a non-ID3 tag object.")
    result: dict[str, list[str]] = {}
    for key, frame in ID3_SIMPLE_FRAME.items():
        values = _id3_text(tags, frame)
        if values:
            result[key] = values
    for key, desc in ID3_TXXX_MAP.items():
        values = _id3_txxx(tags, desc)
        if values:
            result[key] = values
    # MusicBrainz recording identifier uses the standard UFID frame.
    recording = _id3_ufid(tags) or _id3_txxx(tags, "MusicBrainz Recording Id")
    if recording:
        result["musicbrainz_recordingid"] = recording
        result["musicbrainz_trackid"] = recording  # legacy Music Manager alias
    # Older/custom files may carry the recording ID in this TXXX description.
    legacy_recording = _id3_txxx(tags, "MusicBrainz Track Id")
    # Picard's Track Id identifies the release placement; UFID identifies recording.
    placement=_dedupe(legacy_recording+_id3_txxx(tags,'MusicBrainz Release Track Id'))
    if placement:result['musicbrainz_releasetrackid']=placement
    # Read track and disc number/total from their ID3 composite frames.
    track_pair = _id3_text(tags, "TRCK")
    if track_pair:
        number, total = _split_pair(track_pair[0])
        if number:
            result["tracknumber"] = [number]
        if total:
            result["tracktotal"] = [total]
    disc_pair = _id3_text(tags, "TPOS")
    if disc_pair:
        number, total = _split_pair(disc_pair[0])
        if number:
            result["discnumber"] = [number]
        if total:
            result["disctotal"] = [total]
    # Fall back to v2.3 year frame if no TDRC date exists.
    if not result.get("originaldate"):
        values = _id3_text(tags, "TDOR")
        if values:
            result["originaldate"] = values
    if not result.get("date"):
        for legacy_frame in ("TYER", "TDAT"):
            values = _id3_text(tags, legacy_frame)
            if values:
                result["date"] = values
                break
    return result


def _read_mp4(audio: MP4) -> dict[str, list[str]]:
    tags = audio.tags or {}
    result: dict[str, list[str]] = {}
    for field, atom in MP4_ATOM_MAP.items():
        values = _values(tags.get(atom))
        if values:
            result[field] = values
    for field, description in MP4_FREEFORM_MAP.items():
        atom = "----:com.apple.iTunes:" + description
        values = _values(tags.get(atom))
        if values:
            result[field] = values
    for atom, number_key, total_key in (("trkn", "tracknumber", "tracktotal"), ("disk", "discnumber", "disctotal")):
        values = tags.get(atom) or []
        if values:
            try:
                number, total = values[0][0], values[0][1]
                if number:
                    result[number_key] = [str(number)]
                if total:
                    result[total_key] = [str(total)]
            except Exception:
                pass
    if result.get("musicbrainz_trackid"):
        result["musicbrainz_recordingid"] = list(result["musicbrainz_trackid"])
    return result


def _dedupe(values: list[str]) -> list[str]:
    """Remove exact/case-insensitive duplicates while preserving order."""
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        value = _decode(item).strip()
        # APE lists have already been expanded. A residual NUL in any
        # scalar is malformed and cannot be stored in a JSONB checkpoint.
        if not value or "\x00" in value:
            continue
        marker = value.casefold()
        if marker not in seen:
            seen.add(marker)
            result.append(value)
    return result


def _read_generic(audio: Any, family: str) -> dict[str, list[str]]:
    tags = getattr(audio, "tags", None) or {}
    mapping = VORBIS_MAP if family == "vorbis" else APE_MAP if family == "ape" else ASF_MAP
    result: dict[str, list[str]] = {}

    # APEv2 stores track/disc as number[/total] in Track and Disc. Separate
    # TRACKTOTAL/TOTALTRACKS tags are also found in real-world files. Do not
    # interpret the bare Track value "1" as a total of one track.
    pair_fields = {"tracknumber", "tracktotal", "discnumber", "disctotal"}
    for field, key in mapping.items():
        if family == "ape" and field in pair_fields:
            continue
        if family == "asf" and field in ("discnumber", "disctotal", "tracktotal"):
            continue

        candidates = [key]
        if family == "ape":
            aliases = {
                # The ordered names are a fallback, never the joined display credit.
                "albumartist": ["Album Artist", "album_artist", "ALBUMARTIST", "ALBUMARTISTS"],
                "date": ["DATE", "Date", "Year"],
                "originaldate": ["ORIGINALDATE", "Originaldate"],
                "releasecountry": ["RELEASECOUNTRY", "Releasecountry"],
                "releasestatus": ["RELEASESTATUS", "Musicbrainz_Albumstatus"],
                "releasetype": ["RELEASETYPE", "MUSICBRAINZ_ALBUMTYPE"],
            }
            candidates = aliases.get(field, candidates)
        elif family == "asf":
            aliases = {
                "artist": ["Author", "ARTIST", "ARTISTS"],
                "albumartist": ["WM/AlbumArtist", "ALBUMARTIST", "ALBUMARTISTS"],
                "date": ["DATE", "WM/Year"],
                "originaldate": ["ORIGINALDATE", "WM/OriginalReleaseTime"],
                "releasecountry": ["RELEASECOUNTRY", "MusicBrainz/Album Release Country"],
                "musicbrainz_trackid": ["MUSICBRAINZ_TRACKID", "MusicBrainz/Track Id"],
                "musicbrainz_recordingid": ["MUSICBRAINZ_RECORDINGID", "MUSICBRAINZ_TRACKID", "MusicBrainz/Track Id"],
                "musicbrainz_albumid": ["MUSICBRAINZ_ALBUMID", "MusicBrainz/Album Id"],
                "musicbrainz_releasegroupid": ["MUSICBRAINZ_RELEASEGROUPID", "MusicBrainz/Release Group Id"],
                "musicbrainz_releasetrackid": ["MUSICBRAINZ_RELEASETRACKID", "MusicBrainz/Release Track Id"],
                "musicbrainz_artistid": ["MUSICBRAINZ_ARTISTID", "MusicBrainz/Artist Id"],
                "musicbrainz_albumartistid": ["MUSICBRAINZ_ALBUMARTISTID", "MusicBrainz/Album Artist Id"],
                "tracknumber": ["WM/TrackNumber", "TRACKNUMBER"],
                "releasestatus": ["RELEASESTATUS", "MusicBrainz/Album Status"],
                "releasetype": ["RELEASETYPE", "MUSICBRAINZ_ALBUMTYPE", "MusicBrainz/Album Type"],
                "catalognumber": ["CATALOGNUMBER", "WM/CatalogNo"],
                "label": ["LABEL", "WM/Publisher"],
                "originalyear": ["ORIGINALYEAR", "WM/OriginalReleaseYear"],
            }
            candidates = aliases.get(field, candidates)

        values = _dict_lookup(tags, candidates)
        if values:
            result[field] = _dedupe(values)

    if family == "ape":
        # APEv2's conventional Track and Disc values may contain number/total.
        for tag_key, number_key, total_key in (
            ("Track", "tracknumber", "tracktotal"),
            ("Disc", "discnumber", "disctotal"),
        ):
            values = _dict_lookup(tags, [tag_key])
            if len(values) == 1:
                number, total = _split_pair(values[0])
                if number:
                    result[number_key] = [number]
                if total:
                    result[total_key] = [total]

        # Some encoders store the total independently. Prefer an explicit
        # total if the composite Track/Disc value did not provide one.
        if not result.get("tracktotal"):
            values = _dict_lookup(tags, ["TRACKTOTAL", "TOTALTRACKS", "TOTAL TRACKS"])
            if len(values) == 1:
                result["tracktotal"] = [values[0]]
        if not result.get("disctotal"):
            values = _dict_lookup(tags, ["DISCTOTAL", "TOTALDISCS", "TOTAL DISCS"])
            if len(values) == 1:
                result["disctotal"] = [values[0]]

    elif family == "asf":
        # ASF WM/PartOfSet is a composite disc-number/total value.
        values = _dict_lookup(tags, ["WM/PartOfSet"])
        if values:
            number, total = _split_pair(values[0])
            if number:
                result["discnumber"] = [number]
            if total:
                result["disctotal"] = [total]

        # ASF has no standard total-tracks field, but retain common custom
        # fields already present in files rather than losing their values.
        if not result.get("tracktotal"):
            values = _dict_lookup(tags, ["TRACKTOTAL", "TOTALTRACKS", "TOTAL TRACKS"])
            if values:
                result["tracktotal"] = [values[0]]
        if not result.get("disctotal"):
            values = _dict_lookup(tags, ["DISCTOTAL", "TOTALDISCS", "TOTAL DISCS"])
            if values:
                result["disctotal"] = [values[0]]

    # The MusicBrainz track ID is the recording identifier in legacy tags.
    if result.get("musicbrainz_trackid"):
        result["musicbrainz_recordingid"] = list(result["musicbrainz_trackid"])

    for key, values in list(result.items()):
        result[key] = _dedupe(values)
    return result


def identification_tags(audio, family):
    """Read-only aliases, outside metadata write maps."""
    tags = getattr(audio, 'tags', None)
    values = {}
    if tags is not None:
        if family in ('id3','id3-readonly'):
            for name,frame in [('composer','TCOM'),('discsubtitle','TSST'),('media','TMED'),
                               ('compilation','TCMP'),('language','TLAN'),('work','TIT1'),('copyright','TCOP'),('remixer','TPE4')]:
                if items:=_id3_text(tags,frame):
                    values[name]=items
        # Collect explicit aliases separately so a legacy alias cannot overwrite
        # a contradictory recording or placement claim in the derived input.
        for key, names in {
            'language': ('LANGUAGE','Language'),
            'work': ('WORK','Work'),
            'movement': ('MOVEMENT','Movement'),
            'conductor': ('CONDUCTOR','Conductor'),
            'edition_version': ('VERSION','Edition'),
            'compilation': ('COMPILATION','TCMP','cpil'),
            'discsubtitle': ('DISCSUBTITLE','Disc Subtitle'),
            'media': ('MEDIA','Media Format'),
            'originalyear': ('ORIGINALYEAR','Original Year'),
            'acoustid_id': ('ACOUSTID_ID','Acoustid Id'),
            'work_id': ('MUSICBRAINZ_WORKID','MusicBrainz Work Id'),
            'composer': ('COMPOSER','Composer'),
            'copyright': ('COPYRIGHT','Copyright','cprt'),
            'phonographiccopyright': ('PHONOGRAPHICCOPYRIGHT','Phonographic Copyright'),
            'remixer': ('REMIXER','Remixer','WM/ModifiedBy'),
            'producer': ('PRODUCER','Producer'),
            'publisher': ('PUBLISHER','Publisher'),
            'alternatealbum': ('ALBUMSORT','Original Album'),
            'musicbrainz_recordingid': ('MUSICBRAINZ_RECORDINGID','MusicBrainz Recording Id'),
            'musicbrainz_releasetrackid': ('MUSICBRAINZ_RELEASETRACKID','MusicBrainz Release Track Id'),
        }.items():
            for name in names:
                items = (_id3_txxx(tags,name) if family in ('id3','id3-readonly') else
                         _dict_lookup(tags,[name,'----:com.apple.iTunes:'+name]))
                if items:
                    values.setdefault(key,[]).extend(items)
        for name in ('BARCODE','UPC','EAN','MUSICBRAINZ_DISCID','DISCID'):
            if family in ('id3','id3-readonly'):
                items = _id3_txxx(tags, name)
            else:
                items = _dict_lookup(tags, [name, '----:com.apple.iTunes:'+name, 'WM/'+name])
            if items:
                key = 'barcode' if name in ('BARCODE','UPC','EAN') else name.lower()
                values.setdefault(key, []).extend(items)
    return {key: _dedupe(items) for key,items in values.items()}


def read_normalized_tags(path: str | Path) -> tuple[Any, dict[str, list[str]], str]:
    """Return (Mutagen audio object, normalized tag map, format family)."""
    audio = open_audio(path)
    family = format_family(audio, path)
    if family == "unsupported":
        raise TagAdapterError(
            f"Mutagen recognized {type(audio).__name__}, but no safe tag adapter exists."
        )
    if family in ("id3", "id3-readonly"):
        normalized = _read_id3(audio)
    elif family == "mp4":
        normalized = _read_mp4(audio)
    else:
        normalized = _read_generic(audio, family)
    # Normalize list shape and remove duplicate attributes (notably repeated
    # ASF Author values produced by some FFmpeg conversions).
    for field in NORMALIZED_FIELDS:
        normalized[field] = _dedupe(normalized.get(field, []))
    return audio, normalized, family


def first_tag(tags: dict[str, list[str]], key: str) -> str:
    values = tags.get(key, [])
    return str(values[0]).strip() if values else ""


def _id3_set_text(tags: ID3, frame_id: str, value: str) -> None:
    from mutagen.id3 import TCON, TSRC, TPUB
    frame_classes = {
        "TIT2": TIT2, "TPE1": TPE1, "TALB": TALB, "TPE2": TPE2,
        "TDRC": TDRC, "TDOR": TDOR, "TCON": TCON, "TSRC": TSRC, "TPUB": TPUB,
    }
    cls = frame_classes.get(frame_id)
    if cls is None:
        raise TagAdapterError(f"Unsupported ID3 frame: {frame_id}")
    tags.delall(frame_id)
    tags.add(cls(encoding=3, text=[value]))


def _id3_set_txxx(tags: ID3, description: str, value: str) -> None:
    tags.delall("TXXX:" + description)
    tags.add(TXXX(encoding=3, desc=description, text=[value]))


def _write_id3(audio: Any, changes: dict[str, str]) -> list[str]:
    tags = getattr(audio, "tags", None)
    if tags is None:
        audio.add_tags()
        tags = audio.tags
    if not isinstance(tags, ID3):
        raise TagAdapterError("Cannot write ID3 metadata to this file object.")

    written: list[str] = []
    for field, value in changes.items():
        if field in ID3_SIMPLE_FRAME:
            _id3_set_text(tags, ID3_SIMPLE_FRAME[field], value)
        elif field in ID3_TXXX_MAP:
            _id3_set_txxx(tags, ID3_TXXX_MAP[field], value)
        elif field in ("musicbrainz_trackid", "musicbrainz_recordingid"):
            tags.delall("UFID:http://musicbrainz.org")
            tags.delall("UFID:https://musicbrainz.org")
            tags.add(UFID(owner="http://musicbrainz.org", data=value.encode("utf-8")))
        elif field in ("tracknumber", "tracktotal"):
            old = _id3_text(tags, "TRCK")
            old_n, old_t = _split_pair(old[0]) if old else ("", "")
            number, total = _set_pair(old_n, old_t, value if field == "tracknumber" else None,
                                      value if field == "tracktotal" else None)
            tags.delall("TRCK")
            tags.add(TRCK(encoding=3, text=[number + ("/" + total if total else "")]))
        elif field in ("discnumber", "disctotal"):
            old = _id3_text(tags, "TPOS")
            old_n, old_t = _split_pair(old[0]) if old else ("", "")
            number, total = _set_pair(old_n, old_t, value if field == "discnumber" else None,
                                      value if field == "disctotal" else None)
            tags.delall("TPOS")
            tags.add(TPOS(encoding=3, text=[number + ("/" + total if total else "")]))
        else:
            raise TagAdapterError(f"Field {field} has no ID3 mapping.")
        written.append(field)
    audio.save()
    return written


def _write_mp4(audio: MP4, changes: dict[str, str]) -> list[str]:
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    written: list[str] = []
    for field, value in changes.items():
        if field in MP4_ATOM_MAP:
            tags[MP4_ATOM_MAP[field]] = [value]
        elif field in ("tracknumber", "tracktotal", "discnumber", "disctotal"):
            atom = "trkn" if field.startswith("track") else "disk"
            number_key, total_key = ("tracknumber", "tracktotal") if atom == "trkn" else ("discnumber", "disctotal")
            old = tags.get(atom) or []
            old_n = str(old[0][0]) if old else ""
            old_t = str(old[0][1]) if old else ""
            number, total = _set_pair(old_n, old_t,
                                      value if field == number_key else None,
                                      value if field == total_key else None)
            tags[atom] = [(int(number or 0), int(total or 0))]
        elif field in MP4_FREEFORM_MAP:
            atom = "----:com.apple.iTunes:" + MP4_FREEFORM_MAP[field]
            tags[atom] = [MP4FreeForm(value.encode("utf-8"), dataformat=MP4FreeForm.FORMAT_TEXT)]
        else:
            raise TagAdapterError(f"Field {field} has no MP4 mapping.")
        written.append(field)
    audio.save()
    return written


def _write_generic(audio: Any, family: str, changes: dict[str, str]) -> list[str]:
    tags = getattr(audio, "tags", None)
    if tags is None:
        if not hasattr(audio, "add_tags"):
            raise TagAdapterError(f"{family} container cannot create tags.")
        audio.add_tags()
        tags = audio.tags
    written: list[str] = []
    mapping = VORBIS_MAP if family == "vorbis" else APE_MAP if family == "ape" else ASF_MAP
    for field, value in changes.items():
        if field not in mapping:
            raise TagAdapterError(f"Field {field} has no {family} mapping.")
        if family == "ape":
            if not isinstance(value, str) or "\0" in value:
                raise TagAdapterError("Expected one APE text value")
            if mapping[field] in tags and not isinstance(tags[mapping[field]], APETextValue):
                raise TagAdapterError("Refusing to replace a non-text APE item")
        if family == "ape" and field in ("tracknumber", "tracktotal", "discnumber", "disctotal"):
            base = "Track" if field.startswith("track") else "Disc"
            old_vals = _dict_lookup(tags, [base])
            if len(old_vals) > 1:
                raise TagAdapterError("Ambiguous APE track or disc position")
            old_n, old_t = _split_pair(old_vals[0]) if old_vals else ("", "")
            number_key, total_key = ("tracknumber", "tracktotal") if base == "Track" else ("discnumber", "disctotal")
            number, total = _set_pair(old_n, old_t,
                                      value if field == number_key else None,
                                      value if field == total_key else None)
            tags[base] = number + ("/" + total if total else "")
        elif family == "asf" and field == "tracktotal":
            # ASF/Picard has no standard total-tracks field. The writer filters
            # this before calling the adapter; direct calls fail closed.
            raise TagAdapterError(f"ASF has no standard mapping for {field}; not written.")
        elif family == "asf" and field in ("discnumber", "disctotal"):
            # WM/PartOfSet combines disc number and total discs. Update one
            # component without discarding the other component if present.
            old_values = _dict_lookup(tags, ["WM/PartOfSet"])
            old_number, old_total = _split_pair(old_values[0]) if old_values else ("", "")
            number = value if field == "discnumber" else old_number
            total = value if field == "disctotal" else old_total
            combined = number + ("/" + total if total else "")
            tags[mapping[field]] = [ASFUnicodeAttribute(combined)]
        elif family == "asf":
            tags[mapping[field]] = [ASFUnicodeAttribute(value)]
        else:
            tags[mapping[field]] = [value] if family == "vorbis" else value
        written.append(field)
    audio.save()
    return written


def write_normalized_tags(path: str | Path, changes: dict[str, Any]) -> dict[str, Any]:
    """Write only the supplied normalized fields and return adapter details.

    Caller must first ensure ordinary fields are missing or equal. This
    function independently refuses conflicts; LOSSLESS_CHECK is replaceable.
    """
    clean: dict[str, str] = {}
    for raw_key, raw_value in changes.items():
        key = str(raw_key).strip().lower()
        if key not in WRITABLE_FIELDS:
            raise TagAdapterError(f"Field is not writable: {key}")
        if isinstance(raw_value, (list, tuple)):
            value = "; ".join(str(v).strip() for v in raw_value if str(v).strip())
        else:
            value = str(raw_value).strip()
        if value:
            clean[key] = value
    if not clean:
        return {"format_family": None, "written": [], "note": "No tag changes requested."}

    _, current, family = read_normalized_tags(path)
    if family == "id3-readonly": raise TagAdapterError("Raw AAC is read-only")
    for key, value in clean.items():
        if key == "lossless_check":
            continue
        # track/disc number and totals are stored as separate normalized values.
        existing = first_tag(current, key)
        if existing:
            if existing.casefold() != value.casefold():
                raise TagAdapterError(
                    f"Refusing to overwrite conflicting {key}: existing={existing!r}, proposed={value!r}"
                )
            raise TagAdapterError(
                f"Field {key} is already present; remove it from the proposed changes."
            )
    audio = open_audio(path)
    if family == "id3":
        written = _write_id3(audio, clean)
    elif family == "mp4":
        written = _write_mp4(audio, clean)
    else:
        written = _write_generic(audio, family, clean)
    return {"format_family": family, "written": written}


def inspect_file(path: str | Path) -> dict[str, Any]:
    audio, tags, family = read_normalized_tags(path)
    info = getattr(audio, "info", None)
    duration = getattr(info, "length", None) if info is not None else None
    return {
        "file": str(Path(path).resolve()),
        "mutagen_type": type(audio).__name__,
        "format_family": family,
        "read_supported": True,
        "write_supported": True,
        "duration_seconds": duration,
        "normalized_tags": tags,
    }




def matches_canonical(observed,desired):
    # Empty optional identity values are intentionally omitted from newly
    # normalized copies rather than retaining an unrelated external ID.
    for key,value in desired.items():
        if observed.get(key,[])!=([value] if value else []):
            return False
    return True

def _unrelated_snapshot(audio,family,owned):
    """Conservative read-back of non-owned fields and embedded artwork.

    Use stable raw value representations rather than collapsing normalized
    aliases. If a format-specific value does not round-trip, fail closed.
    """
    import hashlib
    tags=audio.tags
    values={}
    if tags is not None:
        for key,value in tags.items():
            if owned(key,value):continue
            # repr retains binary payload and frame attributes for Mutagen
            # objects; explicit binary/image-format fields cover MP4 covers.
            raw=repr(value).encode('utf-8','backslashreplace')
            values[str(key)]=hashlib.sha256(raw).hexdigest()
            if family=='mp4' and str(key)=='covr':
                values['@mp4_cover_formats']=[(int(v.imageformat),hashlib.sha256(bytes(v)).hexdigest()) for v in value]
        if family=='id3':
            values['@unknown_frames']=[hashlib.sha256(bytes(v)).hexdigest() for v in getattr(tags,'unknown_frames',[])]
    if isinstance(audio,FLAC):
        values['@flac_pictures']=[(q.mime,int(q.type),q.desc,q.width,q.height,q.depth,q.colors,hashlib.sha256(q.data).hexdigest()) for q in audio.pictures]
    return values

def replace_canonical(path,desired):
    """Only for a private independent staging copy. Preserve unrelated frames,
    atoms, comments and pictures. Remove recognized conflicting aliases.
    """
    audio,_,family=read_normalized_tags(path)
    if family not in ('vorbis','id3','mp4','ape','asf'):
        raise TagAdapterError('No supported safe canonical writer for this format')
    if audio.tags is None:audio.add_tags()
    tags=audio.tags
    clean={k:v for k,v in desired.items() if v}
    if family=='vorbis':
        keys={VORBIS_MAP[k].casefold() for k in desired if k in VORBIS_MAP}
        keys.update({'musicbrainz_recordingid','musicbrainz_trackid','totaltracks','totaldiscs','album_artist','albumartists'})
        owned=lambda key,value:key.casefold() in keys
        before=_unrelated_snapshot(audio,family,owned)
        for key in list(tags.keys()):
            if key.casefold() in keys:del tags[key]
        for key,value in clean.items():
            if key in VORBIS_MAP:tags[VORBIS_MAP[key]]=[value]
        audio.save()
    elif family=='mp4':
        keys={MP4_ATOM_MAP[k].casefold() for k in desired if k in MP4_ATOM_MAP}
        keys.update(('----:com.apple.iTunes:'+MP4_FREEFORM_MAP[k]).casefold() for k in desired if k in MP4_FREEFORM_MAP)
        keys.update({'trkn','disk','----:com.apple.itunes:musicbrainz_recordingid'})
        owned=lambda key,value:key.casefold() in keys
        before=_unrelated_snapshot(audio,family,owned)
        for key in list(tags.keys()):
            if key.casefold() in keys:del tags[key]
        _write_mp4(audio,clean)
    elif family in ('ape','asf'):
        # Remove known aliases only, retaining arbitrary non-catalog fields,
        # including binary embedded pictures. Pair fields are rebuilt together.
        mapping=APE_MAP if family=='ape' else ASF_MAP
        keys={mapping[k].casefold() for k in desired if k in mapping}
        keys.update({'musicbrainz_recordingid','musicbrainz_trackid','musicbrainz_albumid','musicbrainz_releasegroupid','musicbrainz_releasetrackid','musicbrainz_artistid','musicbrainz_albumartistid','totaltracks','total tracks','tracktotal','totaldiscs','total discs','disctotal','album_artist','albumartists','albumartist','date','tracknumber','releasecountry'})
        if family=='asf':keys.update({'artist','artists'})
        owned=lambda key,value:key.casefold() in keys
        before=_unrelated_snapshot(audio,family,owned)
        for key in list(tags.keys()):
            if key.casefold() in keys:del tags[key]
        if family=='asf':
            # ASF has no standard total-track field. Existing readers support
            # this conventional custom field; write it without inventing an ID.
            total=clean.pop('tracktotal',None)
            if total:tags['TRACKTOTAL']=[ASFUnicodeAttribute(total)]
        _write_generic(audio,family,clean)
    else:
        descriptions={ID3_TXXX_MAP[k].casefold() for k in desired if k in ID3_TXXX_MAP}
        descriptions.update({'musicbrainz recording id','musicbrainz_recordingid','musicbrainz track id','musicbrainz release track id','musicbrainz_trackid','tracktotal','disctotal','musicbrainz_releasetrackid'})
        frames={ID3_SIMPLE_FRAME[k] for k in desired if k in ID3_SIMPLE_FRAME}|{'TRCK','TPOS','TYER','TDAT'}
        def owned(key,value):
            return value.FrameID in frames or key in ('UFID:http://musicbrainz.org','UFID:https://musicbrainz.org') or (value.FrameID=='TXXX' and value.desc.casefold() in descriptions)
        before=_unrelated_snapshot(audio,family,owned)
        for frame in list(tags.getall('TXXX')):
            if frame.desc.casefold() in descriptions:tags.delall(frame.HashKey)
        for field in desired:
            if field in ID3_SIMPLE_FRAME:tags.delall(ID3_SIMPLE_FRAME[field])
        for key in ('TRCK','TPOS','TYER','TDAT','UFID:http://musicbrainz.org','UFID:https://musicbrainz.org'):
            tags.delall(key)
        _write_id3(audio,clean)
    reopened,actual,actual_family=read_normalized_tags(path)
    if actual_family!=family or _unrelated_snapshot(reopened,family,owned)!=before:
        raise TagAdapterError('Unrelated metadata or embedded artwork did not round-trip')
    # Recording alias is verified through recordingid, not an independent
    # value. The normal readers deliberately expose it twice.
    if not matches_canonical(actual,desired):
        raise TagAdapterError('Canonical tag read-back differed from requested values')

def has_conflicting_aliases(path,desired):
    # Normalized readers intentionally collapse common aliases. Inspect raw
    # tag keys before declaring a file already canonical; if legacy aliases
    # are present, prepare a fresh copy and normalize those fields.
    audio,_,family=read_normalized_tags(path)
    tags=audio.tags or {}
    if family=='vorbis':
        extra={'musicbrainz_recordingid','totaltracks','totaldiscs','album_artist','albumartists'}
        return any(k.casefold() in extra for k in tags.keys())
    if family=='mp4':
        return any(k.casefold()=='----:com.apple.itunes:musicbrainz_recordingid' for k in tags.keys())
    if family=='id3':
        extra={'musicbrainz recording id','musicbrainz_recordingid','musicbrainz release track id','musicbrainz_trackid','tracktotal','disctotal','musicbrainz_releasetrackid'}
        return any(frame.desc.casefold() in extra for frame in tags.getall('TXXX'))
    return False

