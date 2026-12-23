"""Release evidence for automatic placement. Never merge country variants."""
from datetime import date
import hashlib
import json
import re

from . import matching as m, identification_routes as routes

_SUFFIX = re.compile(r'(.+?)\s+(?:[-–—]\s*(Single|EP)|\((Single|EP)\)|\[(Single|EP)\])', re.I)


def split_type(value):
    hit = _SUFFIX.fullmatch((value or '').strip())
    if hit and m.normalize(hit[1]):
        return hit[1].strip(), next(v for v in hit.groups()[1:] if v).lower()
    return value, ''


def album_alias(value, release):
    base, kind = split_type(value)
    group = release['release-group']
    return bool(kind and m.normalize(group.get('primary-type')) == kind
                and m.discovery_text(base) == m.discovery_text(release['title'])
                and m.discovery_text(base) == m.discovery_text(group.get('title')))


def release_facts(release, tags):
    group = release['release-group']
    facts = {}
    kinds = {m.normalize(v) for v in tags.get('releasetype', [])} & {'album','single','ep'}
    primary = m.normalize(group.get('primary-type'))
    if kinds:
        facts['Release type'] = ('missing' if not primary else 'match' if kinds == {primary} else 'different')
    if tags.get('originaldate'):
        date = group.get('first-release-date')
        if not isinstance(date, str):
            date = ''
        facts['Original release date'] = ('missing' if not date else 'match' if all(
            m.compare_tag('date', original, date) is True for original in tags['originaldate']) else 'different')
    # Source medium is separate from the file codec. Only compare explicit types.
    formats = {'cd', 'digital media', 'vinyl', 'cassette', 'sacd', 'dvd audio', 'blu ray'}
    claimed = {m.normalize(v) for v in tags.get('media', [])} & formats
    actual = {m.normalize(d.get('format')) for d in release['media']}
    if claimed:
        facts['Medium format'] = ('missing' if not actual <= formats else
                                  'match' if len(claimed) == 1 and claimed == actual else
                                  'different' if claimed.isdisjoint(actual) else 'missing')
    return facts


def compatible_dates(values):
    """All dates must describe the same day at their respective precision."""
    if not values:
        return False
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?', value):
            return False
        try:
            date.fromisoformat(value + {4:'-01-01', 7:'-01', 10:''}[len(value)])
        except ValueError:
            return False
    # Compare every prefix to the longest value, so a common year cannot
    # hide two conflicting months or two different days.
    precise = max(values, key=len)
    return all(precise.startswith(value) for value in values)


def country_key(release):
    """Date compatibility is checked across all peers before selection."""
    if (not re.fullmatch('[A-Z]{2}', release.get('country') or '') or not release.get('date')
            or not release.get('artist-credit')):
        return ''
    value = dict(release)
    value.pop('id')
    country = value.pop('country')
    release_date = value.pop('date')
    events = []
    if not isinstance(value.get('release-events', []), list):
        return ''
    for event in value.get('release-events') or []:
        if not isinstance(event, dict):
            return ''
        area = event.get('area') or {}
        if not isinstance(area, dict) or area.get('iso-3166-1-codes') != [country]:
            return ''
        # MusicBrainz repeats the release date in the territorial event.
        # Preserve all independent event data and reject discrepancies.
        if 'date' in event and event['date'] != release_date:
            return ''
        events.append({k:v for k,v in event.items() if k not in ('area','date')})
    value['release-events'] = events
    media = []
    for medium in release['media']:
        if not isinstance(medium.get('format'), str) or not medium['format'].strip():
            return ''
        tracks = [{k:v for k,v in t.items() if k != 'id'} for t in medium['tracks']]
        media.append({**medium, 'tracks': sorted(tracks, key=lambda t:t['position'])})
    value['media'] = sorted(media, key=lambda d:d['position'])
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def strong(option, tags, config):
    fields = set(option['matched_fields'])
    audio, release, _ = routes.corroboration(option)
    named = {'title','artist','album','albumartist','date','tracknumber'} <= fields
    placed = 'discnumber' in fields or option['single_medium']
    exact_metadata = ('discnumber' in fields and tags.get('date') == [option['text']['date']]
                      and len(option['text']['date']) == 10 and not option.get('type_alias')
                      and option['duration_delta_ms'] is not None and option['duration_delta_ms'] <= 1000)
    proof = audio or release or exact_metadata
    return (option['eligible'] and option['joint_assignment'] and named and placed and proof
            and option['title_relation'] == 'same' and not option.get('filename_conflicts')
            and not m.version_conflict(tags, option['text']['title'])
            and 'missing' not in option['identifiers'].values()
            and option['duration_delta_ms'] <= min(config.get('IDENTIFY_DURATION_MS',2000),2000))


