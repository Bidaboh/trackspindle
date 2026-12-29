"""Disposable display projections. Never use these counters for processing or permissions."""
from collections import defaultdict
from datetime import timedelta
import logging
from time import monotonic

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import connection, connections, transaction
from django.db.models import Count
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from . import duplicates, queue
from .configuration import effective
from .models import Artist, Edition, Job, Location, MetadataRequest, Profile, Review, Statistics

log = logging.getLogger(__name__)
KEY = 'live_counts'
BATCH = 2048
ACTIVE = ('queued', 'running')
PUBLIC = ('queue', 'reviews', 'catalog', 'artists', 'albums', 'duplicates', 'profiles')


def placements(root):
    return (duplicates.eligible({'PRE_SHARE_DIRECTORY_PATH': root}).order_by()
            .values('track_id').annotate(n=Count('asset_id', distinct=True)).filter(n__gt=1)
            .values_list('track_id', flat=True))


def active_jobs():
    return queue.current_jobs().filter(state__in=ACTIVE).order_by().values_list('pk', 'kind', 'state')


def rebuild(cursor, root):
    # Only events visible in this same MVCC snapshot are covered. Never use
    # sequence watermarks: an earlier event may still be uncommitted.
    cursor.execute('DELETE FROM native_count_event')
    cursor.execute('DELETE FROM native_count_active')
    cursor.execute('DELETE FROM native_count_duplicate')
    for table, qs in [('native_count_active', active_jobs()), ('native_count_duplicate', placements(root))]:
        sql, params = qs.query.sql_with_params()
        cursor.execute('INSERT INTO ' + table + ' ' + sql, params)
    duplicate_count = cursor.rowcount
    data = {
        'counts': {
            'catalog': Location.objects.filter(asset__isnull=False).count(),
            'artists': Artist.objects.filter(merged_into__isnull=True).count(),
            'albums': Edition.objects.count(),
            'reviews': Review.objects.filter(state='pending').count(),
            'requests': MetadataRequest.objects.filter(state__in=ACTIVE).count(),
            'accounts': get_user_model().objects.count(),
            'profiles': Profile.objects.count(),
            'duplicates': duplicate_count,
        },
        'jobs': dict(Job.objects.order_by().values_list('state').annotate(n=Count('*'))),
        'kinds': {},
    }
    cursor.execute('SELECT kind, state, count(*) FROM native_count_active GROUP BY kind, state')
    for kind, state, count in cursor.fetchall():
        data['kinds'].setdefault(kind, {})[state] = count
    return data


def apply_batch(cursor, data, root):
    cursor.execute("""
        DELETE FROM native_count_event WHERE id IN
            (SELECT id FROM native_count_event ORDER BY id LIMIT %s)
        RETURNING metric, delta, entity
    """, [BATCH])
    events = cursor.fetchall()
    dirty = defaultdict(set)
    for key, delta, entity in events:
        if entity is not None:
            dirty[key].add(entity)
        elif key.startswith('job:'):
            state = key[4:]
            data['jobs'][state] = data['jobs'].get(state, 0) + delta
        else:
            data['counts'][key] += delta

    jobs = dirty['active']
    if dirty['location']:
        jobs.update(Job.objects.filter(location_id__in=dirty['location'], state__in=ACTIVE)
                    .values_list('pk', flat=True))
    if jobs:
        cursor.execute('DELETE FROM native_count_active WHERE id = ANY(%s::uuid[]) RETURNING kind, state',
                       [list(jobs)])
        for kind, state in cursor.fetchall():
            data['kinds'][kind][state] -= 1
        sql, params = active_jobs().filter(pk__in=jobs).query.sql_with_params()
        cursor.execute('INSERT INTO native_count_active ' + sql + ' RETURNING kind, state', params)
        for kind, state in cursor.fetchall():
            row = data['kinds'].setdefault(kind, {})
            row[state] = row.get(state, 0) + 1

    tracks = dirty['track']
    if dirty['asset']:
        tracks.update(Location.objects.filter(asset_id__in=dirty['asset'], role='pre-share',
                                              present=True, track__isnull=False).values_list('track_id', flat=True))
    if tracks:
        cursor.execute('DELETE FROM native_count_duplicate WHERE id = ANY(%s::uuid[])', [list(tracks)])
        data['counts']['duplicates'] -= cursor.rowcount
        sql, params = placements(root).filter(track_id__in=tracks).query.sql_with_params()
        cursor.execute('INSERT INTO native_count_duplicate ' + sql, params)
        data['counts']['duplicates'] += cursor.rowcount
    return len(events)


def collect(root, reset, heartbeat):
    # One writer under the supervisor's lifetime lock. The low-cost idle
    # probe avoids changing the published revision on every timer tick.
    if not reset and not heartbeat:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM native_count_event LIMIT 1')
            if not cursor.fetchone():
                return False
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        if reset:
            data = rebuild(cursor, root)
            # Publish only after replaying any changes committed during the scan.
            data['catching_up'] = True
            Statistics.objects.update_or_create(pk=KEY, defaults={'data':data})
            return True
        data = Statistics.objects.get(pk=KEY).data
        if apply_batch(cursor, data, root) == BATCH:
            # A bulk import may span batches. Do not expose a partial count.
            data['catching_up'] = True
            Statistics.objects.filter(pk=KEY).update(data=data)
            return True
        data.pop('catching_up', None)
        data['active'] = {state: sum(row.get(state, 0) for row in data['kinds'].values())
                          for state in ACTIVE}
        data['counts']['queue'] = sum(data['active'].values())
        if any(n < 0 for group in (data['jobs'], data['counts'], *data['kinds'].values())
               for n in group.values()):
            raise ValueError('Live counts need reconciliation')
        Statistics.objects.update_or_create(pk=KEY, defaults={'data':data})
        return False


def run(stop):
    root = None
    config_at = repair_at = heartbeat_at = 0
    retry = 1
    draining = False
    while not stop.is_set():
        delay = 0.1
        try:
            now = monotonic()
            if now >= config_at:
                current = effective()['PRE_SHARE_DIRECTORY_PATH']
                if root != current:
                    root, repair_at = current, 0
                config_at = now + 5
            reset = now >= repair_at
            draining = collect(root, reset, draining or now >= heartbeat_at)
            if draining:
                delay = 0.01
            if reset:
                repair_at = monotonic() + 86400
            if now >= heartbeat_at:
                heartbeat_at = now + 2
            retry = 1
        except Exception:
            log.exception('Live counts unavailable. Retrying reconciliation.')
            repair_at = config_at = 0
            delay, retry = retry, min(60, retry * 2)
        finally:
            connections.close_all()
        stop.wait(delay)


@login_required
@require_safe
@never_cache
def snapshot(request):
    return JsonResponse(project(Statistics.objects.filter(pk=KEY).first(), request.user.is_staff))


def project(row, staff):
    if not row or row.data.get('catching_up') or row.refreshed_at < timezone.now() - timedelta(seconds=5):
        return {'ready': False}
    data = row.data
    keys = PUBLIC + (('accounts','requests') if staff else ())
    return {'ready':True, 'at':row.refreshed_at.isoformat(),
                         'counts':{k:data['counts'][k] for k in keys},
                         'jobs':data['jobs'], 'active':data['active'], 'kinds':data['kinds']}
