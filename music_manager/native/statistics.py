"""Pace exact aggregates and publish only complete library snapshots."""
from datetime import datetime, timedelta, timezone as utc
from time import monotonic
from uuid import uuid4
from .configuration import effective

from django.db import transaction
from django.db.models import Count, Sum, Min, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from . import identification_stats, audio_stats, collection_stats, composition, operational_stats
from .models import (Control, Artist, Attempt, AudioAsset, Edition, Job, Location, ProviderCache,
                     Publication, Review, Statistics, StatisticsDay, StatisticsDirty, Track)


def grouped(query, *keys):
    return list(query.values(*keys).annotate(count=Count('*')).order_by(*keys))


def cache_snapshot():
    now=timezone.now()
    fresh=Q(expires_at__gt=now)
    rows=ProviderCache.objects.values('provider').annotate(count=Count('*'),
        usable=Count('pk',filter=fresh),next_expiry=Min('expires_at',filter=fresh)).order_by('provider')
    result=[]
    for row in rows:
        row['expired']=row['count']-row['usable']
        if row['next_expiry']:row['next_expiry']=row['next_expiry'].isoformat()
        result.append(row)
    return {'cache':result,'cache_counted_at':now.isoformat()}


def assets():
    genuine=Q(quality__lossless__scan_validated=True,quality__lossless__verified_genuine=True,quality__lossless__verdict='GENUINE')
    inconclusive=Q(quality__lossless__scan_validated=True,quality__lossless__verdict='INCONCLUSIVE')
    suspect=Q(quality__lossless__scan_validated=True,quality__lossless__verdict__in=['SUSPICIOUS','TRANSCODED'])
    not_applicable=Q(quality__lossless__scan_status='NOT_APPLICABLE',quality__lossless__scan_validated=False)
    totals = AudioAsset.objects.aggregate(count=Count('*'), bytes=Sum('size'),
        verified=Count('pk',filter=genuine),inconclusive=Count('pk',filter=inconclusive),
        suspicious=Count('pk',filter=suspect),not_applicable=Count('pk',filter=not_applicable))
    categories=[{'label':label,'count':totals[key]} for key,label in (
        ('verified','Verified genuine'),('inconclusive','Validated inconclusive'),('suspicious','Suspicious or transcoded'),
        ('not_applicable','Scan not applicable'))]
    categories.append({'label':'Other / unavailable evidence','count':max(0,totals['count']-sum(row['count'] for row in categories))})
    return {'assets': totals['count'], 'asset_bytes': int(totals['bytes'] or 0),'quality':categories}


def jobs_snapshot():
    now=timezone.now()
    start=now.astimezone(utc.utc).replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=13)
    counts=Job.objects.filter(finished_at__gte=start,finished_at__lte=now).annotate(
        day=TruncDate('finished_at',tzinfo=utc.utc)).values('day').annotate(count=Count('pk')).order_by('day')
    values={row['day'].isoformat():row['count'] for row in counts}
    return {'blockers':operational_stats.blockers(),'jobs':grouped(Job.objects,'state'),'finish_days':[
        {'label':(start+timedelta(days=i)).date().isoformat(),'count':values.get((start+timedelta(days=i)).date().isoformat(),0)}
        for i in range(14)],'finish_counted_at':now.isoformat()}



def publication_snapshot():
    # A successful edition can have several profiles, including disabled ones.
    return {'publications': grouped(Publication.objects, 'state', 'profile_id'),
            'published_editions': Publication.objects.filter(state='published')
                                  .values('edition_id').distinct().count()}


def review_snapshot():
    # Reuse the review invalidation cycle for current pending cases. Exclude
    # empty grouping keys and count a job once even if it has older decisions.
    data=operational_stats.reviews()
    data['single_identity_groups']=(Review.objects.filter(
        state='pending', job__state='review',job__step='identity_review',
        job__albumobservation__album__gt='').values('job__albumobservation__album')
        .annotate(cases=Count('job',distinct=True)).filter(cases=1).count())
    return data