def decide(options, reports, summary, tags, config, keys, manifests):
    """Resolve only a complete, independently supported top assignment."""
    if (not reports or summary['incomplete'] or summary['conflicts'] or summary.get('context_limited')
            or config.get('IDENTIFY_MUSICBRAINZ','standard') != 'standard'):
        return None
    viable = [o for o in options if o['eligible']]
    if not viable or not all(strong(o,tags,config) for o in viable):
        return None
    ids = {o['release_id'] for o in viable}
    if len(ids) != len(viable):
        return None
    # Every other equally ranked hypothesis must be accounted for. Never
    # overlook an unexamined context edition or a tie within a tracklist.
    top = reports[0]
    if top.get('excluded_by') or not top.get('focus') or top['release'] not in ids:
        return None
    peers = [r for r in reports if not r.get('excluded_by') and r.get('focus') and r['matched'] == top['matched']
             and r['total'] == top['total']]
    if {r['release'] for r in peers} != ids or any(
            r['tied'] or r['collisions'] or r['order_breaks'] or not r['margin'] for r in peers):
        return None
    if len(ids) == 1:
        item = viable[0]
        if not routes.corroboration(item)[0]:
            return None
        # A corroborated release type or exact totals can distinguish a single
        # even when a distributor supplies only the year.
        specific = any(item['identifiers'].get(k)=='match' for k in (
            'Original release date','Medium format','Release type','label','catalognumber','barcode'))
        distinguished = summary.get('edition_conflicts') and (
            tags.get('tracktotal') or tags.get('disctotal') or tags.get('releasecountry') or specific)
        if not (item['type_alias'] or distinguished
                or item['identifiers'].get('musicbrainz_releasegroupid') == 'match'
                or tags.get('tracktotal') and tags.get('disctotal')):
            return None
        item['route'] = 'Recording and release evidence'
        return item
    countries = {o['text']['releasecountry'] for o in viable}
    dates = [o['text']['date'] for o in viable]
    if not compatible_dates(dates + list(tags.get('date') or [])):
        return None
    if (any(tags.get('releasecountry', [])) or len(countries) != len(ids) or '' in countries
            or len({(o['recording_id'],o['disc'],o['position']) for o in viable}) != 1
            or len({keys[rid] for rid in ids}) != 1 or not keys[top['release']]
            or any(r['positions'] != top['positions'] for r in peers)):
        return None
    winner = min(viable, key=lambda o:(-len(o['text']['date']), -o['score'], o['release_id']))
    # Keep the proposal, evidence display and final rank check aligned.
    # Only the already-equivalent top peers can change order.
    if winner['release_id'] != top['release']:
        selected = next(r for r in peers if r['release'] == winner['release_id'])
        reports.remove(selected)
        reports.insert(0, selected)
        for rank, report in enumerate(reports, 1):
            report['rank'] = rank
        ranks = {r['release']:r['rank'] for r in reports}
        for option in options:
            option['album_rank'] = ranks[option['release_id']]
        top = selected
    winner['country_peers'] = {rid:manifests[rid] for rid in sorted(ids)}
    winner['route'] = 'Country-only edition tie'
    winner['assignment_tied'] = False
    summary['country_choice'] = dict(countries=sorted(countries), chosen=winner['text']['releasecountry'],
                                     release=winner['release_id'], date=winner['text']['date'],
                                     precision_preferred=len(set(dates)) > 1,
                                     alternatives=sorted((o['text']['releasecountry'],o['text']['date'])
                                                         for o in viable))
    # Retain the raw tie for diagnostics. Compare profile lead against the
    # nearest genuinely different edition, never against the country copy.
    top['country_resolved'] = True
    rival = next((r for r in reports if r['release'] not in ids and not r.get('excluded_by') and r.get('focus')), None)
    top['distinct_separation'] = (top['total']-rival['total'] if rival and
                                  rival['matched']==top['matched'] else None)
    return winner


