"""Protect exact audio before detaching a placement, without requiring raw."""
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from . import acoustic, configuration, discovery, identifiers, pcm, retention
from .models import AudioAsset, FileOperation, Fingerprint, Job, Location, MaintenanceEvent

log = logging.getLogger(__name__)


@dataclass
class Prepared:
    location: Location
    asset: AudioAsset
    source: Path
    root: Path
    relative: str
    path: Path
    journal: MaintenanceEvent
    installed: os.stat_result | None = None
    held: Location | None = None


def prepare(location, config, review_id):
    """Bind the intent to one observed source and one private, no-replace name."""
    if not config['MEDIA_WRITE_ENABLED'] or config != configuration.effective():
        raise ValueError('Enable media writes to protect the audio before returning it to review.')
    if (location.role not in ('pre-share', 'jellyfin', 'raw', 'hold')
            or not location.present or not location.asset_id
            or location.path_key != discovery.path_key(location.role, location.root, location.relative_path)
            or (location.role == 'hold' and Path(location.relative_path).parts[:1] != ('.review-hold',))):
        raise ValueError('Select a current original or permanent audio source.')
    asset = location.asset
    source = discovery.checked_path(location, config)
    suffix = source.suffix.lower()
    if (source != retention.safe_path(location.root, location.relative_path)
            or suffix not in discovery.AUDIO_SUFFIXES or asset.quality.get('publication_derivative')
            or not re.fullmatch('[0-9a-f]{64}', asset.sha256)):
        raise ValueError('No verified source audio is available for review.')
    root = retention.role_root(config, 'hold')
    relative = f'.review-hold/{uuid.UUID(str(review_id))}/{asset.sha256}{suffix}'
    path = retention.safe_path(root, relative)
    # An interruption here can leave an extra private link, never a removed
    # original. Record its name before touching disk, even before a job exists.
    journal = MaintenanceEvent.objects.create(kind='review_return_hold', state='preparing', details={
        'source': str(location.pk), 'root': str(root), 'relative': relative, 'sha256': asset.sha256})
    return Prepared(location, asset, source, root, relative, path, journal)


def _matches(info, installed):
    return (info and stat.S_ISREG(info.st_mode) and discovery.signature(info) == discovery.signature(installed)
            and info.st_ctime_ns == installed.st_ctime_ns)


def _verify_names(prepared):
    for path in (prepared.source, prepared.path):
        with retention.open_directory(path.parent) as parent:
            if not _matches(retention.entry_info(parent, path.name), prepared.installed):
                raise ValueError('The audio changed while being protected for review.')


def _private_directory(prepared):
    # Pin every directory when creating a child. Flush the child entries
    # as well as the eventual hardlink before allowing a placement change.
    folder = prepared.root
    for part in Path(prepared.relative).parent.parts:
        with retention.open_directory(folder) as parent:
            try:
                os.mkdir(part, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            os.fsync(parent)
        folder /= part
    return retention.open_directory(folder)


def _install(prepared, parent):
    loc, asset = prepared.location, prepared.asset
    with retention.open_directory(prepared.source.parent) as src:
        name = prepared.source.name
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=src), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_size != asset.size
                    or not discovery.observation_matches(before, loc.signature, loc.portable_signature)):
                raise ValueError('The selected source has changed. Refresh the library before continuing.')
            os.link(name, prepared.path.name, src_dir_fd=src, dst_dir_fd=parent, follow_symlinks=False)
            # Creating a link itself changes ctime. Pin the post-link value
            # across the digest and the final checks after waiting for locks.
            prepared.installed = os.fstat(stream.fileno())
            if (discovery.signature(prepared.installed) != discovery.signature(before)
                    or hashlib.file_digest(stream, 'sha256').hexdigest() != asset.sha256):
                raise ValueError('Audio differs from the recorded source. The placement was kept.')
            _verify_names(prepared)
            os.fsync(parent)


def _rollback(prepared, parent):
    # A connection loss during commit can be ambiguous. Require the durable
    # uncommitted intent and both original names before removing our own link.
    with transaction.atomic():
        event = MaintenanceEvent.objects.select_for_update().get(pk=prepared.journal.pk, kind='review_return_hold')
        if event.state != 'preparing':
            return
        if prepared.installed is not None:
            _verify_names(prepared)
            if not _matches(retention.entry_info(parent, prepared.path.name), prepared.installed):
                raise ValueError('The protected file changed. Keep it for inspection.')
            os.unlink(prepared.path.name, dir_fd=parent)
            os.fsync(parent)
        event.state = 'rolled_back'
        event.save(update_fields=['state', 'updated_at'])


