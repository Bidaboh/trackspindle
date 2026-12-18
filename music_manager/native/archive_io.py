"""Private archive I/O shared by exports, safety backups and both import paths."""
import hashlib
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from django.db import connections
from . import space

BLOCK = 1024 * 1024


def reporter(event):
    """Commit occasional byte counts without holding a pool slot during I/O."""
    last = float("-inf")
    def report(phase, size=0, total=None, force=False):
        nonlocal last
        now = time.monotonic()
        if not force and now - last < 3 and phase == event.details.get('phase'):
            return
        event.details = {**event.details, 'phase': phase, 'bytes_processed': size,
                         'bytes_total': total}
        event.save(update_fields=['details', 'updated_at'])
        connections.close_all()
        last = now
    return report


@contextmanager
def private_stage(folder):
    fd, name = tempfile.mkstemp(prefix='.mm-backup-', dir=folder)
    path = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            yield path, stream
    finally:
        path.unlink(missing_ok=True)


def sync_folder(folder):
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(stage, archive, manifest, signed):
    """Publish only complete files. The final manifest is the visibility marker."""
    with private_stage(archive.parent) as (marker, stream):
        stream.write(signed)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stage, archive, follow_symlinks=False)
        try:
            sync_folder(archive.parent)
            os.link(marker, manifest, follow_symlinks=False)
        except Exception:
            # Only release the link just made to this private stage. A crash
            # or a different file at this name needs operator attention.
            try:
                if os.path.samestat(archive.lstat(), stage.lstat()):
                    archive.unlink()
            except FileNotFoundError:
                pass
            raise
        sync_folder(archive.parent)


def transfer(chunks, stream, folder, config, report, phase, total=None, reservation=None):
    """Count and hash the bytes being written, with bounded memory and space checks."""
    # Browser admission already reserved both complete copies; hand that
    # commitment through to the copy instead of reserving it twice.
    if reservation is not None:
        return _copy(chunks, stream, folder, config, report, phase, total, reservation)
    # Imports know their full size. For a streaming dump only reserve the
    # next check window, then recheck capacity as the compressed file grows.
    with space.reserve(config, path=folder, backup=total or 8 * BLOCK):
        return _copy(chunks, stream, folder, config, report, phase, total)


def _copy(chunks, stream, folder, config, report, phase, total, reservation=None):
    count = 0
    sha = hashlib.sha256()
    check_at = 0
    report(phase, 0, total)
    for chunk in chunks:
        if total is not None and count + len(chunk) > total:
            raise ValueError('Archive exceeds signed size')
        if count >= check_at:
            if reservation is not None:
                reservation.check()
            else:
                outstanding = space.totals()
                other = outstanding['media'] + outstanding['scratch'] if config.get('COMBINE_STORAGE_ESTIMATES') else 0
                space.require(folder, other + (total - count if total is not None else 8 * BLOCK), config)
            check_at = count + 8 * BLOCK
        stream.write(chunk)
        sha.update(chunk)
        count += len(chunk)
        if reservation is not None:
            reservation.wrote(len(chunk))
        report(phase, count, total)
    stream.flush()
    os.fsync(stream.fileno())
    if not count or (total is not None and count != total):
        raise ValueError('Archive is empty or differs from the signed size')
    if reservation is not None:
        reservation.resize(reservation.remaining)
        reservation.check()
    else:
        space.require(folder, 0, config)
    return count, sha.hexdigest()


def private_reader(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError('Use private regular backup files (0600)')
    return os.fdopen(fd, 'rb')
