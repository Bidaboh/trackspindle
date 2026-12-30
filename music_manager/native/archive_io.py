"""Private archive I/O shared by exports, safety backups and both import paths."""
import hashlib
import logging
import os
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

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
def private_directory(folder, *, create=False):
    """Pin an absolute, link-free directory, optionally creating private children."""
    folder = Path(folder)
    if folder.anchor != '/' or len(folder.parts) < 2 or '..' in folder.parts:
        raise ValueError('Unsafe backup directory')
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open('/', flags)
    try:
        for part in folder.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if os.fstat(fd).st_mode & 0o077:
            raise ValueError('Backup directory must be private (0700)')
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class _Stage:
    folder: Path
    parent: int
    name: str
    stream: BinaryIO

    def check(self, name=None, *, links=None):
        opened = os.fstat(self.stream.fileno())
        named = os.stat(name or self.name, dir_fd=self.parent, follow_symlinks=False)
        if (not os.path.samestat(opened, named) or not stat.S_ISREG(opened.st_mode)
                or opened.st_mode & 0o077 or (links is not None and opened.st_nlink != links)):
            raise ValueError('Backup stage identity or permissions changed. Inspect backup storage.')
        return opened

    def check_folder(self):
        with private_directory(self.folder) as current:
            if not os.path.samestat(os.fstat(self.parent), os.fstat(current)):
                raise ValueError('Backup directory changed during transfer')

    def link(self, target):
        if target.parent != self.folder:
            raise ValueError('Unexpected backup destination')
        self.check_folder()
        self.check(links=1)
        os.link(self.name, target.name, src_dir_fd=self.parent, dst_dir_fd=self.parent,
                follow_symlinks=False)
        self.check(target.name, links=2)

    def remove(self, name=None):
        self.check(name)
        os.unlink(name or self.name, dir_fd=self.parent)


def _new_stage(folder, parent, *, upgrade=False, buffering=-1):
    name = ('.upgrade-' + uuid.uuid4().hex + '.dump' if upgrade
            else '.mm-backup-' + uuid.uuid4().hex)
    flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    return _Stage(folder, parent, name, os.fdopen(fd, 'w+b', buffering=buffering))


def private_spool(folder):
    """Return an unbuffered anonymous descriptor before accepting any upload bytes."""
    with private_directory(folder) as parent:
        stage = _new_stage(folder, parent, buffering=0)
        try:
            stage.remove()
            if os.fstat(stage.stream.fileno()).st_nlink:
                raise ValueError('Browser backup spool has an unexpected link')
            return stage.stream
        except BaseException:
            stage.stream.close()
            raise


@contextmanager
def private_stage(folder, *, upgrade=False):
    with private_directory(folder) as parent:
        stage = _new_stage(folder, parent, upgrade=upgrade)
        with stage.stream:
            try:
                stage.check(links=1)
                yield stage, stage.stream
            finally:
                # A changed name is never cleanup authority. Preserve uncertain
                # entries, including after a successful live restore commit.
                try:
                    stage.remove()
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    logging.getLogger(__name__).warning(
                        'Temporary upgraded archive remains: %s' if upgrade else
                        'Temporary backup stage remains: %s', stage.name)


def publish(stage, archive, manifest, signed):
    """Publish only complete files. The final manifest is the visibility marker."""
    with private_stage(archive.parent) as (marker, stream):
        stream.write(signed)
        stream.flush()
        os.fsync(stream.fileno())
        if not os.path.samestat(os.fstat(stage.parent), os.fstat(marker.parent)):
            raise ValueError('Backup directory changed while preparing manifest')
        stage.link(archive)
        try:
            os.fsync(stage.parent)
            stage.check(archive.name, links=2)
            marker.link(manifest)
        except Exception:
            # Roll back our archive only before the manifest becomes visible.
            try:
                os.stat(manifest.name, dir_fd=marker.parent, follow_symlinks=False)
            except FileNotFoundError:
                stage.remove(archive.name)
            raise
        os.fsync(marker.parent)
        stage.check_folder()
        stage.check(archive.name, links=2)
        marker.check(manifest.name, links=2)


def export_dump(stream, folder, config, env, report, phase):
    """Apply the same rolling reserve to live, safety and migrated dumps."""
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(['pg_dump', '--format=custom', '--no-owner', '--no-privileges'],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors) as process:
            try:
                result = transfer(iter(lambda: process.stdout.read(BLOCK), b''),
                                  stream, folder, config, report, phase)
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                raise
            if process.wait() != 0:
                raise RuntimeError('pg_dump failed. Inspect PostgreSQL service logs')
            return result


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
    with private_directory(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError('Use private regular backup files (0600)')
    return os.fdopen(fd, 'rb')
