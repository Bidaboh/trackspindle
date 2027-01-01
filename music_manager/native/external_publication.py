"""Read-only evidence for occupied share directories. Never grants write authority."""
from collections import Counter
from dataclasses import dataclass
import stat
import hashlib
import os
from pathlib import Path

from . import conversion, discovery, metadata, retention, space
from .models import Location


@dataclass
class Inventory:
    snapshot: dict
    registrations: dict
    audio: dict
    counts: dict
    issues: dict
    entries: dict


def stamp(info):
    return discovery.signature(info), info.st_ctime_ns, info.st_mode


def snapshot(directory):
    with retention.open_directory(directory) as fd:
        info = os.fstat(fd)
        entries = {name: os.stat(name, dir_fd=fd, follow_symlinks=False) for name in os.listdir(fd)}
        if stamp(os.fstat(fd)) != stamp(info) or stamp(directory.lstat()) != stamp(info):
            raise ValueError('Directory changed')
        return {'': info, **entries}


def revision(entries):
    return {name: stamp(info) for name, info in entries.items()}


def registrations(root, directory, *, lock=False):
    prefix = str(directory.relative_to(root)) + '/'
    rows = Location.objects.filter(role='share', root=str(root), present=True,
                                   **retention.folder_prefix(prefix)).order_by('pk')
    if lock:
        rows = rows.select_for_update(of=('self',))
    return {row.relative_path: row for row in rows.select_related('asset').defer('observed_tags')}


def registration_revision(rows):
    return {key: (row.pk, row.generation, row.track_id, row.asset_id, row.managed,
                  row.signature, row.portable_signature, row.path_key,
                  row.asset.sha256 if row.asset_id else None) for key, row in rows.items()}


def inspect(root, directory, tracks, config, *, history=()):
    entries = snapshot(directory)
    rows = registrations(root, directory)
    patterns = discovery.exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    expected = {track.pk for track in tracks}
    historical = {(v.get('name'), v.get('track'), v.get('sha256'))
                  for v in history if isinstance(v, dict) and v.get('track')}
    counts, issues = Counter(), Counter()
    audio, seen, labels = {}, set(), {}
    for name, info in entries.items():
        if not name:
            continue
        name.encode('utf-8')
        path = directory / name
        key = str(path.relative_to(root))
        if not stat.S_ISREG(info.st_mode) or name.startswith('.'):
            labels[name] = 'hidden or unsafe entry'
            issues['hidden or unsafe entry'] += 1
            continue
        suffix = path.suffix.casefold()
        row = rows.get(key)
        if suffix not in discovery.AUDIO_SUFFIXES:
            if suffix in {'.jpg', '.jpeg', '.png', '.webp'}:
                labels[name] = 'image sidecars'
                counts['image sidecars'] += 1
            elif suffix in {'.nfo', '.lrc', '.txt', '.log', '.cue', '.m3u', '.m3u8'}:
                labels[name] = 'metadata sidecars'
                counts['metadata sidecars'] += 1
            else:
                labels[name] = 'unknown files'
                issues['unknown files'] += 1
            continue
        seen.add(key)
        if discovery.excluded_path(key, patterns):
            labels[name] = 'excluded audio'
            issues['excluded audio'] += 1
        elif not row:
            labels[name] = 'unregistered audio'
            issues['unregistered audio'] += 1
        elif not row.track_id or not row.asset_id:
            labels[name] = 'unresolved registration'
            issues['unresolved registration'] += 1
        elif (row.path_key != discovery.path_key('share', root, key)
              or not discovery.observation_matches(info, row.signature, row.portable_signature)):
            labels[name] = 'changed registration'
            issues['changed registration'] += 1
        elif row.track_id not in expected:
            labels[name] = 'different track or edition'
            issues['different track or edition'] += 1
        elif row.managed and (name, str(row.track_id), row.asset.sha256) not in historical:
            labels[name] = 'managed audio without publication evidence'
            issues['managed audio without publication evidence'] += 1
        elif row.track_id in audio:
            labels[name] = 'duplicate placements'
            issues['duplicate placements'] += 1
        else:
            labels[name] = 'registered placement, audio unchecked'
            audio[row.track_id] = (path, row)
    if stale := len(rows.keys() - seen):
        issues['unmatched registrations'] = stale
    if missing := len(expected - audio.keys()):
        issues['missing verified placements'] = missing
    counts['registered tracks'] = len(audio)
    return Inventory(revision(entries), registration_revision(rows), audio, dict(counts), dict(issues), labels)


