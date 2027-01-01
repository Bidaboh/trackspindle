"""Background aggregates. Never copy error strings or decision contents to reports."""
from datetime import timedelta, timezone as utc

from django.db import connection
from django.db.models import Case, CharField, Count, F, Q, Value, When
from django.db.models.functions import TruncDate
from django.utils import timezone

from .job_outcomes import BLOCKED, EXPLICIT_ERRORS
from .models import Attempt, Job, Review


def blockers():
    # A failed operation can leave an older step behind. Only use known evidence.
    known = Q(error='') | Q(error=F('step'))
    for step, error in EXPLICIT_ERRORS.items():
        known |= Q(step=step, error=error)
    category = Case(When(known & Q(step__in=list(BLOCKED)), then=F('step')),
                    default=Value(''), output_field=CharField())
    rows = Job.objects.filter(state='blocked').values(reason=category).annotate(
        count=Count('*')).order_by('-count', 'reason')
    return [{'label': BLOCKED[r['reason']].title if r['reason'] else 'Other or unspecified',
             'count': r['count']} for r in rows]


def reviews():
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT avg(extract(epoch FROM r.created_at)) FILTER (WHERE r.state = 'pending'),
                   min(r.created_at) FILTER (WHERE r.state = 'pending'),
                   avg(extract(epoch FROM d.first_at - r.created_at)),
                   count(d.first_at)
              FROM native_review r
              LEFT JOIN (SELECT review_id, min(created_at) AS first_at
                           FROM native_reviewdecision GROUP BY review_id) d
                ON d.review_id = r.id AND d.first_at >= r.created_at
        """)
        mean, oldest, delay, decisions = cursor.fetchone()
    return {'reviews': list(Review.objects.values('state').annotate(count=Count('*')).order_by('state')),
            'waiting': {'mean': float(mean) if mean is not None else None,
                        'oldest': oldest.timestamp() if oldest else None,
                        'first': float(delay) if delay is not None else None, 'decisions': decisions}}


def attempts():
    now = timezone.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=13)
    finished = Attempt.objects.filter(finished_at__isnull=False)
    # Group older activity into one bucket, keeping a bounded result even for
    # long histories. Count outcomes and sum valid elapsed time in one scan.
    from collections import Counter, defaultdict
    from django.db.models import DateField, Sum

    valid = Q(finished_at__gte=F('started_at'))
    recent = Case(When(finished_at__range=(start, now),
                       then=TruncDate('finished_at', tzinfo=utc.utc)), output_field=DateField())
    groups = finished.values('job__kind', 'outcome', 'failure_category', day=recent).annotate(
        n=Count('*'), timed=Count('pk', filter=valid),
        elapsed=Sum(F('finished_at') - F('started_at'), filter=valid)).order_by()
    counts, failures, kinds = Counter(), Counter(), defaultdict(Counter)
    for row in groups.iterator():
        counts[row['day']] += row['n']
        kind = kinds[row['job__kind']]
        kind['samples'] += row['timed']
        if row['timed']:
            kind['seconds'] += row['elapsed'].total_seconds()
        if row['outcome'] in ('succeeded', 'failed', 'search_wait', 'provider_wait'):
            kind[row['outcome']] += row['n']
        if row['outcome'] == 'failed':
            failures[row['failure_category'] or 'Unclassified'] += row['n']
    days = [start.date() + timedelta(days=i) for i in range(14)]
    return {'attempt_days': [{'label': day.isoformat(), 'count': counts[day]} for day in days],
            'attempt_counted_at': now.isoformat(),
            'failures': [{'label': key, 'count': n} for key, n in failures.most_common()],
            'durations': [{'kind': key.replace('_', ' ').capitalize(), 'n': r['samples'],
                           'mean': r['seconds'] / r['samples'] if r['samples'] else None,
                           'search_wait': r['search_wait'], 'provider_wait': r['provider_wait'],
                           'succeeded': r['succeeded'], 'failed': r['failed']} for key, r in sorted(kinds.items())]}