def mark_conflicts(options, reports, summary):
    """A tracklist match cannot override a contradictory release-level claim."""
    by_slot = {(o['release_id'],o['track_id']):o for o in options}
    excluded = {}
    for report in reports:
        item = by_slot.get((report['release'],report.get('focus')))
        if not item:
            continue
        reasons = []
        if item.get('totals_conflict'):
            reasons.append('track or disc total')
        if 'releasecountry' in item['mismatches'] and item['text']['releasecountry']:
            reasons.append('country')
        reasons.extend(k for k,v in item['identifiers'].items() if v=='different'
                       and k in ('Original release date','Medium format','Release type','barcode',
                                 'label','catalognumber','label and number','musicbrainz_releasegroupid'))
        if reasons:
            report['excluded_by'] = reasons
            excluded[report['release']] = reasons
    if excluded:
        summary['edition_conflicts'] = sorted({key for values in excluded.values() for key in values})


def describe(options, data, summary):
    """Record independent support without writing a provisional catalog identity."""
    supported = [o for o in options if o.get('recording_id') and o.get('release_id') and
                 o.get('assessment',{}).get('recording')=='supported'
                 and o.get('title_relation')=='same' and 'artist' in o.get('matched_fields',[])
                 and not any(o.get(k) for k in ('id_conflict','recording_conflict','version_conflict',
                                                'outside_tolerance','conflicting_tags'))
                 and o.get('identifiers',{}).get('isrc')!='different'
                 and o.get('duration_delta_ms') is not None]
    recordings = {o['recording_id'] for o in supported}
    if len(recordings)==1 and not summary.get('conflicts') and not summary.get('temporary_provider'):
        groups = {o.get('release_group') for o in supported}
        summary['supported_recording'] = dict(
            recording=next(iter(recordings)), editions=len({o['release_id'] for o in supported}),
            group=next(iter(groups)) if len(groups)==1 and None not in groups else '',
            position=all(o['assessment']['position']=='supported' for o in supported)
                     and len({(o['disc'],o['position']) for o in supported})==1,
            duration=min(o['duration_delta_ms'] for o in supported))
    viable = [o for o in options if o.get('eligible') and o.get('release_group')]
    if len(viable)>1 and not summary.get('country_choice'):
        differences = []
        for key,label in [('recording_id','recording'),('release_group','release group'),
                          ('disc','disc'),('position','track position'),('medium_format','format'),
                          ('track_count','track count'),('disc_count','disc count')]:
            if len({o.get(key) for o in viable})>1:
                differences.append(label)
        if not compatible_dates([o['text']['date'] for o in viable]):
            differences.append('release date')
        for key,label in [('album','album title'),('artist','artist credit'),
                          ('albumartist','album credit'),('title','track title')]:
            if len({o['text'].get(key) for o in viable})>1:
                differences.append(label)
        summary['edition_differences'] = differences
        summary['unresolved_editions'] = True
    summary['automatic_candidates'] = len(options)
    summary['type_alias'] = any(o.get('type_alias') for o in options)
    summary['filename_difference'] = bool(data.get('filename',{}).get('conflicts'))
    summary['album_difference'] = bool(supported and all('album' in o.get('mismatches',[]) for o in supported))
