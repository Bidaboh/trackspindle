"""Private postorder reset receipts. No media data or paths in progress reports.

Progress contains files, directories, logical bytes and current role. Only
erase callbacks after a durable unlink prefix include the binary stream offset.
Recompute prefix counters on restart. The caller authenticates the private
stream and binds its summary and cursor to the reviewed reset before use.
"""
from contextlib import ExitStack, contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from . import backups, logfiles, retention
from .configuration import ROLES

_MARKER = '.trackspindle-scratch'
_CONTENT = b'TrackSpindle private conversion workspace v1\n'


def scratch_path():
    return Path(tempfile.gettempdir()) / f'trackspindle-{os.geteuid()}-scratch'


def _paths(config):
    return {**{role: Path(config[key]) for role, key in ROLES.items()},
            'logs': logfiles.DIRECTORY, 'scratch': scratch_path(),
            'backups': Path(config['BACKUP_DIRECTORY_PATH'])}


def _identity(info):
    # Device numbers are only meaningful to samestat within a single pass.
    return [info.st_ino, info.st_mode, info.st_uid, info.st_gid]


def _stable(info):
    return [*_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _assert(value, message):
    if not value:
        raise ValueError(message)


def _private(info):
    _assert(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            'Use private, application-owned scratch, log and backup directories.')


def _check_scratch(fd):
    marker = os.open(_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(marker)
        _private(info)
        _assert(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and os.read(marker, len(_CONTENT) + 1) == _CONTENT,
                'Unrecognized application scratch directory. Inspect it privately.')
    finally:
        os.close(marker)


@contextmanager
def _roots(config, selected):
    paths = _paths(config)
    _assert(config['MEDIA_WRITE_ENABLED'] and set(selected) <= paths.keys(),
            'Check reset scope and media write permission.')
    for role, root in paths.items():
        _assert(root.anchor == '/' and len(root.parts) > 2 and '..' not in root.parts,
                'Reset requires absolute, dedicated subdirectories.')
        for other, path in paths.items():
            _assert(role == other or not root.is_relative_to(path), 'Reset paths overlap.')
    with ExitStack() as stack:
        opened = {}
        for role, path in paths.items():
            try:
                fd = stack.enter_context(retention.open_directory(path))
            except FileNotFoundError:
                if role in ('logs','scratch','backups'):
                    continue
                raise ValueError('Missing music root. Check the configured paths and mounts.') from None
            info = os.fstat(fd)
            if role in ('logs','scratch') or role == 'backups' and role in selected:
                _private(info)
            if role == 'scratch':
                _check_scratch(fd)
            _assert(not any(os.path.samestat(info, os.fstat(other)) for other in opened.values()),
                    'Two reset roots refer to the same directory.')
            opened[role] = fd
        # The paths can be lexically disjoint yet name the same directory
        # through a bind alias. Protect even the ancestors of missing roots.
        parents = {parent for path in paths.values() for parent in path.parents}
        for parent in parents | {Path.cwd()}:
            try:
                with retention.open_directory(parent) as fd:
                    info = os.fstat(fd)
                    _assert(not any(os.path.samestat(info, os.fstat(other)) for other in opened.values()),
                            'A reset root aliases a protected directory or parent.')
            except FileNotFoundError:
                continue
        yield paths, opened


@contextmanager
def _entry(parent, name, directory):
    """Reject nested mount crossings, including bind mounts, without probing storage."""
    # Linux openat2, supported on the project's linux/amd64 target. No
    # fallback to an unrestricted open when the kernel cannot enforce this.
    flags = (os.O_DIRECTORY | os.O_RDONLY if directory else os.O_PATH) | os.O_NOFOLLOW | os.O_CLOEXEC
    how = (ctypes.c_uint64 * 3)(flags, 0, 0x01 | 0x04)  # NO_XDEV | NO_SYMLINKS
    fd = _syscall(437, parent, os.fsencode(name), ctypes.byref(how), ctypes.sizeof(how))
    if fd < 0:
        raise OSError(ctypes.get_errno(), 'Cannot safely open reset entry. Check permissions, links and nested mounts.')
    try:
        yield fd
    finally:
        os.close(fd)


_syscall = ctypes.CDLL(None, use_errno=True).syscall
_syscall.restype = ctypes.c_long


def _check_root(path, fd):
    with retention.open_directory(path) as current:
        _assert(os.path.samestat(os.fstat(fd), os.fstat(current)), 'Reset root changed.')


def _entries(role, parent, components):
    """Visit only recognized app names in auxiliary storage."""
    with os.scandir(parent) as entries:
        for entry in entries:
            name = entry.name
            if not components:
                if role == 'logs' and name not in logfiles.NAMES:
                    continue
                if role == 'backups' and not re.fullmatch(r'[0-9a-f]{32}\.(dump|json)', name):
                    continue
                if role == 'scratch' and not re.fullmatch(
                        r'(music-scan-|mm-compare-|mm-pcm-|scanner-report-)[a-z0-9_]{8}', name):
                    continue
            yield name


def _walk(role, parent, other_roots, components=(), ancestors=(), *, preflight=False):
    before = os.fstat(parent)
    checked = False
    for name in _entries(role, parent, components):
        if preflight and not checked:
            # Fail before removing anything if a later nonempty directory
            # cannot be changed or synced for the durable progress cursor.
            _assert(os.access('.', os.W_OK | os.X_OK, dir_fd=parent, effective_ids=True),
                    'Reset requires permission to remove entries in every selected folder.')
            os.fsync(parent)
            checked = True
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if preflight and before.st_mode & stat.S_ISVTX:
            _assert(os.geteuid() in (0, before.st_uid, info.st_uid),
                    'A protected directory entry cannot be removed by the application.')
        directory = stat.S_ISDIR(info.st_mode)
        _assert(directory or stat.S_ISREG(info.st_mode),
                'A symbolic link or special file needs manual review before reset.')
        if role in ('logs','backups'):
            _assert(not directory and info.st_uid == os.geteuid() and info.st_nlink == 1,
                    'Unsafe log or backup entry. Preserve it for inspection.')
        if role == 'scratch' and not components:
            _assert(directory, 'Unexpected temporary item. Inspect scratch storage.')
            _private(info)
        with _entry(parent, name, directory) as fd:
            _assert(os.path.samestat(info, os.fstat(fd)), 'Entry changed during reset inspection.')
            parts = (*components, name)
            if directory:
                _assert(not any(os.path.samestat(info, other) for other in other_roots),
                        'Reset paths contain another configured root.')
                yield from _walk(role, fd, other_roots, parts, (*ancestors, _identity(info)),
                                 preflight=preflight)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            active = role == 'logs' and name == logfiles.ACTIVE
            _assert(_stable(info) == _stable(current) or
                    active and _identity(info) == _identity(current) and current.st_size >= info.st_size,
                    'Entry changed during reset inspection.')
            # Removing another name of a hardlinked file changes its ctime.
            stamp = _stable(info)
            if role == 'raw' or info.st_nlink > 1:
                stamp[-1] = None
            if active:
                stamp[-2:] = [None, None]
            yield [role, parts, ancestors, stamp]
    _assert(_stable(before) == _stable(os.fstat(parent)), 'Directory changed during reset inspection.')


def _counts():
    return dict(files=0, directories=0, bytes=0)


def _count(counts, stamp):
    if stat.S_ISDIR(stamp[1]):
        counts['directories'] += 1
    else:
        counts['files'] += 1
        counts['bytes'] += stamp[4]


def _encode(record):
    return json.dumps(record, ensure_ascii=True, separators=(',', ':')).encode('ascii') + b'\n'


def _inventory(config, selected, stream, progress, paths, opened):
    result, total = {}, _counts()
    last = time.monotonic()
    for role, path in paths.items():
        if role not in selected and role != 'raw':
            continue
        fd = opened.get(role)
        counts = result[role] = dict(path=str(path), identity=None, **_counts())
        if fd is None:
            continue
        counts['identity'] = _identity(os.fstat(fd))
        other = [os.fstat(v) for k,v in opened.items() if k != role]
        # The protected raw tree can be visited in a different order after
        # restart. Add independent path-bound hashes for a stable inventory.
        fingerprint = 0
        for record in _walk(role, fd, other):
            if role == 'backups':
                name = record[1][0]
                identifier = name.split('.')[0]
                if name.endswith('.json'):
                    backups.verify(config, identifier)
                else:
                    _assert(retention.entry_info(fd,identifier+'.json') is not None,
                            'Backup manifest missing. Review the archive first.')
            _count(counts, record[-1])
            encoded = _encode(record)
            if role in selected:
                stream.write(encoded)
                _count(total, record[-1])
            else:
                fingerprint += int.from_bytes(hashlib.sha256(encoded).digest(), 'big')
            now = time.monotonic()
            if now - last >= 1:
                progress(dict(total, current=role))
                last = now
        if role not in selected:
            counts['fingerprint'] = f'{fingerprint % (1 << 256):064x}'
        _check_root(path, fd)
        progress(dict(total, current=role))
    return result


def inventory(config, selected, stream, progress):
    """Append approved entries to a private binary stream using memory proportional to depth."""
    if not selected:
        return {}
    with _roots(config, selected) as (paths, opened):
        return _inventory(config, selected, stream, progress, paths, opened)


def temporary_directory(*, prefix):
    """Use an application-private area. A matching name alone is not authority."""
    path = scratch_path()
    with retention.open_directory(path.parent) as parent:
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            created = False
        else:
            created = True
    with retention.open_directory(path) as fd:
        _private(os.fstat(fd))
        if created:
            marker = os.open(_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(marker, 'wb') as stream:
                stream.write(_CONTENT)
        # Another worker could have just made this directory. Never
        # claim an unmarked directory, even if it is empty and private.
        for attempt in range(6):
            try:
                _check_scratch(fd)
                break
            except (FileNotFoundError, ValueError):
                if attempt == 5:
                    raise
                time.sleep(0.02)
        _check_root(path,fd)
        return tempfile.TemporaryDirectory(prefix=prefix, dir=path)


def _check_roots(selected, summary, paths, opened, progress):
    roles = set(selected) | {'raw'}
    _assert(set(summary) == roles, 'Reset inventory does not match selected roles.')
    for role in roles:
        current = _identity(os.fstat(opened[role])) if role in opened else None
        _assert(summary[role]['path'] == str(paths[role]) and summary[role]['identity'] == current,
                'A configured root changed. Review its original mount and location.')
        if current:
            _check_root(paths[role], opened[role])
    if 'raw' not in selected:
        protected = _inventory(None, (), None, progress, paths, opened)
        _assert(protected['raw'] == summary['raw'], 'Raw files changed. Review the source library.')


@contextmanager
def _slot(root, parts, ancestors):
    with ExitStack() as stack:
        parent = root
        for name, expected in zip(parts[:-1], ancestors, strict=True):
            parent = stack.enter_context(_entry(parent, name, True))
            _assert(_identity(os.fstat(parent)) == expected, 'Reviewed directory replaced.')
        yield parent


def _matches(info, stamp, *, role, strict):
    if role in ('logs','backups') and info.st_nlink != 1:
        return False
    current = _stable(info)
    if stat.S_ISDIR(info.st_mode) and not strict:
        # Child removals legitimately change directory timestamps and size.
        return current[:4] == stamp[:4]
    if stamp[-2] is None:
        return current[:4] == stamp[:4] and current[4] >= stamp[4]
    if stamp[-1] is None:
        current[-1] = None
    return current == stamp


def _records(stream, selected, opened):
    while line := stream.readline():
        role, parts, ancestors, stamp = json.loads(line)
        _assert(role in selected and role in opened and parts and len(parts) == len(ancestors) + 1
                and all(name and name not in ('.','..') and '/' not in name and '\x00' not in name for name in parts),
                'Unexpected path in reset inventory.')
        yield stream.tell(), role, parts, ancestors, stamp


def _inspect(config, selected, summary, stream, offset, progress, paths, opened, *, strict):
    """Verify the entire remaining tree before unlinking the next entry."""
    _check_roots(selected, summary, paths, opened, progress)
    stream.seek(0)
    last = time.monotonic()
    done = _counts()
    cursor = 0
    remaining = {role: 0 for role in selected}
    started = False
    for end, role, parts, ancestors, stamp in _records(stream, selected, opened):
        if end > offset:
            _assert(cursor >= offset, 'Invalid reset progress cursor.')
            try:
                with _slot(opened[role], parts, ancestors) as parent:
                    info = retention.entry_info(parent, parts[-1])
            except FileNotFoundError:
                info = None
            if info is not None:
                _assert(_matches(info, stamp, role=role, strict=strict), 'A reviewed file or directory changed.')
                remaining[role] += 1
                started = True
                if strict and role == 'backups' and parts[-1].endswith('.json'):
                    backups.verify(config, parts[-1][:-5])
            else:
                # An interruption between unlink and cursor commit may leave a
                # contiguous prefix missing. No scattered gaps are accepted.
                _assert(not strict and not started, 'A reviewed entry is missing. Inspect before continuing.')
        if not started:
            cursor = end
            _count(done, stamp)
        if time.monotonic() - last >= 1:
            progress(dict(done, current=role))
            last = time.monotonic()
    _assert(cursor >= offset, 'Reset progress exceeds the inventory.')
    for role, count in remaining.items():
        if role in opened:
            other = [os.fstat(v) for k,v in opened.items() if k != role]
            for _ in _walk(role, opened[role], other, preflight=True):
                count -= 1
                if time.monotonic() - last >= 1:
                    progress(dict(done,current=role))
                    last = time.monotonic()
        _assert(count == 0, 'Reset contents changed. Unreviewed entries must be preserved.')
    return cursor, done


def erase(config, selected, summary, stream, offset, progress, *, resume=False, on_verified):
    """Invoke the caller's durable authorization after all checks, before the first unlink."""
    if not selected:
        return _counts()
    _assert(callable(on_verified) and type(resume) is bool and type(offset) is int
            and offset >= 0 and (resume or not offset), 'Invalid reset authorization or progress.')
    with _roots(config, selected) as (paths, opened):
        cursor, done = _inspect(config, selected, summary, stream, offset, progress, paths, opened, strict=not resume)
        on_verified()
        stream.seek(cursor)
        last = time.monotonic()
        for end, role, parts, ancestors, stamp in _records(stream, selected, opened):
            with _slot(opened[role], parts, ancestors) as parent:
                directory = stat.S_ISDIR(stamp[1])
                name = parts[-1]
                with _entry(parent, name, directory) as fd:
                    _assert(_matches(os.fstat(fd), stamp, role=role, strict=False), 'Reviewed item changed before removal.')
                    _check_root(paths[role], opened[role])
                    if ancestors:
                        _check_root(paths[role].joinpath(*parts[:-1]), parent)
                    now = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    _assert(os.path.samestat(now,os.fstat(fd)) and _matches(now, stamp, role=role, strict=False),
                            'Directory entry changed before removal.')
                    (os.rmdir if directory else os.unlink)(name, dir_fd=parent)
                os.fsync(parent)
            cursor = end
            _count(done, stamp)
            if time.monotonic() - last >= 1:
                progress(dict(done, current=role, offset=cursor))
                last = time.monotonic()
        progress(dict(done, current='verification', offset=cursor))
        _check_roots(selected, summary, paths, opened, progress)
        for role in selected:
            if role in opened:
                _assert(not any(_entries(role, opened[role], ())), 'Unexpected files remain. Inspect the reset scope.')
        return done