# One aggregate group per turn. Capture the most volatile counts last.
STEPS = (
    lambda: {'artists': Artist.objects.filter(merged_into__isnull=True).count()},
    lambda: {'editions': Edition.objects.count()},
    lambda: {'tracks': Track.objects.count()},
    assets,
    lambda: {'locations': grouped(Location.objects.filter(present=True), 'role')},
    collection_stats.collect,
    audio_stats.AudioPass,
    composition.editions,
    composition.artists,
    composition.genres,
    composition.types,
    composition.registrations,
    publication_snapshot,
    identification_stats.snapshot,
    review_snapshot,
    operational_stats.attempts,
    cache_snapshot,
    jobs_snapshot,
)


LABELS = ('Artists', 'Editions', 'Tracks', 'Audio assets', 'Locations', 'Retention', 'Audio characteristics',
          'Edition mix', 'Artist rankings', 'Genres', 'Release types', 'Registrations', 'Publications',
          'Identification', 'Reviews', 'Attempts', 'Provider cache', 'Jobs')


SOURCES = (Artist, Edition, Track, AudioAsset, Location, 'coverage', 'audio',
           'edition_mix', 'artist_mix', 'genres', 'types', 'calendar', Publication, 'identification', Review, Attempt, ProviderCache, Job)


def reusable_cache(data, now):
    # Time alone can change the answer. Also recount after a clock rollback.
    return (now >= datetime.fromisoformat(data['cache_counted_at']) and
            all(not row['next_expiry'] or now < datetime.fromisoformat(row['next_expiry'])
                for row in data['cache']))


def health(state, index=0, **extra):
    Statistics.objects.update_or_create(pk='library_health', defaults={'data': {
        'state': state, 'completed': index, 'total': len(STEPS), **extra}})


SCOPES = {'audio': audio_stats.scope, 'coverage': collection_stats.scope}
ROOT_KEYS = {name:'roots_' + name for name in SCOPES}
ROOT_CHECK_SECONDS = 30


class ChangedRoots(Exception):
    """The counts are still useful except for the named path-dependent phases."""


def record_root_change(keys):
    """Caller holds Control. Keep a change and its reversal distinguishable."""
    keys = set(keys)
    if not keys.intersection(audio_stats.STORAGE_ROOTS.values()):
        return
    changed = ['audio']
    if keys.intersection(('PRE_SHARE_DIRECTORY_PATH', 'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH')):
        changed.append('coverage')
    for name in changed:
        Statistics.objects.update_or_create(pk=ROOT_KEYS[name], defaults={'data':{'revision':uuid4().hex}})


def root_revision(name):
    return Statistics.objects.filter(pk=ROOT_KEYS[name]).values_list('data__revision',flat=True).first()


def root_revisions(readings=None):
    """Missing markers are the original generation, before the first folder change."""
    if readings is None:
        readings = Statistics.objects.in_bulk(ROOT_KEYS.values())
    return {name:readings[key].data.get('revision') if key in readings else None
            for name,key in ROOT_KEYS.items()}


@transaction.atomic
def publish_snapshot(snapshot, revisions):
    # Keep growing calendars out of the library row read by other pages.
    data = snapshot.copy()
    calendar = data.pop('calendar')
    row, _ = Statistics.objects.update_or_create(pk='library', defaults={'data': data})
    Statistics.objects.update_or_create(pk='registration_calendar', defaults={'data': calendar})
    # Serialize the potentially large payloads first. Roll them back together
    # on drift and never publish a daily observation for superseded folders.
    Control.objects.select_for_update().get(pk=1)
    config = effective()
    changed = [name for name, scope in SCOPES.items() if
               data[name]['scope'] != scope(config) or revisions[name] != root_revision(name)]
    if changed:
        raise ChangedRoots(*changed)
    coverage = data['coverage']
    daily = {key: data[key] for key in ('artists', 'editions', 'tracks', 'assets', 'asset_bytes', 'published_editions')}
    daily.update(complete=coverage['complete'],
                 retained=coverage['genuine'] + coverage['inconclusive'],
                 scope=coverage['scope'], root_revision=revisions['coverage'])
    day = row.refreshed_at.astimezone(utc.utc).date()
    StatisticsDay.objects.update_or_create(day=day, defaults={'recorded_at': row.refreshed_at, 'data': daily})
    return row