def checked_digest(path, expected, size, copy=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with retention.open_directory(path.parent) as parent, os.fdopen(
            os.open(path.name, flags, dir_fd=parent), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stamp(info) != expected or info.st_size != size:
            raise ValueError('Audio file changed')
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError('Truncated audio file')
            remaining -= len(chunk)
            digest.update(chunk)
            if copy is not None:
                copy.write(chunk)
        if stamp(os.fstat(stream.fileno())) != expected or stamp(path.lstat()) != expected:
            raise ValueError('Audio file changed')
        return digest.hexdigest()


class AudioMismatch(ValueError):
    """Fixed text safe to display with the placement that needs review."""


def verify_track(profile, source, location, path, row, expected, config, previous):
    """Reuse a successful comparison only for freshly authenticated byte pairs."""
    plan = conversion.catalog_plan(profile, location)
    if plan['action'] == 'INCOMPATIBLE' or discovery.checked_path(row, config) != path:
        raise AudioMismatch('Ineligible source or destination')
    extensions = {'mp3': {'.mp3'}, 'aiff': {'.aiff', '.aif'}, 'flac': {'.flac'}}
    if path.suffix.casefold() not in extensions[plan['codec']]:
        raise AudioMismatch('Wrong profile extension')
    technical = location.asset.technical
    parameters = {k: technical.get(k) for k in (
        'effective_bit_depth', 'declared_bit_depth', 'sample_rate', 'channels', 'format_family', 'codec')}
    key = dict(version=1, profile=profile, track=str(row.track_id), source=location.asset.sha256,
               output=row.asset.sha256, plan=plan, parameters=parameters)
    if previous == key and checked_digest(path, expected, row.asset.size) == row.asset.sha256:
        return key
    # Work only on private, byte-checked copies. Never pass a share path to an encoder.
    pcm = max(space.pcm_bytes(technical), space.pcm_bytes(row.asset.technical))
    budget = row.asset.size + location.asset.size + 3 * pcm + space.MIB
    from .erase_paths import temporary_directory
    with space.reserve(config, scratch=budget, build=True), temporary_directory(prefix='mm-compare-') as tmp:
        work = Path(tmp)
        candidate = work / ('candidate' + path.suffix)
        original = work / ('source' + source.suffix)
        with candidate.open('xb') as copy:
            if checked_digest(path, expected, row.asset.size, copy) != row.asset.sha256:
                raise AudioMismatch('Registered audio changed')
        with original.open('xb') as copy:
            if checked_digest(source, stamp(source.lstat()), location.asset.size, copy) != location.asset.sha256:
                raise AudioMismatch('Source audio changed')
        info = conversion.probe(original, 'ffprobe')
        if (not info['declared_bit_depth'] or technical['effective_bit_depth'] > info['declared_bit_depth']
                or any(info[k] != technical[k] for k in ('sample_rate', 'channels'))
                or conversion.compatibility(profile, {**info, 'family': technical['format_family'],
                    'effective_bit_depth': technical['effective_bit_depth'], 'path': str(source)}) != plan):
            raise AudioMismatch('Permanent source parameters changed')
        try:
            conversion.verify_audio(original, candidate, technical, plan, 'ffmpeg', 'ffprobe', work)
        except ValueError as exc:
            raise AudioMismatch('Profile format or decoded audio did not match') from exc
        if plan['codec'] == 'mp3':
            reference = work / 'reference.mp3'
            conversion.convert(original, reference, plan, 'ffmpeg')
            if metadata.proof(reference, paired=True) != metadata.proof(candidate, paired=True):
                raise AudioMismatch('MP3 source equivalence unproven')
    return key
