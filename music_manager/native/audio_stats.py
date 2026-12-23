"""Bounded catalog-only passes. A partial pass never enters the published snapshot."""
from collections import Counter, defaultdict
from bisect import bisect_right
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace
import json

from django.db.models import Count, F, Q
from heapq import heappush, heapreplace
from django.db.models.fields.json import KeyTextTransform

from .models import AudioAsset, Location, MetadataCopy, Track
from .pcm import LOSSY_FAMILIES
from .quality import LOSSLESS_FORMATS

ROOTS = {'pre-share': 'PRE_SHARE_DIRECTORY_PATH', 'share': 'SHARE_DIRECTORY_PATH',
         'jellyfin': 'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'}
STORAGE_ROOTS = {**ROOTS, 'raw': 'RAW_FILES_DIRECTORY_PATH', 'hold': 'PRE_SHARE_DIRECTORY_PATH'}
SCOPES = {'collection': 'Collection', 'pre-share': 'Pre-share', 'share': 'Share',
          'jellyfin': 'Jellyfin', 'all': 'All recorded assets'}
DURATIONS = ('<1 min', '1–<2', '2–<3', '3–<4', '4–<5', '5–<7', '7–<10', '10–<20', '20+')
BITRATES = ('<96', '96–<128', '128–<160', '160–<192', '192–<256', '256–<320', '320+')
UNKNOWN = 'Unknown'
PAGE = 2048


def scope(config):
    return sha256(json.dumps([config[key] for key in STORAGE_ROOTS.values()]).encode()).hexdigest()


def positive(value):
    return value if type(value) is int and value > 0 else None


def duration_ms(t):
    value = positive(t.get('duration_ms'))
    if value:
        return value
    seconds = t.get('duration')
    if type(seconds) in (int, float) and seconds > 0:
        try:
            return positive(round(seconds * 1000))
        except OverflowError:
            return None
    return None


class Summary:
    def __init__(self):
        self.count = self.known = self.total = 0
        self.shortest = self.longest = None
        self.groups = defaultdict(Counter)

    def add(self, asset, technical, track=None):
        self.count += 1
        t = technical if isinstance(technical, dict) else {}
        family = t.get('format_family')
        if not isinstance(family, str):
            family = 'unknown'
        lossless = family in LOSSLESS_FORMATS
        lossy = family in LOSSY_FAMILIES
        group = self.groups
        group['format'][family.upper() if lossless or lossy else UNKNOWN] += 1
        group['encoding']['Lossless' if lossless else 'Lossy' if lossy else UNKNOWN] += 1
        codec = t.get('codec')
        group['codec'][codec.replace('_', ' ').upper() if isinstance(codec, str) and codec else UNKNOWN] += 1
        for field in ('sample_rate', 'channels'):
            group[field][str(positive(t.get(field)) or UNKNOWN)] += 1
        if lossless:
            for field in ('declared_bit_depth', 'effective_bit_depth'):
                group[field][str(positive(t.get(field)) or UNKNOWN)] += 1
        if lossy:
            bps = positive(t.get('audio_bitrate_bps')) or positive(t.get('bitrate'))
            bucket = BITRATES[bisect_right((96000, 128000, 160000, 192000, 256000, 320000), bps)] if bps else UNKNOWN
            group['bitrate'][bucket] += 1
        ms = duration_ms(t)
        if not ms:
            group['duration'][UNKNOWN] += 1
            return
        group['duration'][DURATIONS[bisect_right((60000, 120000, 180000, 240000, 300000,
                                                 420000, 600000, 1200000), ms)]] += 1
        self.known += 1
        self.total += ms
        if not self.shortest or ms < self.shortest['ms']:
            self.shortest = dict(ms=ms, asset=str(asset), track=str(track) if track else None)
        if not self.longest or ms > self.longest['ms']:
            self.longest = dict(ms=ms, asset=str(asset), track=str(track) if track else None)

    def result(self):
        return dict(count=self.count, known=self.known, total=self.total,
                    shortest=self.shortest, longest=self.longest,
                    groups={key: dict(counts) for key, counts in self.groups.items()})