@contextmanager
def protect(location, config, review_id):
    """Keep this outside the transaction that calls confirm() and receipt()."""
    prepared = prepare(location, config, review_id)
    with retention.resource_lock('native-destination:' + str(prepared.path)):
        with _private_directory(prepared) as parent:
            try:
                _install(prepared, parent)
                yield prepared
            finally:
                try:
                    _rollback(prepared, parent)
                except Exception:
                    log.exception('Check the protected review file for maintenance event %s', prepared.journal.pk)


def confirm(prepared):
    """Inside the placement transaction, recheck rows and names without hashing."""
    source = Location.objects.select_for_update().get(pk=prepared.location.pk)
    asset = AudioAsset.objects.select_for_update().get(pk=prepared.asset.pk)
    fields = ('role', 'root', 'relative_path', 'path_key', 'generation', 'signature', 'portable_signature',
              'present', 'managed', 'track_id', 'asset_id', 'observed_tags')
    if (not prepared.installed
            or any(getattr(source, key) != getattr(prepared.location, key) for key in fields)
            or any(getattr(asset, key) != getattr(prepared.asset, key)
                   for key in ('sha256', 'size', 'quality', 'technical', 'pcm_sha256'))):
        raise ValueError('The source changed while preparing the review. Refresh and try again.')
    _verify_names(prepared)
    prepared.held = Location.objects.create(
        role='hold', root=str(prepared.root), relative_path=prepared.relative,
        path_key=discovery.path_key('hold', prepared.root, prepared.relative),
        signature=discovery.signature(prepared.installed),
        portable_signature=discovery.portable_signature(prepared.installed),
        stable_since=timezone.now(), last_scan=uuid.uuid4(), asset=asset, observed_tags=source.observed_tags)
    return prepared.held


def receipt(prepared, job):
    """Register ownership for the ordinary explicit resolved-hold cleanup."""
    held = prepared.held
    if (not held or job.location_id != held.pk or job.kind != 'raw'
            or job.signature != held.signature or job.generation != held.generation
            or job.result.get('asset_id') != str(held.asset_id)
            or (job.result.get('analysis') or {}).get('sha256') != prepared.asset.sha256):
        raise ValueError('The protected audio does not match this review job.')
    _verify_names(prepared)
    FileOperation.objects.create(job=job, resource_key=held.path_key, source=str(prepared.source),
        destination=str(prepared.path), expected_sha256=prepared.asset.sha256, state='done', details={
            'kind': 'hardlink', 'role': 'hold', 'root': held.root, 'relative': held.relative_path,
            'asset': str(held.asset_id), 'track': None, 'manager_installed': True,
            'installed_signature': held.signature, 'installed_portable_signature': held.portable_signature})
    event = prepared.journal
    if not MaintenanceEvent.objects.filter(pk=event.pk, kind=event.kind, state='preparing', details=event.details).update(
            state='recorded', details={**event.details, 'job': str(job.pk)}, updated_at=timezone.now()):
        raise ValueError('The protected review source could not be registered.')


def analysis(prepared):
    """Reuse measurements of these exact bytes only. Never replay an old match."""
    loc, asset = prepared.location, prepared.asset
    previous = Job.objects.filter(location=loc, generation=loc.generation, kind__in=('raw', 'adopt'),
        result__asset_id=str(asset.pk), result__analysis__sha256=asset.sha256
    ).order_by('-created_at').values_list('result__analysis', flat=True).first() or {}
    if not previous:
        previous = FileOperation.objects.filter(resource_key=loc.path_key, state='done',
            expected_sha256=asset.sha256, job__result__asset_id=str(asset.pk),
            job__result__analysis__sha256=asset.sha256
        ).order_by('-created_at').values_list('job__result__analysis', flat=True).first() or {}
    fp = Fingerprint.objects.filter(asset=asset, algorithm=acoustic.ALGORITHM).values_list('raw', flat=True).first()
    canonical = previous.get('canonical_pcm')
    tags = loc.observed_tags or previous.get('tags', {})
    return dict(version=2, identification_metadata_version=1, sha256=asset.sha256, size=asset.size,
        quality=asset.quality, technical=asset.technical, tags=tags, identifiers=identifiers.claims(tags),
        tag_format=previous.get('tag_format'), cover_hashes=previous.get('cover_hashes', []),
        canonical_pcm=canonical if pcm.key(canonical) == asset.pcm_sha256 else None,
        pcm_reason=previous.get('pcm_reason'), fingerprint=json.loads(fp) if fp else None,
        fingerprint_error=previous.get('fingerprint_error'), scanner=previous.get('scanner'),
        scanner_error=previous.get('scanner_error'), scanner_mode=previous.get('scanner_mode'),
        return_source_checkpoint=True)