class Collector:
    """Partial results belong only to the supervisor and can be discarded safely."""

    def __init__(self):
        self.completed = None
        # Never trust persisted counts for reuse after a restart or restore.
        self.previous = {}
        self.revisions = {}
        self.published_scope = None
        self.published_revisions = {}
        self.next_root_check = 0
        self.loaded = False
        self.started = None
        self.reset()

    def reset(self):
        self.index = 0
        self.data = {}
        self.next_step = 0
        self.busy_since = None
        self.audio_pass = None
        self.audio_seconds = 0

    def due(self, config):
        """Check timers before querying the database for maintenance conflicts."""
        now = monotonic()
        if now < self.next_step:
            return False
        if self.busy_since is not None and now - self.busy_since < config['STATISTICS_BUSY_DELAY_SECONDS']:
            return False
        return self.collection_due(config) or now >= self.next_root_check

    def collection_due(self, config):
        if not self.loaded or self.index or not self.completed:
            return True
        if self.published_scope != audio_stats.scope(config):
            return True
        # A future snapshot after restore or clock adjustment must not stall collection.
        age = (timezone.now() - self.completed).total_seconds()
        return age < 0 or age >= config['STATISTICS_REFRESH_SECONDS']

    def collect_step(self, config):
        model = SOURCES[self.index]
        source = model if isinstance(model, str) else model._meta.model_name
        if source in SCOPES:
            revision = root_revision(source)
            if self.revisions.get(source) != revision:
                self.previous.pop(source, None)
                if source == 'audio':
                    self.audio_pass = None
                    self.audio_seconds = 0
            self.revisions[source] = revision
        if source == 'audio' and self.audio_pass is not None:
            # Do not clear any invalidations raised since the first page.
            if audio_stats.scope(self.audio_pass.config) == audio_stats.scope(config):
                return self.advance_audio()
            self.audio_pass = None
        # Consume *before* counting, in a separate short transaction. A
        # concurrent change either precedes our count or leaves a new flag.
        # Evict first so an exception cannot revive a stale value on retry.
        previous = self.previous.pop(source, None)
        checked_at = timezone.now()
        removed, _ = StatisticsDirty.objects.filter(source=source).delete()
        reused = previous is not None and not removed
        if source == 'audio' and not (reused and previous['audio']['scope'] == audio_stats.scope(config)):
            self.audio_pass = STEPS[self.index](config)
            return self.advance_audio()
        if reused and source == 'coverage':
            reused = previous['coverage']['scope'] == collection_stats.scope(config)
        if reused and model is ProviderCache:
            reused = reusable_cache(previous, checked_at)
            if reused:
                previous = {**previous, 'cache_counted_at': checked_at.isoformat()}
        if reused and model is Attempt:
            reused = datetime.fromisoformat(previous['attempt_counted_at']).date() == checked_at.date()
        if reused and model is Job:
            reused = bool(previous.get('finish_counted_at') and
                datetime.fromisoformat(previous['finish_counted_at']).date()==checked_at.date())
        if reused:
            result = previous
        elif source == 'coverage':
            result = STEPS[self.index](config)
        else:
            result = STEPS[self.index]()
        self.previous[source] = result
        self.data.update(result)
        return reused

    def advance_audio(self):
        result = self.audio_pass.advance()
        if result is None:
            return None
        self.previous['audio'] = result
        self.data.update(result)
        self.audio_pass = None
        return False

    def tick(self, config):
        if not self.loaded:
            previous = Statistics.objects.filter(pk='library').values_list(
                'refreshed_at', 'data__audio__scope', 'data__coverage__scope',
                'data__audio__root_revision', 'data__coverage__root_revision').first()
            revisions = root_revisions()
            if (previous and previous[1] == audio_stats.scope(config)
                    and previous[2] == collection_stats.scope(config)
                    and previous[3] == revisions['audio']
                    and previous[4] == revisions['coverage']):
                self.completed, self.published_scope = previous[:2]
                self.published_revisions = revisions
                self.next_root_check = monotonic() + ROOT_CHECK_SECONDS
            health('Waiting for next collection')
            self.loaded = True
        if not self.due(config):
            return
        if not self.collection_due(config):
            # Run behind the supervisor's maintenance gate. An A–B–A
            # change has the same paths but cannot reuse the old reading.
            if self.published_revisions == root_revisions():
                self.next_root_check = monotonic() + ROOT_CHECK_SECONDS
                return
            self.completed = None
        if self.index == 0:
            self.started = monotonic()
            self.data = {'started_at': timezone.now().isoformat(), 'timings': []}
        try:
            health('Counting', self.index, phase=LABELS[self.index])
            before = monotonic()
            reused = self.collect_step(config)
            seconds = monotonic() - before
            if reused is None:
                self.audio_seconds += seconds
                if self.audio_pass.phase == 'assets':
                    phase = 'Audio assets by role'
                    processed = self.audio_pass.summaries['all'].count
                else:
                    phase = 'Collection placements'
                    processed = sum(self.audio_pass.placement_counts.values())
                health('Counting', self.index, phase=f'{phase} · {processed:,} counted')
                if config['STATISTICS_BUSY_DELAY_SECONDS'] and Job.objects.filter(state='running').exists():
                    self.busy_since = monotonic()
                self.next_step = monotonic() + min(seconds, 60)
                return
            seconds += self.audio_seconds
            self.audio_seconds = 0
            self.data['timings'].append({'phase': LABELS[self.index], 'seconds': round(seconds, 3), 'reused': reused})
            self.index += 1
            if self.index < len(STEPS):
                # Busy libraries still progress, without a series of back-to-back scans.
                busy = config['STATISTICS_BUSY_DELAY_SECONDS'] and Job.objects.filter(state='running').exists()
                self.busy_since = monotonic() if busy else None
                # Give PostgreSQL a quiet interval after expensive scans even
                # when no audio worker is active. Keep the longer busy delay.
                self.next_step = monotonic() + min(seconds, 60)
                health('Next count', self.index, phase=LABELS[self.index])
                return
            self.data['count_seconds'] = round(sum(row['seconds'] for row in self.data['timings']), 3)
            self.data['collection_seconds'] = round(monotonic() - self.started, 1)
            for name in SCOPES:
                self.data[name] = {**self.data[name], 'root_revision': self.revisions[name]}
            row = publish_snapshot(self.data, self.revisions)
            self.published_scope = self.data['audio']['scope']
            self.published_revisions = self.revisions.copy()
            self.next_root_check = monotonic() + ROOT_CHECK_SECONDS
            self.completed = row.refreshed_at
            health('Complete', len(STEPS))
            self.reset()
        except ChangedRoots as drift:
            # Re-enter the paced collector. Reuse every unaffected phase unless
            # its normal dirty flag or age independently requires a fresh read.
            for source in drift.args:
                self.previous.pop(source, None)
            self.completed = None
            self.reset()
            health('Folders changed. Refreshing affected counts')
        except Exception as exc:
            self.previous.clear()
            failed = self.index
            self.reset()
            self.next_step = monotonic() + 60
            # Do not surface SQL, connection details or exception payloads.
            issue = {'phase': LABELS[failed] if failed < len(STEPS) else 'Saving snapshot',
                     'error': type(exc).__name__}
            Statistics.objects.update_or_create(pk='library_last_error', defaults={'data': issue})
            health('Failed. Retrying in 60 seconds', failed, **issue)
            raise
