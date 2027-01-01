"""Present completed snapshots without starting a collection or reading media."""
from datetime import date, timedelta

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from . import audio_stats, collection_reports, collection_stats, statistics
from .configuration import effective
from .models import Location, Statistics, ProviderLimit, Track
from .providers import NAMES

TABS = [('library', 'Library'), ('audio', 'Audio'), ('composition', 'Composition'),
        ('growth', 'Growth'), ('quality', 'Quality & availability'),
        ('identification', 'Identification'), ('processing', 'Processing & reviews'), ('publication', 'Publication'),
        ('storage', 'Storage & resources'), ('providers', 'Providers')]

# Colors are fixed presentation tokens. No stored label is interpolated into CSS.
PALETTE = ('var(--se-green)', 'var(--se-blue)', 'var(--se-orange)',
           'var(--se-slate)', 'var(--se-purple)')


def number(value):
    return f'{value:,}' if value is not None else '—'


def percentage(count, total):
    if not total:
        return '—'
    fraction = count * 100 / total
    if count and fraction < 0.05:
        return '<0.1%'
    if count < total and fraction >= 99.95:
        return '>99.9%'
    return f'{fraction:.1f}%'


def distribution(rows, key, title, description, link, action, *, donut=False):
    chart = dict(title=title, description=description, link=link, action=action,
                 available=rows is not None, rows=[], donut=donut)
    if rows is None or any(row.get('count') is None for row in rows):
        chart['available'] = False
        return chart
    total = sum(row['count'] for row in rows)
    chart['total'] = number(total)
    stops = []
    running = 0
    for index, row in enumerate(rows):
        count = row['count']
        fraction = count * 100 / total if total else 0
        share = percentage(count, total)
        label = row[key]
        if key != 'label':
            label = NAMES.get(label, label.replace('_', ' ').capitalize())
        color = PALETTE[index % len(PALETTE)] if donut else PALETTE[0]
        if donut and total and count:
            start = running * 100 / total
            running += count
            stops.append(f'{color} {start:.8f}% {running * 100 / total:.8f}%')
        chart['rows'].append(dict(label=label, count=number(count), share=share,
                                  width=f'{fraction:.8f}%', color=color))
    if len(stops) == 1:
        stops.append('transparent 100%')
    chart['gradient'] = ', '.join(stops)
    return chart


def retention_summary(data, config):
    counts = data.get('coverage')
    if not counts or counts.get('scope') != collection_stats.scope(config):
        return None
    classified = counts['complete'] + counts['partial'] + counts['none_retained']
    retained = counts['genuine'] + counts['inconclusive']
    gaps = counts['playback_only'] + counts['missing']
    expected = retained + gaps
    playable = retained + counts['playback_only']

    def ring(title, unit, items, numerator, denominator, caption):
        chart = distribution([{'label': label, 'count': counts[key]} for key, label in items],
                             'label', title, '', None, None, donut=True)
        chart.update(unit=unit, percent=percentage(numerator, denominator),
                     summary=f'{number(numerator)} of {number(denominator)} {caption}')
        return chart

    editions = ring('Edition completeness', 'editions', [
        ('complete', 'All retained'), ('partial', 'Some retained'),
        ('none_retained', 'None retained'), ('drafts', 'Drafts'),
        ('empty', 'No tracklist'),
    ], counts['complete'], classified, 'editions with an expected tracklist are complete')
    tracks = ring('Lossless retention', 'placements', [
        ('genuine', 'Verified genuine'), ('inconclusive', 'Validated inconclusive'),
        ('playback_only', 'Jellyfin only'), ('missing', 'No recorded source'),
    ], retained, expected, 'expected track placements have eligible lossless audio')
    return {
        'charts': [editions, tracks],
        'metrics': [
            ('Missing lossless tracks', number(gaps), 'Includes Jellyfin-only placements', 'incomplete'),
            ('Nearly complete editions', number(counts['nearly']), 'Some retained · 1–2 missing', 'nearly'),
            ('Playback available', percentage(playable, expected),
             f'{number(playable)} of {number(expected)} placements', ''),
            ('Published editions', number(data.get('published_editions')), 'Any recorded published profile', ''),
        ],
    }


