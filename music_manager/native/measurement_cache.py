"""Disposable supervisor-local measurements. No durable cache or identity decisions."""
from collections import OrderedDict
from copy import deepcopy
import shutil
import os
import stat
import threading

_lock = threading.Lock()
_values = OrderedDict()
# Callers admit only small, bounded outputs, never full probes or scanner reports.
_LIMIT = 512


def source_key(path, sha256, size, family, *tools):
    """Exact bytes, input interpretation and installed tools within one app lifetime."""
    suffix = path.suffix.lower()
    # Only self-contained inputs. In particular, do not assume WavPack sidecars
    # or external media references are part of the source's byte digest.
    if suffix not in {'.flac', '.wav', '.wave', '.aif', '.aiff', '.aifc', '.mp3', '.ogg', '.opus'}:
        return None
    if family not in ('flac', 'wav', 'aiff', 'mp3', 'ogg', 'opus'):
        return None
    if not sha256 or type(size) is not int or size <= 0:
        return None
    binaries = []
    try:
        for name in tools:
            binary = shutil.which(name)
            if not binary:
                return None
            info = os.stat(binary)
            if not stat.S_ISREG(info.st_mode):
                return None
            binaries.append((binary, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    except OSError:
        return None
    return (sha256, size, suffix, family, tuple(binaries))


def read(key):
    if key is None:
        return None
    with _lock:
        value = _values.get(key)
        if value is not None:
            _values.move_to_end(key)
    return deepcopy(value)


def remember(key, value):
    if key is None:
        return
    frozen = deepcopy(value)
    with _lock:
        _values[key] = frozen
        _values.move_to_end(key)
        if len(_values) > _LIMIT:
            _values.popitem(last=False)
