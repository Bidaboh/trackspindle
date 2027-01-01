"""Per-attempt identification cost. Never part of identity or provider authority."""
from collections import Counter, defaultdict
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import wraps
from time import monotonic

from django.db import connection, transaction

_active = ContextVar('identification_metrics', default=None)
KIND = 'identification_work_v1'
COMPARISONS = ('new_comparisons', 'repeated_comparisons', 'reused', 'cache_rechecked')
COUNTERS = ('musicbrainz_requests', 'acoustid_requests', 'musicbrainz_cache_hits',
            'acoustid_cache_hits', 'musicbrainz_joined', 'elapsed_ms', *COMPARISONS)


YIELD_COUNTERS = ('manifest_failovers','recording_pages_new','recording_pages_repeat',
                  'recording_pages_empty','release_pages_new','release_pages_repeat',
                  'release_pages_empty','detail_new_candidate','detail_repeat_candidate',
                  'detail_no_candidate','detail_unassessed')


STRATEGIES = ('layout','release_search','recording_search','artist_search','membership',
              'release_group','artist_browse','recording_detail','release_detail','other')
STRATEGY_COUNTERS = tuple(f'{kind}_{outcome}' for kind in STRATEGIES
                          for outcome in ('requests','new','empty','repeat','cached','joined'))
DETAIL_COUNTERS = ('variant_leads','slot_timed','slot_queued','slot_ahead','slot_cache_recovery','slot_sleep_ms','slot_queue_ms',
                   'detail_excluded','detail_conflict','detail_no_slot','membership_pages_reused',
                   'membership_leads_deferred','advisory_leads_deferred','cold_window_deferred')


def strategy(resource, params):
    if resource.startswith('release/'):
        return 'release_detail'
    if resource.startswith('recording/'):
        return 'recording_detail'
    if 'query' in params:
        if resource=='release' and ' AND tracks:' in str(params['query']):
            return 'layout'
        if resource in ('recording','release','artist'):
            return resource+'_search'
    if 'recording' in params:
        return 'membership'
    if 'release-group' in params:
        return 'release_group'
    return 'artist_browse' if 'artist' in params else 'other'


def response(resource, body, params=None):
    """Count successful network responses only. IDs stay in this attempt."""
    run = _active.get()
    if not run or 'started' not in run or not isinstance(body,dict):
        return
    if resource in ('recording','release','artist'):
        rows = body.get(resource+'s')
        if not isinstance(rows,list):
            return
        ids = {r['id'] for r in rows if isinstance(r,dict)
               and isinstance(r.get('id'),str) and r['id']}
        seen = run.setdefault('seen_'+resource,set())
        status = 'new' if ids-seen else 'repeat' if ids else 'empty'
        count(resource+'_pages_'+status)
        count(strategy(resource,params or {})+'_'+status)
        seen.update(ids)
    elif resource.startswith('recording/'):
        seen = run.setdefault('recording_details',set())
        count('recording_detail_repeat' if resource in seen else 'recording_detail_new')
        seen.add(resource)
    elif resource.startswith('release/'):
        run.setdefault('details',Counter())[resource[8:]] += 1


def compared_release(rid, options, *, excluded=False):
    run = _active.get()
    if not run or 'started' not in run:
        return
    from .discovery_priority import productive
    seen = run.setdefault('candidates',set())
    keys = productive(options)
    pending = run.setdefault('details',Counter())
    if pending[rid]:
        pending[rid] -= 1
        status = 'new' if keys-seen else 'repeat' if keys else 'no'
        if excluded:
            count('detail_excluded')
        else:
            count('detail_'+status+'_candidate')
            if not keys:
                count('detail_conflict' if options else 'detail_no_slot')
            count('release_detail_'+('empty' if not keys else status))
    seen.update(keys)


TIMINGS = ('database_ms','network_ms','pacing_ms','joined_ms')


@contextmanager
def measure(field):
    run = _active.get()
    if not run or 'started' not in run:
        yield
        return
    # A broken clock or counter must neither cancel the lookup nor mask
    # an exception from the network or database operation itself.
    start_time = None
    with suppress(Exception):
        start_time = monotonic()
    try:
        yield
    finally:
        if start_time is not None:
            with suppress(Exception):
                run['counts'][field] += (monotonic()-start_time)*1000


