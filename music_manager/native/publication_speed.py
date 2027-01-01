"""Attempt-local publication measurements. Only aggregate numbers enter job results."""
from collections import Counter
from contextlib import contextmanager
from threading import Lock
from time import monotonic


class SourceChanged(ValueError):
    """A completed build lost its source before its journal entry."""


class ProfileTiming:
    def __init__(self, total, report=None):
        self.start = monotonic()
        self.report = report
        self.last = None
        self.lock = Lock()
        self.counts = Counter(total=total, staged=0, active=0)
        self.seconds = Counter()

    @contextmanager
    def measure(self, stage):
        start = monotonic()
        try:
            yield
        finally:
            with self.lock:
                self.seconds[stage] += monotonic() - start

    def add(self, key, amount=1):
        with self.lock:
            self.counts[key] += amount
            if key == 'active':
                self.counts['peak'] = max(self.counts['peak'], self.counts[key])

    def progress(self, force=False):
        # Only the owning coordinator writes progress, never a converter.
        now = monotonic()
        if self.report and (force or self.last is None or now - self.last >= 3):
            self.report(self.snapshot())
            self.last = now

    def snapshot(self):
        with self.lock:
            return dict(self.counts, elapsed=round(monotonic() - self.start, 3),
                        seconds={k: round(v, 3) for k, v in self.seconds.items()})


def stage_tracks(tracks, prepare, build, record, width, progress, *, reuse_candidate=lambda track: False):
    """Only private audio work runs concurrently. Drain before abandoning a stage."""
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor, wait

    pending = deque()

    def finish_siblings():
        # Preserve cleanup receipts for completed siblings. Unexpected journal
        # errors or lost claims stop further writes, leaving unknown files alone.
        for _, sibling in pending:
            sibling.cancel()
        for other, sibling in pending:
            if not sibling.cancelled() and sibling.exception() is None:
                try:
                    record(other, sibling.result())
                except SourceChanged:
                    continue

    def drain():
        item, future = pending.popleft()
        while not wait([future], timeout=3).done:
            progress()
        try:
            result = future.result()
        except Exception:
            finish_siblings()
            raise
        try:
            record(item, result)
        except SourceChanged:
            finish_siblings()
            raise
        progress()

    pool = ThreadPoolExecutor(max_workers=width, thread_name_prefix='publish')
    try:
        for track in tracks:
            if reuse_candidate(track):
                while pending:
                    drain()
            try:
                item, reuse = prepare(track)
            except Exception:
                finish_siblings()
                raise
            if reuse:
                while pending:
                    drain()
                record(item, reuse)
                progress()
            else:
                pending.append((item, pool.submit(build, *item)))
                if len(pending) >= width:
                    drain()
        while pending:
            drain()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


class Sources(dict):
    """One attempt only. Keep compact text and picture data, never open audio objects."""
    remaining = 8 * 1024 * 1024

    def facts(self, track, loc, path):
        from .measurement_cache import source_key
        asset = loc.asset
        key = source_key(path, asset.sha256, asset.size, asset.technical.get('format_family'),
                         'ffmpeg', 'ffprobe')
        if not key:
            return {}
        return self.setdefault((track.pk, loc.generation, path, key), {})

    def inventory(self, track, loc, path, timing):
        import json
        from dataclasses import replace
        from . import portable_tags

        facts = self.facts(track, loc, path)
        if 'inventory' in facts:
            timing.add('tag_reads_saved')
            return facts['inventory']
        inv = portable_tags.read(path)
        pictures = portable_tags.pictures(path, inv)
        if self.remaining > 0:
            size = sum(len(p['data']) for p in pictures)
            size += len(json.dumps([inv.values, inv.unknown, inv.ancillary], default=str)) + 1024
            if size <= self.remaining:
                facts['inventory'] = replace(inv, audio=None), pictures
                self.remaining -= size
        return inv, pictures