class AudioPass:
    """Keyset pages use short reads. Dirty flags raised during the pass survive it."""
    def __init__(self, config):
        self.config = {key: config[key] for key in STORAGE_ROOTS.values()}
        self.formats = defaultdict(Counter)
        self.storage = {role: Counter() for role in [*STORAGE_ROOTS, 'combined']}
        self.largest = []
        self.summaries = {key: Summary() for key in SCOPES}
        self.placement_counts = Counter()
        self.phase = 'assets'
        self.last = None
        self.upper = {model: model.objects.order_by('-pk').values_list('pk', flat=True).first()
                      for model in (AudioAsset, Track)}

    def page(self, model):
        qs = model.objects.filter(pk__lte=self.upper[model]).order_by('pk')
        return qs.filter(pk__gt=self.last) if self.last else qs

    def assets(self):
        rows = list(self.page(AudioAsset).values_list('pk', 'technical', 'size')[:PAGE])
        if not rows:
            return False
        roles = Q()
        for role, key in STORAGE_ROOTS.items():
            roles |= Q(role=role, root=self.config[key])
        copies = defaultdict(dict)
        locations = Location.objects.filter(roles, present=True, asset_id__in=[row[0] for row in rows])
        grouped = locations.order_by().values('asset_id', 'role').annotate(paths=Count('*'))
        for row in grouped.iterator():
            copies[row['asset_id']][row['role']] = row['paths']
        for asset, technical, size in rows:
            self.summaries['all'].add(asset, technical)
            family = technical.get('format_family') if isinstance(technical, dict) else None
            known = isinstance(family, str) and (family in LOSSLESS_FORMATS or family in LOSSY_FAMILIES)
            label = family.upper() if known else UNKNOWN
            self.formats[label].update(assets=1, size=size)
            entry = (size, str(asset), label)
            if len(self.largest) < 10:
                heappush(self.largest, entry)
            elif entry > self.largest[0]:
                heapreplace(self.largest, entry)
            counts = copies[asset]
            if counts:
                counts['combined'] = sum(counts.values())
            for role, paths in counts.items():
                if role in ROOTS:
                    self.summaries[role].add(asset, technical)
                self.storage[role].update(assets=1, size=size, paths=paths, path_bytes=size * paths)
        self.last = rows[-1][0]
        return len(rows) == PAGE

    def tracks(self):
        from .publication import catalog_source_choice, source_eligibility_issue

        rows = list(self.page(Track).exclude(edition__local_state='draft').annotate(
            preference=KeyTextTransform('preferred_pre_share_asset', 'provenance')
        ).values_list('pk', 'preference')[:PAGE])
        if not rows:
            return False
        masters, playback = defaultdict(dict), defaultdict(dict)
        locations = Location.objects.filter(
            Q(role='pre-share', root=self.config[ROOTS['pre-share']]) |
            Q(role='jellyfin', root=self.config[ROOTS['jellyfin']]),
            present=True, asset__isnull=False, track_id__in=[pk for pk, _ in rows]
        ).annotate(
            lossless_data=F('asset__quality__lossless'),
            derived=F('asset__quality__publication_derivative'),
        ).order_by('track_id', 'pk').values_list(
            'track_id', 'role', 'asset_id', 'asset__technical', 'asset__pcm_sha256',
            'lossless_data', 'derived')
        for tid, role, aid, technical, pcm, lossless, derivative in locations.iterator():
            if role == 'jellyfin':
                playback[tid][aid] = technical
                continue
            if not isinstance(lossless, dict) or not isinstance(technical, dict):
                continue
            asset = SimpleNamespace(pk=aid, technical=technical, pcm_sha256=pcm,
                                    quality={'lossless': lossless or {}, 'publication_derivative': derivative})
            if not source_eligibility_issue(asset):
                masters[tid].setdefault(aid, SimpleNamespace(asset_id=aid, asset=asset))
        parents = defaultdict(set)
        competing = [tid for tid, options in masters.items() if len(options) > 1]
        if competing:
            links = MetadataCopy.objects.filter(track_id__in=competing).values_list('track_id', 'source_id', 'output_id')
            for tid, src, out in links.iterator():
                if out in masters[tid]:
                    parents[tid, out].add(src)
        summary = self.summaries['collection']
        for tid, preference in rows:
            if tid in masters:
                track = SimpleNamespace(pk=tid, provenance={'preferred_pre_share_asset': preference})
                chosen, _ = catalog_source_choice(track, masters[tid], parents)
                if not chosen:
                    self.placement_counts['competing'] += 1
                    continue
                summary.add(chosen.asset_id, chosen.asset.technical, tid)
                self.placement_counts['master'] += 1
            elif len(playback[tid]) == 1:
                aid, technical = next(iter(playback[tid].items()))
                summary.add(aid, technical, tid)
                self.placement_counts['fallback'] += 1
            elif playback[tid]:
                self.placement_counts['competing'] += 1
            else:
                self.placement_counts['absent'] += 1
        self.last = rows[-1][0]
        return len(rows) == PAGE

    def advance(self):
        # Yield between pages for maintenance and queue sampling. Never keep a
        # cursor, transaction or full catalog in memory between supervisor ticks.
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if self.phase == 'assets':
                if self.upper[AudioAsset] and self.assets():
                    continue
                self.phase, self.last = 'tracks', None
                continue
            if self.upper[Track] and self.tracks():
                continue
            return {'storage': {'formats': dict(self.formats), 'roles': self.storage,
                                'largest': sorted(self.largest, reverse=True)},
                    'audio': {'scope': scope(self.config), 'placements': dict(self.placement_counts),
                              'summaries': {k: v.result() for k, v in self.summaries.items()}}}
        return None
