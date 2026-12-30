"""Read-only reports over saved aggregates. No inventory queries on navigation."""
from calendar import monthrange
from datetime import date, timedelta, timezone as utc
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.utils import timezone

from . import collection_stats
from .library_browse import SIZES, page_size
from .models import Artist, StatisticsDay


def fmt(n):
    return '—' if n is None else f'{n:,}'


def bars(items, denominator=None):
    peak = max((n for _, n in items), default=0)
    scale = denominator or peak or 1
    return [dict(label=label, count=fmt(n), height=f'{100 * n / (peak or 1):.6f}%', width=f'{100 * n / scale:.6f}%',
                 percent=f'{100 * n / denominator:.1f}%' if denominator else '')
            for label, n in items]


def composition(data, config):
    mix = data.get('edition_mix')
    if not mix:
        return {}
    charts = []
    for key, title, order in (
        ('decades', 'Release decades', None),
        ('years', 'Release years', None),
        ('countries', 'Release countries', 'rank'),
        ('discs', 'Discs per edition', ('Single disc', 'Multiple discs', 'No tracklist')),
        ('sizes', 'Tracks per edition', ('1', '2–5', '6–10', '11–15', '16–20', '21–30', '31+', 'No tracklist')),
    ):
        values = mix[key]
        if order == 'rank':
            labels = sorted(values, key=lambda k: (-values[k], k))
        elif order:
            labels = order
        else:
            labels = sorted(values, key=lambda k: (k == 'Unknown', k))
        items = [(k, values.get(k, 0)) for k in labels]
        total = sum(values.values())
        charts.append(dict(title=title, total=fmt(total), rows=bars(items, total) if total else [],
                           columns=key in ('years', 'sizes'), wide=key == 'years'))

    ranks = data.get('artist_mix', {})
    groups = [('Track appearances', ranks.get('placements', [])),
              ('Album editions', ranks.get('editions', []))]
    coverage = data.get('coverage', {})
    if coverage.get('scope') == collection_stats.scope(config):
        groups.append(('Complete editions', coverage.get('leaders', [])))
    ids = {pk for _, pairs in groups for pk, _ in pairs}
    artists = Artist.objects.filter(merged_into__isnull=True).only('name').in_bulk(ids)
    names = {str(pk): artist.name or 'Unnamed artist' for pk, artist in artists.items()}
    rankings = []
    for title, pairs in groups:
        rows = bars(pairs)
        for row in rows:
            pk = row['label']
            row.update(pk=pk if pk in names else None, label=names.get(pk, 'Artist no longer available'))
        rankings.append((title, rows))
    tags = []
    for key, title, unit in [('genres', 'Genres', 'track placements'), ('release_types', 'Release types', 'editions')]:
        result = data[key]
        tags.append(dict(title=title, rows=bars(result['rows'], result['known']),
                         known=fmt(result['known']), unit=unit))
    return {'leaders_ready': len(groups) == 3, 'mix_charts': charts, 'rankings': rankings, 'tags': tags,
            'mix_total': fmt(sum(mix['years'].values()))}


RANGES = [('7', 'Last 7 days'), ('30', 'Last 30 days'), ('90', 'Last 90 days'),
          ('12m', 'Last 12 months'), ('all', 'All history'), ('custom', 'Custom dates')]
METRICS = [('editions', 'Editions'), ('artists', 'Artists'), ('tracks', 'Track placements'),
           ('assets', 'Audio assets'), ('asset_bytes', 'Recorded audio bytes'), ('complete', 'Complete editions'),
           ('retained', 'Retained placements'), ('published_editions', 'Published editions')]
INTERVALS = [('auto', 'Automatic'), ('day', 'Day'), ('month', 'Month'), ('year', 'Year')]