def listening_time(ms):
    if ms is None:
        return '—'
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f'{days:,}d {hours}h {minutes}m {seconds}s'
    if hours:
        return f'{hours}h {minutes}m {seconds}s'
    return f'{minutes}:{seconds:02d}' + (f'.{millis:03d}' if millis else '')


def extreme(item, scope, config):
    """Only link to the recorded placement or a still-associated catalog asset."""
    if not item:
        return None
    result = {'time': listening_time(item['ms']), 'label': 'Asset ' + item['asset'][:8]}
    if item['track']:
        track = Track.objects.filter(pk=item['track']).values('title', 'edition_id').first()
        if track:
            result.update(label=track['title'] or 'Untitled track', edition=track['edition_id'],
                          track=item['track'])
    else:
        copies = Location.objects.filter(asset_id=item['asset'], present=True)
        if scope == 'all':
            copies = copies.filter(role__in=['raw', *audio_stats.ROOTS, 'hold'])
        else:
            copies = copies.filter(role=scope, root=config[audio_stats.ROOTS[scope]])
        location = copies.order_by('id').values('pk', 'track__title').first()
        if location:
            result.update(location=location['pk'], label=location['track__title'] or result['label'])
    return result


def audio_context(data, config, requested):
    scope = requested if requested in audio_stats.SCOPES else 'collection'
    context = {'scope': scope, 'scopes': audio_stats.SCOPES.items()}
    audio = data.get('audio')
    if not audio or audio.get('scope') != audio_stats.scope(config):
        return context
    summary = audio['summaries'][scope]
    known, total = summary['known'], summary['total']
    context.update(audio_ready=True, items=number(summary['count']), known=number(known),
                   unavailable=number(summary['count'] - known),
                   total_time=listening_time(total if known else None),
                   total_ms=number(total) if known else None,
                   mean_time=listening_time((total + known // 2) // known if known else None),
                   extremes=[(key.title(), extreme(summary[key], scope, config))
                             for key in ('shortest', 'longest')])
    if scope == 'collection':
        counts = audio['placements']
        context['sources'] = [(label, number(counts.get(key, 0))) for key, label in (
            ('master', 'Pre-share'), ('fallback', 'Jellyfin fallback'),
            ('competing', 'Unresolved · excluded'), ('absent', 'No source · excluded'))]

    groups = summary['groups']
    charts = []

    def numeric(key):
        return (not key.isdigit(), int(key) if key.isdigit() else 0)

    def chart(key, title, description, style, bins=None):
        counts = groups.get(key, {})
        if bins:
            keys = list(bins) + ([audio_stats.UNKNOWN] if audio_stats.UNKNOWN in counts else [])
        elif key in ('sample_rate', 'channels', 'effective_bit_depth'):
            keys = sorted(counts, key=numeric)
        else:
            keys = sorted(counts, key=lambda k: (-counts[k], k))
        rows = []
        for value in keys:
            label = value
            if value.isdigit():
                if key == 'sample_rate':
                    label = f'{int(value):,} Hz'
                elif key == 'channels':
                    label = {'1': 'Mono', '2': 'Stereo'}.get(value, value + ' channels')
                elif key == 'effective_bit_depth':
                    label = value + ' bit'
            rows.append({'label': label, 'count': counts.get(value, 0)})
        donut = style == 'ring' and len(rows) <= len(PALETTE)
        item = distribution(rows, 'label', title, description, None, None, donut=donut)
        item.update(columns=style == 'columns', wide=bool(bins), present=bool(counts))
        if style == 'columns':
            peak = max(counts.values(), default=0) or 1
            for bar, row in zip(item['rows'], rows):
                bar['height'] = f"{100 * row['count'] / peak:.6f}%"
        charts.append(item)

    chart('duration', 'Duration in minutes', 'Each interval excludes its upper limit.', 'columns',
          audio_stats.DURATIONS)
    chart('encoding', 'Lossless and lossy formats', 'Encoding family alone cannot establish source authenticity.', 'ring')
    chart('format', 'Audio formats', 'Recorded format families across the selected scope.', 'ring')
    chart('codec', 'Audio codecs', 'Recorded audio stream codecs.', 'bars')
    chart('channels', 'Channel count', 'Channel layout is not inferred from the count.', 'ring')
    chart('sample_rate', 'Sample rates', 'Recorded samples per second.', 'columns')
    chart('effective_bit_depth', 'Effective bit depth', 'Lossless formats only. Uses the recorded effective depth.', 'ring')
    chart('bitrate', 'Lossy bitrate · kbps', 'Reported or estimated bitrate, not proof of a constant encoder setting.',
          'columns', audio_stats.BITRATES)
    context['audio_charts'] = charts
    declared = groups.get('declared_bit_depth', {})
    effective_depth = groups.get('effective_bit_depth', {})
    denominator = sum(declared.values())
    context['precision_total'] = number(denominator)
    context['depths'] = [
        (depth + ' bit' if depth.isdigit() else depth,
         [(number(values.get(depth, 0)), f'{100 * values.get(depth, 0) / denominator:.6f}%')
          for values in (declared, effective_depth)])
        for depth in sorted(declared.keys() | effective_depth.keys(), key=numeric)
    ] if denominator else []
    return context


def finish_chart(rows):
    if not rows or any(row.get('count') is None for row in rows):
        return []
    peak = max(row['count'] for row in rows) or 1
    return [dict(day=date.fromisoformat(row['label']), count=number(row['count']),
                 height=f"{100 * row['count'] / peak:.6f}%") for row in rows]


def publications(records):
    """Preserve historical profiles and states, including those no longer configured."""
    from .album_views import profile_label
    from .conversion import PROFILES

    if records is None or any(row.get('count') is None for row in records):
        return None
    groups = {name: {} for name in PROFILES}
    primary = ('published', 'external', 'incompatible', 'incomplete')
    extra = ['conflict', 'failed', 'upgrade_pending', 'pending', 'installing']
    for record in records:
        state = record['state']
        groups.setdefault(record['profile_id'], {})[state] = record['count']
        if state not in primary and state not in extra:
            extra.append(state)
    rows = []
    for name, counts in groups.items():
        other = [counts.get(state, 0) for state in extra]
        rows.append(dict(label=profile_label(name) if name in PROFILES else name,
                         main=[number(counts.get(state, 0)) for state in primary],
                         other=number(sum(other)), breakdown=[number(value) for value in other]))
    return dict(rows=rows, headings=[s.replace('_', ' ').capitalize() for s in extra])


def collection(readings, interval, pending):
    snapshot = readings.get('library')
    error = readings.get('library_last_error')
    health = readings.get('library_health')
    state = health.data.get('state') if health else None
    failed = bool(error and (not snapshot or error.refreshed_at > snapshot.refreshed_at))
    busy = (state in ('Counting', 'Next count')
            and (not snapshot or health.refreshed_at > snapshot.refreshed_at)
            and (not failed or health.refreshed_at > error.refreshed_at))
    now = timezone.now()
    future = bool(snapshot and snapshot.refreshed_at > now)
    due = None
    if snapshot and not future and not pending:
        try:
            due = timezone.localtime(snapshot.refreshed_at + timedelta(seconds=interval))
        except OverflowError:
            # Still show elapsed status when a calendar deadline cannot be rendered.
            pass
    if busy:
        status = 'Updating statistics' if snapshot else 'First collection'
    elif failed:
        status = 'Previous snapshot' if snapshot else 'No complete snapshot'
    elif not snapshot:
        status = 'Awaiting first collection'
    elif future:
        status = 'Check snapshot time'
    elif pending:
        status = 'Folder counts pending refresh'
    elif (now - snapshot.refreshed_at).total_seconds() >= interval:
        status = 'Collection due'
    else:
        status = 'Snapshot available'
    amount, unit = (interval // 60, 'minute') if interval % 60 == 0 else (interval, 'second')
    return dict(status=status, busy=busy, failed=failed, error=error, health=health,
                future=future, due=due, interval=f"{amount} {unit}{'s' if amount != 1 else ''}")


def elapsed(seconds):
    return listening_time(round(seconds * 1000)) if seconds is not None and seconds >= 0 else '—'


def processing_report(data, stamp):
    if 'waiting' not in data or 'attempt_days' not in data:
        return {}
    jobs = {r['state']: r['count'] for r in data['jobs']}
    cases = {r['state']: r['count'] for r in data['reviews']}
    ok, failed = jobs.get('succeeded', 0), jobs.get('failed', 0)
    closed = cases.get('approved', 0) + cases.get('dismissed', 0)
    pending = cases.get('pending', 0)
    wait = data['waiting']

    def age(key):
        return elapsed(stamp.timestamp() - wait[key]) if wait[key] is not None else '—'

    metrics = [
        ('Job success', percentage(ok, ok + failed), f'{ok:,} succeeded · {failed:,} failed'),
        ('Review resolution', percentage(closed, closed + pending), f'{closed:,} resolved · {pending:,} pending'),
        ('Mean pending age', age('mean'), 'Oldest pending · ' + age('oldest')),
        ('Mean to first decision', elapsed(wait['first']), f"{wait['decisions']:,} cases with recorded decisions"),
    ]
    reasons = [distribution(data[key], 'label', title, hint, None, None)
               for key, title, hint in (
                   ('blockers', 'Current blockers', 'Includes protective stops such as preserving better audio.'),
                   ('failures', 'Failed attempts', 'Includes past failures even after retry. Older or uncategorized failures are unclassified.'))]
    return dict(outcomes=metrics, reasons=reasons, activity=finish_chart(data['attempt_days']),
                activity_time=parse_datetime(data['attempt_counted_at']),
                durations=[(r['kind'], number(r['n']), elapsed(r['mean']), number(r['succeeded']),
                            number(r['failed']), number(r['search_wait']) if 'search_wait' in r else '—',
                            number(r['provider_wait']) if 'provider_wait' in r else '—') for r in data['durations']])


def storage_report(data, config):
    storage = data.get('storage')
    if not storage:
        return {}
    formats = storage['formats']
    total = sum(row['size'] for row in formats.values())
    rows = [(label, number(r['assets']), r['size'], round(r['size'] / r['assets']),
             percentage(r['size'], total), f"{100 * r['size'] / (total or 1):.6f}%")
            for label, r in sorted(formats.items(), key=lambda item: -item[1]['size'])]
    roles = []
    if data.get('audio', {}).get('scope') == audio_stats.scope(config):
        for key in [*audio_stats.STORAGE_ROOTS, 'combined']:
            r = storage['roles'][key]
            label = {'combined': 'Across roles', 'hold': 'Review hold'}.get(key, key.capitalize())
            roles.append((label, number(r.get('assets', 0)), r.get('size', 0),
                          number(r.get('paths', 0)), r.get('path_bytes', 0)))
    ids = [asset for _, asset, _ in storage['largest']]
    copies = Location.objects.filter(asset_id__in=ids, present=True, role__in=list(audio_stats.STORAGE_ROOTS))
    links = {str(asset): (pk, title) for asset, pk, title in copies.order_by('asset_id', 'pk').distinct(
        'asset_id').values_list('asset_id', 'pk', 'track__title')}
    largest = []
    for size, asset, family in storage['largest']:
        pk, title = links.get(asset, (None, None))
        largest.append((title or 'Asset ' + asset[:8], pk, family, size))
    return dict(storage_ready=True, formats=rows, roles=roles, largest=largest)


def musicbrainz_report(config, limits):
    from .musicbrainz_policy import interval
    row = Statistics.objects.filter(pk='raw_musicbrainz').first()
    data = row.data if row else {}
    passes = data.get('passes', 0)
    requests = data.get('requests', 0)
    health = limits['musicbrainz'].health if 'musicbrainz' in limits else {}
    primary = interval(config, config['MUSICBRAINZ_SERVER_URL'])
    backup = config['MUSICBRAINZ_SERVER_BACKUP_URL']
    return dict(
        primary=f'{primary:.3f}', backup=f'{interval(config, backup):.3f}' if backup else '',
        since=parse_datetime(data['since']) if passes else None,
        passes=number(passes), requests=number(requests),
        average=f'{requests / passes:.3f}' if passes else '—',
        hits=number(data.get('hits', 0)), joined=number(data.get('joined', 0)),
        pacing=elapsed(data.get('pace_seconds', 0)), joining=elapsed(data.get('join_seconds', 0)),
        cooldown=elapsed(health.get('mb_cooldown_seconds', 0)),
        estimate=elapsed(1000 * data.get('slot_seconds', 0) / passes) if passes else '—',
        savings=elapsed(primary * data.get('hits', 0)),
    )


def provider_report(limits):
    probes = Statistics.objects.in_bulk(['cache_lookup_' + key for key in NAMES])
    slots, outcomes, lookups = [], [], []
    for key, name in NAMES.items():
        health = limits[key].health if key in limits else {}
        if 'requests' in health:
            slots.append({'label': name, 'count': health['requests']})
        counts = health.get('analytics') or {}
        if counts:
            values = [number(counts.get(k, 0)) for k in ('ok', 'empty', 'failed', 'limited', 'delayed', 'cooldowns')]
            outcomes.append((name, parse_datetime(counts['since']), values))
        probe = probes.get('cache_lookup_' + key)
        if probe:
            hits, misses = probe.data.get('hits', 0), probe.data.get('misses', 0)
            lookups.append((name, parse_datetime(probe.data['since']), number(hits), number(misses),
                            percentage(hits, hits + misses)))
    return dict(slots=distribution(slots, 'label', '', '', None, None),
                responses=outcomes, lookups=lookups)


@login_required
@never_cache
@require_safe
def index(request):
    tab = request.GET.get('tab', 'library')
    if tab not in dict(TABS):
        tab = 'library'
    staff = request.user.is_staff
    keys = ['library', 'library_health', 'library_last_error', *statistics.ROOT_KEYS.values()]
    if tab == 'growth':
        keys.append('registration_calendar')
    if staff and tab == 'storage':
        keys.append('worker_storage')
    config = effective()
    # Read both revisions in the same statement as the last complete
    # snapshot. Never modify that reading or the dated growth history.
    readings = Statistics.objects.in_bulk(keys)
    revisions = statistics.root_revisions(readings)
    snapshot = readings.get('library')
    data = snapshot.data.copy() if snapshot else {}
    pending = set()
    for name, scope in statistics.SCOPES.items():
        phase = data.get(name)
        if phase and (phase.get('scope') != scope(config)
                      or phase.get('root_revision') != revisions[name]):
            pending.add(name)
            data.pop(name)
    context = dict(section='statistics', tab=tab, tabs=TABS, snapshot=snapshot, stats=data,
                   invalid_statistics_interval=config.get('invalid_statistics_interval'),
                   staff=staff, pending_folders=pending,
                   collector=collection(readings, config['STATISTICS_REFRESH_SECONDS'], pending))
    if tab in ('library', 'quality'):
        locations = distribution(data.get('locations'), 'role', 'Present locations by role',
                                 'Recorded paths. One asset can appear in several locations.',
                                 'catalog', 'Audio catalog')
        quality = distribution(data.get('quality'), 'label', 'Scan evidence',
                               'All recorded audio assets, including history and derivatives.',
                               'statistics', 'Explore quality', donut=True)
        context['charts'] = [locations, quality] if tab == 'library' else [quality, locations]
        if tab == 'library':
            context['coverage'] = retention_summary(data, config)
        context['metrics'] = [
            ('Artists', number(data.get('artists')), 'Excludes merged entries'),
            ('Editions', number(data.get('editions')), 'Includes drafts'),
            ('Track placements', number(data.get('tracks')), 'Includes draft tracks'),
            ('Audio assets', number(data.get('assets')), 'Distinct recorded content'),
        ]
    elif tab == 'composition':
        context.update(collection_reports.composition(data, config))
    elif tab == 'growth':
        context.update(collection_reports.growth(request, readings.get('registration_calendar'),
                                                 config, revisions['coverage']))
    elif tab == 'audio':
        context.update(audio_context(data, config, request.GET.get('scope')))
    elif tab == 'identification' and data.get('identification'):
        from .identification_stats import recent_profiles
        context['profile_estimates']=recent_profiles()
        report=data['identification']
        total,auto,second,rescued=(report[k] for k in ('total','automatic','second','rescued'))
        context['id_metrics']=[
            ('Decisions',number(total),'One per job'),
            ('Automatic',percentage(auto,total),number(auto)+' placements'),
            ('First pass',percentage(auto-rescued,total),number(auto-rescued)+' of all decisions'),
            ('Second pass',percentage(rescued,second),number(rescued)+' of '+number(second)+' reconsidered'),
            ('Identity review',number(total-auto),'Excludes quality reviews')]
        context['charts']=[distribution(report[key],'label',label,help_text,'reviews','Browse reviews')
            for key,label,help_text in (
                ('methods','Decision routes','Automatic routes and cases sent to review.'),
                ('reasons','Review reasons','One main obstacle per job. Candidate differences show the most frequent discrepancy.'),
                ('absent','Missing fields in reviews','One file can lack several fields. These are observations, not necessarily the cause.'))]
        context['id_tables']=[(label,[('Best match' if key == 'profiles' and k == 'best_match' else k,number(a),number(n),percentage(a,n))
            for k,(a,n) in sorted(report.get(key,{}).items())]) for key,label in
            (('profiles','Identification profile'),('formats','Audio format'),('lookups','AcoustID status'))]
    elif tab == 'processing':
        from . import operations
        context['charts'] = [
            distribution(data.get('jobs'), 'state', 'Job states',
                         'Last recorded state of each job, including history.', 'queue', 'Queue'),
            distribution(data.get('reviews'), 'state', 'Review cases',
                         'All cases, including resolved history.', 'reviews', 'Reviews'),
        ]
        if snapshot:
            context.update(processing_report(data, snapshot.refreshed_at))
        context['days'] = finish_chart(data.get('finish_days'))
        if context['days']:
            context['last_day'] = context['days'][-1]['day']
        context['finish_time'] = parse_datetime(data.get('finish_counted_at') or '')
        context['estimate'] = operations.summary(config)
    elif tab == 'publication':
        context['publication'] = publications(data.get('publications'))
    elif tab == 'storage':
        context.update(storage_report(data, config))
        storage = readings.get('worker_storage')
        if storage:
            context['worker_storage'] = storage
            context['reservations'] = [(key.capitalize(), storage.data.get(key))
                                       for key in ('scratch', 'media', 'backup')]
        context['byte_count'] = number(data.get('asset_bytes'))
    elif tab == 'providers':
        cache = data.get('cache')
        context['cache_time'] = parse_datetime(data.get('cache_counted_at') or '')
        context['cache_chart'] = distribution(cache, 'provider', 'Cached responses',
                                              'Includes expired entries.', None, None)
        context['cache_rows'] = [
            (NAMES.get(row['provider'], row['provider']), number(row.get('usable')),
             number(row.get('expired')), number(row.get('count')),
             percentage(row.get('usable', 0), row.get('count'))) for row in cache or []]
        if staff:
            limits = ProviderLimit.objects.in_bulk()
            context.update(provider_report(limits))
            context['mb'] = musicbrainz_report(config, limits)
    return render(request, 'native/statistics.html', context)
