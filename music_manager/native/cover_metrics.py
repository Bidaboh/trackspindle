"""One web process only. Never record paths, edition IDs or user data."""
from collections import Counter
from time import monotonic
from threading import Lock

_started = monotonic()
_lock = Lock()
_counts = Counter()
_KEYS = ('requested','busy_full','busy_timeout','jpeg','unchanged','missing_edition',
         'missing_path','unverified','changed','unsupported','render_failed','read_failed','http_error')


def count(key):
    if key in _KEYS:
        with _lock:
            _counts[key] += 1


def snapshot():
    with _lock:
        return dict(scope='web_process',uptime_seconds=int(monotonic()-_started),**{k:_counts[k] for k in _KEYS})