def growth(request, calendar, config, coverage_revision):
    query = request.GET
    today = timezone.now().astimezone(utc.utc).date()
    dates = calendar.data.get('days', {}) if calendar else {}
    first = StatisticsDay.objects.order_by('day').values_list('day', flat=True).first()
    period = query.get('range', '90')
    if period not in dict(RANGES):
        period = '90'
    metric = query.get('metric', 'editions')
    if metric not in dict(METRICS):
        metric = 'editions'
    interval = query.get('interval', 'auto')
    if interval not in dict(INTERVALS):
        interval = 'auto'
    size = page_size(query)
    context = dict(period=period, ranges=RANGES, metrics=METRICS, metric=metric,
                   metric_name=dict(METRICS)[metric], interval=interval, intervals=INTERVALS,
                   size=size, sizes=SIZES, first_observation=first, today=today.isoformat(),
                   calendar_ready=bool(calendar), unknown=fmt(calendar.data['unknown']) if calendar else '—')
    end = today
    if period == 'custom':
        context.update(start=query.get('start', ''), end=query.get('end', ''))
        try:
            start = date.fromisoformat(context['start'])
            end = date.fromisoformat(context['end'])
            if start > end or end > today:
                raise ValueError
        except ValueError:
            context['range_error'] = 'Choose both dates in order, ending today or earlier (UTC).'
            return context
    elif period == 'all':
        start = min(today, first or today, date.fromisoformat(min(dates)) if dates else today)
    elif period == '12m':
        day = min(today.day, monthrange(today.year - 1, today.month)[1])
        start = today.replace(year=today.year - 1, day=day) + timedelta(days=1)
    else:
        start = end - timedelta(days=int(period) - 1)
    days = (end - start).days + 1
    unit = interval if interval != 'auto' else ('day' if days <= 90 else 'month' if days <= 1096 else 'year')
    width = {'day': 10, 'month': 7, 'year': 4}[unit]
    context.update(start=start.isoformat(), end=end.isoformat(), unit=unit)
    groups = {}

    def bucket(day):
        label = day[:width]
        return groups.setdefault(label, dict(label=label, added=0, inferred=0, assets=0, measured=None,
                                              observed=None, samples=0, changed=False))

    cumulative = 0
    for day, (editions, inferred, assets) in sorted(dates.items()):
        if day < context['start']:
            cumulative += editions
        elif day <= context['end']:
            row = bucket(day)
            row['added'] += editions
            row['inferred'] += inferred
            row['assets'] += assets

    requested_scope = collection_stats.scope(config)
    samples = StatisticsDay.objects.filter(day__range=(start, end)).order_by('day')
    first_sample = None
    first_changed = last_changed = False
    for sample in samples.iterator():
        if metric not in sample.data:
            continue
        last_changed = metric in ('complete', 'retained') and (
            sample.data.get('scope') != requested_scope or sample.data.get('root_revision') != coverage_revision)
        if first_sample is None:
            first_sample = sample
            first_changed = last_changed
        row = bucket(sample.day.isoformat())
        row['samples'] += 1
        row['measured'] = sample.data.get(metric)
        row['observed'] = sample.day.isoformat()
        row['changed'] = last_changed

    # Fill ordinary short calendar ranges for visible gaps. Longer, explicitly
    # fine-grained ranges remain sparse rather than allocating millions of dates.
    if days <= 1096:
        for i in range(days):
            bucket((start + timedelta(days=i)).isoformat())
    rows = sorted(groups.values(), key=lambda row: row['label'])
    observed = [r['measured'] for r in rows if r['measured'] is not None]
    if first_sample is not None:
        context['first_date'] = first_sample.day.isoformat()
        context['last_date'] = next(r['observed'] for r in reversed(rows) if r['samples'])
    peak = max(observed, default=0) or 1
    cumulative_peak = cumulative + sum(r['added'] for r in rows) or 1
    registration_peak = max((max(r['added'], r['assets']) for r in rows), default=0) or 1
    for row in rows:
        cumulative += row['added']
        row['height'] = f"{100 * (row['measured'] or 0) / peak:.6f}%"
        row['edition_height'] = f"{100 * row['added'] / registration_peak:.6f}%"
        row['asset_height'] = f"{100 * row['assets'] / registration_peak:.6f}%"
        row['cumulative_height'] = f'{100 * cumulative / cumulative_peak:.6f}%'
        row['cumulative'] = fmt(cumulative) if calendar else '—'
        row['value'] = fmt(row['measured'])
    params = dict(tab='growth', range=period, metric=metric, interval=interval, size=size)
    if period == 'custom':
        params.update(start=context['start'], end=context['end'])
    pages = Paginator(list(reversed(rows)), size)
    page = pages.get_page(query.get('page') or 1)

    def link(n):
        return '?' + urlencode(dict(params, page=n)) + '#growth-results'

    nearby = [(n, link(n)) for n in sorted({1, pages.num_pages, *range(
        max(1, page.number - 2), min(pages.num_pages, page.number + 2) + 1)})]
    context.update(page=page, nearby=nearby, chart_rows=list(reversed(page.object_list)),
                   previous=link(page.previous_page_number()) if page.has_previous() else None,
                   following=link(page.next_page_number()) if page.has_next() else None,
                   reload='?' + urlencode(dict(params, page=page.number)), sparse=days > 1096,
                   first_value=fmt(first_sample.data.get(metric)) if observed else '—',
                   last_value=fmt(observed[-1]) if observed else '—',
                   observed_days=fmt(sum(r['samples'] for r in rows)), days=fmt(days),
                   added=fmt(sum(r['added'] for r in rows)) if calendar else '—',
                   inferred=fmt(sum(r['inferred'] for r in rows)) if calendar else '—',
                   registered=fmt(sum(r['assets'] for r in rows)) if calendar else '—',
                   first_changed=first_changed, last_changed=last_changed,
                   scope_warning=first_changed or any(r['changed'] for r in rows),
                   no_samples=not observed, has_growth=bool(calendar or observed))
    return context