def database_execution(execute,sql,params,many,context):
    # Sum cursor execution only. Do not capture SQL, arguments or traceback.
    with measure('database_ms'):
        return execute(sql,params,many,context)


def observe(fn):
    @wraps(fn)
    def wrapped(job, *args, **kwargs):
        token = _active.set(dict(job=job.pk, number=job.attempts, token=job.token,
                                 counts=Counter()))
        try:
            with connection.execute_wrapper(database_execution):
                return fn(job, *args, **kwargs)
        finally:
            try:
                finish()
            finally:
                _active.reset(token)
    return wrapped


def start():
    run = _active.get()
    if run is not None:
        with suppress(Exception):
            run['started'] = monotonic()


def count(field, amount=1):
    run = _active.get()
    if run and 'started' in run:
        with suppress(Exception):
            run['counts'][field] += amount


def provider_result(provider,status,code,lookup):
    if not lookup or not lookup.get('source') or provider not in ('acoustid','musicbrainz'):
        return
    empty=provider=='musicbrainz' and status=='no result'
    count(provider+('_succeeded' if status=='ok' else '_empty' if empty else '_failed'))
    if isinstance(code,int) and 100<=code<=599:
        count(provider+'_http_'+str(int(code)))
    if status!='ok' and not empty:
        from .provider_outage import failure_category
        category=failure_category(lookup,status,code)
        count(provider+'_'+category)


def comparisons(summary):
    run = _active.get()
    if run and 'started' in run:
        work = summary.get('positive_comparisons') or {}
        for key in COMPARISONS:
            value = work.get(key)
            if type(value) is int and value >= 0:
                run['counts'][key] = value


def finish():
    run = _active.get()
    if not run or 'started' not in run:
        return
    counts = run['counts']
    counts['slot_timed']=1
    counts['detail_unassessed'] = sum(run.get('details',{}).values())
    started = run.pop('started')
    with suppress(Exception):
        counts['elapsed_ms'] = round((monotonic() - started) * 1000)
    payload = {k:counts[k] for k in COUNTERS+YIELD_COUNTERS}
    payload.update({k:round(counts[k]) for k in TIMINGS})
    payload.update({k:round(counts[k]) for k in STRATEGY_COUNTERS+DETAIL_COUNTERS if counts[k]})
    from .provider_report import project
    payload.update(project(counts),provider_schema=1)
    # A retry may already own this job. Append only to the original attempt's
    # history, without changing either lease or a completed identification.
    def record():
        from .models import Evidence, Attempt
        if Attempt.objects.filter(job_id=run['job'], token=run['token'], number=run['number']).exists():
            Evidence.objects.create(job_id=run['job'], kind=KIND,
                payload=dict(attempt=run['number'], **payload))

    transaction.on_commit(record, robust=True)


def totals(jobs, cutoff):
    """Bound memory by the export batch. Missing instrumentation stays unknown."""
    from .models import Evidence
    result = defaultdict(Counter)
    query = Evidence.objects.filter(job_id__in=jobs, kind=KIND, created_at__lte=cutoff)
    for job, row in query.values_list('job_id', 'payload').iterator(chunk_size=256):
        if not isinstance(row, dict) or not all(type(row.get(k)) is int and row[k]>=0 for k in COUNTERS):
            continue
        counts = result[job]
        counts['measured_attempts'] += 1
        if all(type(row.get(k)) is int and row[k]>=0 for k in TIMINGS):
            counts['timed_attempts'] += 1
            for key in TIMINGS:
                counts[key] += row[key]
        for key in STRATEGY_COUNTERS+DETAIL_COUNTERS:
            if type(row.get(key)) is int and row[key]>0:
                counts[key] += row[key]
        for key in COUNTERS:
            counts[key] += row[key]
        if all(type(row.get(k)) is int and row[k]>=0 for k in YIELD_COUNTERS):
            counts['yield_attempts'] += 1
            for key in YIELD_COUNTERS:
                counts[key] += row[key]
    for counts in result.values():
        counts['requests'] = counts['musicbrainz_requests'] + counts['acoustid_requests']
        counts['cache_hits'] = counts['musicbrainz_cache_hits'] + counts['acoustid_cache_hits']
    return result
