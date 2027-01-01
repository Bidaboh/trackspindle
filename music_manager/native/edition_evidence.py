"""Release evidence for automatic placement. Never merge country variants."""
import hashlib
import json
import re
from collections import OrderedDict
from threading import Lock

from . import matching as m, identification_routes as routes
from .edition_date import compatible_dates, valid_date, valid_territory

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


def copyright_hint(release, tags):
    """Exact organization text is a discovery hint, never an identifier or date."""
    from .metadata_fields import safe_display
    from . import identifiers
    names = set()
    for key in ('copyright','phonographiccopyright'):
        for raw in tags.get(key, []):
            if not isinstance(raw,str) or len(raw)>160 or not safe_display(raw):
                continue
            name = re.sub(r'^\s*(?:[©℗]|\([CPcp]\))?\s*(?:[0-9]{4}\s+)?', '', raw).strip()
            if name and not any(c in name for c in '/;:'):
                names.add(m.normalize(name))
    labels = {m.normalize(name) for name,_ in identifiers.label_pairs(release) if isinstance(name,str)}
    return bool(names & (labels - {''}))


def release_facts(release, tags):
    group = release['release-group']
    facts = {}
    kinds = {m.normalize(v) for v in tags.get('releasetype', [])} & {'album','single','ep'}
    primary = m.normalize(group.get('primary-type'))
    if kinds:
        facts['Release type'] = ('missing' if not primary else 'match' if kinds == {primary} else 'different')
    if tags.get('originaldate'):
        date = group.get('first-release-date')
        if not valid_date(date) or not all(valid_date(v) for v in tags['originaldate']):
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


def folder_year(hints, tags, release):
    """Resolve only a folder year. Never excuse a separate filename date."""
    years = [c for c in hints.get('claims', []) if c.get('field') == 'year']
    if len(years) != 1 or years[0].get('source') not in ('Album folder', 'Dated folder'):
        return ''
    year = hints.get('year_hint')
    edition = release.get('date')
    dates = tags.get('date') or []
    if (not year or year != years[0].get('value') or not dates or
            not compatible_dates([edition, *dates])):
        return ''
    if edition[:4] == year:
        return 'edition'
    original = release['release-group'].get('first-release-date')
    originals = tags.get('originaldate') or []
    if (originals and compatible_dates([original, *originals])
            and original[:4] == year and year < edition[:4]):
        return 'original'
    return ''


def unordered(items):
    if isinstance(items,list) and all(isinstance(item,dict) for item in items):
        return sorted(items,key=lambda item:json.dumps(item,sort_keys=True,separators=(',',':')))
    return items


def country_manifest(release, *, same_country=False, tagged_year=False):
    """Date compatibility is checked across all peers before selection."""
    original = release['release-group'].get('first-release-date')
    if (not valid_territory(release.get('country')) or not valid_date(release.get('date'))
            or original not in ('', None) and not valid_date(original)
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
    value['release-events'] = unordered(events)
    if 'label-info' in value:
        value['label-info'] = unordered(value['label-info'])
    media = []
    for medium in release['media']:
        if not isinstance(medium.get('format'), str) or not medium['format'].strip():
            return ''
        # Medium and release-track UUIDs are release-local. Keep disc IDs,
        # recordings, timings, all credits, order and edition metadata intact.
        copy = dict(medium)
        copy.pop('id', None)
        if 'discs' in copy:
            copy['discs'] = unordered(copy['discs'])
        tracks = []
        for original in medium['tracks']:
            track = dict(original)
            track.pop('id', None)
            recording = dict(track['recording'])
            codes = recording.get('isrcs')
            if 'isrcs' in recording:
                if not isinstance(codes,list) or not all(isinstance(v,str) for v in codes):
                    return ''
                from .identifiers import canonical
                normalized = [canonical('isrc',v) for v in codes]
                # Ignore only order, repeated valid codes and formatting.
                # A malformed ISRC cannot establish edition equivalence.
                if not all(normalized):
                    return ''
                recording['isrcs'] = sorted(set(normalized))
            track['recording'] = recording
            tracks.append(track)
        copy['tracks'] = sorted(tracks, key=lambda t:t['position'])
        media.append(copy)
    value['media'] = sorted(media, key=lambda d:d['position'])
    if same_country:
        return _domestic_manifest(release, value, tagged_year)
    return value


def _domestic_manifest(release, common, tagged_year):
    # Preserve area IDs and event details. Ignore a date only for the
    # explicitly year-tagged comparison. The decision gate validates dates.
    value = dict(common, country=release['country'])
    if not tagged_year:
        value['date'] = release['date']
    value['release-events'] = unordered([
        {k:v for k,v in event.items() if not tagged_year or k!='date'}
        for event in release.get('release-events',[])])
    return value


def _country_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode() if value else b''


def _country_digest(value):
    return hashlib.sha256(_country_bytes(value)).hexdigest() if value else ''


def country_key(release, *, same_country=False, tagged_year=False):
    value = country_manifest(release,same_country=same_country,tagged_year=tagged_year)
    return _country_digest(value)


# Only immutable, release-derived facts live here. Each caller still supplies
# a validated body and its current digest, and checks its own provider evidence.
_FACTS_VERSION = 1
_FACTS_MAX_ENTRIES = 128
_FACTS_MAX_BYTES = 8 * 1024 * 1024
_facts_cache = OrderedDict()
_facts_size = 0
_facts_lock = Lock()


def _remember_facts(key, payload):
    global _facts_size
    if len(payload) > _FACTS_MAX_BYTES:
        return
    with _facts_lock:
        if key in _facts_cache:
            # Another worker finished computing the same facts.
            _facts_cache.move_to_end(key)
            return
        while len(_facts_cache) >= _FACTS_MAX_ENTRIES or _facts_size + len(payload) > _FACTS_MAX_BYTES:
            _, oldest = _facts_cache.popitem(last=False)
            _facts_size -= len(oldest)
        _facts_cache[key] = payload
        _facts_size += len(payload)


def comparison_facts(release, digest, *, background, domestic, sections):
    """Normalize a validated release once, keeping file and policy decisions outside the cache."""
    key = (_FACTS_VERSION, digest, bool(background), bool(domestic), bool(sections))
    with _facts_lock:
        payload = _facts_cache.get(key)
        if payload is not None:
            _facts_cache.move_to_end(key)

    if payload is None:
        # Normalize all media once. The three comparisons differ only in
        # which country, release date and event details they retain.
        common = country_manifest(release)
        same = _domestic_manifest(release, common, False) if common and (domestic or sections) else ''
        encoded = _country_bytes(common)
        facts = dict(country_key=hashlib.sha256(encoded).hexdigest() if encoded else '',
                     domestic=None, domestic_year=None, sections=None, profile=None)
        if not sections or len(encoded) > _FACTS_MAX_BYTES:
            encoded = None
        if background:
            from .edition_comparison import profile
            facts['profile'] = profile(release)
        if domestic and common:
            facts['domestic'] = _country_digest(same)
            facts['domestic_year'] = _country_digest(_domestic_manifest(release, common, True))
        # Keep the already encoded common section only once. Both variants
        # are read-only inputs to manifest_differences within this comparison.
        if not sections or encoded is not None:
            header = json.dumps(facts, separators=(',', ':')).encode()
            if len(header) + 1 + len(encoded or b'') <= _FACTS_MAX_BYTES:
                _remember_facts(key, header + b'\n' + (encoded or b''))
    else:
        header, _, encoded = payload.partition(b'\n')
        facts = json.loads(header)
        if sections:
            common = json.loads(encoded) if encoded else ''
            same = _domestic_manifest(release, common, False) if common else ''
    if sections:
        facts['sections'] = (common, same)
    return facts


MANIFEST_FIELDS = ('unavailable','title','artist-credit','release-group','status','barcode',
                   'label-info','date','country','release-events','packaging','text-representation',
                   'medium_count','medium_format','medium_details','track_count','track_position',
                   'track_title','track_credit','track_duration','recording_id','recording_title',
                   'recording_credit','recording_duration','recording_isrcs','recording_details','other')


def manifest_differences(left, right):
    if not left or not right:
        return ['unavailable']
    differences = set()
    def compare(a,b,fields,other):
        for k in set(a)|set(b):
            if k not in a or k not in b or a[k]!=b[k]:
                differences.add(fields.get(k,other))
    compare({k:v for k,v in left.items() if k!='media'},
            {k:v for k,v in right.items() if k!='media'},
            {k:k for k in MANIFEST_FIELDS},'other')
    if len(left['media'])!=len(right['media']): differences.add('medium_count')
    for a,b in zip(left['media'],right['media']):
        compare({k:v for k,v in a.items() if k!='tracks'},
                {k:v for k,v in b.items() if k!='tracks'},
                {'format':'medium_format'},'medium_details')
        if len(a['tracks'])!=len(b['tracks']): differences.add('track_count')
        for x,y in zip(a['tracks'],b['tracks']):
            compare({k:v for k,v in x.items() if k!='recording'},
                    {k:v for k,v in y.items() if k!='recording'},
                    {'position':'track_position','number':'track_position','title':'track_title',
                     'artist-credit':'track_credit','length':'track_duration'},'medium_details')
            compare(x['recording'],y['recording'],
                    {'id':'recording_id','title':'recording_title','artist-credit':'recording_credit',
                     'length':'recording_duration','isrcs':'recording_isrcs'},'recording_details')
    return sorted(differences)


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


def assignment_evidence(report):
    # rank() decorates only the top report with source filenames. Display
    # metadata must not distinguish two otherwise identical assignments.
    # Arrival order and the order of the evidence labels carry no meaning.
    # Keep the source job, recording, evidence scope, slot and weight.
    # Release-local track UUIDs are necessarily distinct across equivalent editions.
    return [dict({k:v for k,v in entry.items() if k not in ('name','input','reasons','track_id','advisory_local')},
                 reasons=sorted(entry.get('reasons',[])))
            for entry in sorted(report['positions'],key=lambda p:p['job'])]


ASSIGNMENT_FIELDS = ('missing_input','disc','track','weight','reasons','recording_id','evidence_scope','collisions','order_breaks',
                     'tied','margin','matched','total','excluded','focus','incomplete','multiple_placements','other_top_edition','other_recording','other_position','different_date','different_album',
                     'tagged_track_conflict','tagged_recording_conflict','discnumber','tracknumber','context_only')


def assignment_differences(reports, viable, options=None):
    if not reports:
        return []
    reference = reports[0]
    positions = {p['job']:p for p in assignment_evidence(reference)}
    expected = {o['release_id']:o['track_id'] for o in viable}
    differences = []
    for r in reports:
        if r['release'] not in expected:
            if not r.get('excluded_by') and r.get('focus') and all(
                    r.get(k)==reference.get(k) for k in ('matched','total')):
                fields = ['other_top_edition']
                slot = next((o for o in (options or []) if o['release_id']==r['release']
                             and o['track_id']==r.get('focus')),None)
                if slot and viable:
                    if slot['recording_id']!=viable[0]['recording_id']: fields.append('other_recording')
                    if (slot['disc'],slot['position'])!=(viable[0]['disc'],viable[0]['position']):
                        fields.append('other_position')
                    fields.extend(k for k in ('discnumber','tracknumber') if k in slot['mismatches'])
                    if slot.get('context_only'): fields.append('context_only')
                    if slot.get('placement_conflict'): fields.append('tagged_track_conflict')
                    if slot.get('explicit_recording_conflict'): fields.append('tagged_recording_conflict')
                    if 'date' in slot['mismatches']: fields.append('different_date')
                    if 'album' in slot['mismatches']: fields.append('different_album')
                differences.append(dict(release=r['release'],fields=fields))
            continue
        fields = [k for k in ('collisions','order_breaks','tied','incomplete') if r.get(k)]
        fields.extend(k for k in ('margin','matched','total') if r.get(k)!=reference.get(k))
        if sum(o['release_id']==r['release'] for o in viable)>1: fields.append('multiple_placements')
        if not r.get('margin') and 'margin' not in fields: fields.append('margin')
        if r.get('excluded_by'): fields.append('excluded')
        if r.get('focus')!=expected[r['release']]: fields.append('focus')
        actual = {p['job']:p for p in assignment_evidence(r)}
        if fields:
            differences.append(dict(release=r['release'],fields=fields))
        for job in sorted(positions.keys() | actual.keys()):
            lhs,rhs = positions.get(job,{}),actual.get(job,{})
            changed = ['missing_input'] if not lhs or not rhs else [
                k for k in ('disc','track','weight','reasons','recording_id','evidence_scope') if lhs.get(k)!=rhs.get(k)]
            if changed:
                differences.append(dict(release=r['release'], fields=changed,job=job,
                    disc=rhs.get('disc'),track=rhs.get('track'), prior_disc=lhs.get('disc'),prior_track=lhs.get('track')))
    return differences


def decide(options, reports, summary, tags, config, keys, manifests, domestic=None, domestic_year=None):
    """Resolve only a complete, independently supported top assignment."""
    if (not reports or summary['incomplete'] or summary['conflicts'] or summary.get('context_limited')
            or config.get('IDENTIFY_MUSICBRAINZ','standard') != 'standard'):
        return None
    viable = [o for o in options if o['eligible']]
    if len(viable)>1:
        summary['territory_check'] = 'support'
    if not viable or not all(strong(o,tags,config) for o in viable):
        return None
    if len(viable)>1:
        summary['territory_check'] = 'assignment'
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
    summary['territory_check'] = 'date'
    dates = [o['text']['date'] for o in viable]
    source_dates = tags.get('date') or []
    one_year = (len(source_dates)==1 and len(source_dates[0])==4
                and compatible_dates(source_dates)
                and all(compatible_dates([v,source_dates[0]]) for v in dates))
    same_day = compatible_dates(dates + list(source_dates))
    if not same_day and not one_year:
        return None
    expected = assignment_evidence(top)
    by_release = {o['release_id']:o for o in viable}
    same_country = len(countries)==1 and '' not in countries
    if same_country:
        if (config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
                or (len(set(dates))!=1 and not one_year) or not all(o.get('unique_acoustic') for o in viable)
                or any(o.get('recording_fallback') or o.get('context_only') for o in viable)
                or any(v and v not in countries for v in tags.get('releasecountry',[]))):
            summary['territory_check'] = 'support'
            return None
        keys = (domestic_year if one_year and len(set(dates))!=1 else domestic) or {}
    elif (not same_day or any(tags.get('releasecountry', [])) or '' in countries
            or len(countries) != len(ids) and (config.get('IDENTIFY_PROFILE') not in ('balanced','permissive','best_match')
                                               or not all(o.get('unique_acoustic') for o in viable))):
        summary['territory_check'] = 'territory'
        return None
    if len({(o['recording_id'],o['disc'],o['position']) for o in viable}) != 1:
        summary['territory_check'] = 'recording_or_position'
        return None
    if not all(keys.get(rid) for rid in ids) or len({keys[rid] for rid in ids}) != 1:
        summary['territory_check'] = 'manifest'
        return None
    if any(r['focus'] != by_release[r['release']]['track_id']
           or assignment_evidence(r) != expected for r in peers):
        summary['territory_check'] = 'assignment'
        return None
    summary['territory_check'] = 'equivalent'
    winner = min(viable, key=lambda o:(-len(o['text']['date']),
        -len(o['matched_fields']),-o['score'],o['release_id']))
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
    winner['country_equivalent'] = True
    if same_country or len(countries) != len(ids):
        winner['domestic_equivalent'] = True
        winner['year_equivalent'] = one_year and len(set(dates))!=1
    winner['route'] = 'Equivalent editions in one country' if same_country else 'Country-only edition tie'
    winner['assignment_tied'] = False
    summary['country_choice'] = dict(same_country=same_country,countries=sorted(countries), chosen=winner['text']['releasecountry'],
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


def exclusion_values(option, tags, release):
    """Save the compared values while the validated release is available."""
    from .metadata_fields import safe_display
    group = release['release-group']
    rows = []
    def add(label, key, actual):
        def show(values):
            return [safe_display(v) or 'Withheld' for v in values if v]
        rows.append(dict(field=label, source=show(tags.get(key, [])), proposed=show(actual)))

    for key, label, count in (('tracktotal', 'Tracks on disc', option['track_count']),
                              ('disctotal', 'Discs', option['disc_count'])):
        if any(m.number_key(v) != str(count) for v in tags.get(key, []) if v):
            add(label, key, [str(count)])
    if 'releasecountry' in option.get('calendar_conflicts', ()):
        add('Country', 'releasecountry', [option['text']['releasecountry']])
    if 'date' in option.get('calendar_conflicts', ()):
        add('Release date', 'date', [option['text']['date']])
    for label,key,actual in (
            ('Original release date','originaldate',[group.get('first-release-date')]),
            ('Release type','releasetype',[group.get('primary-type')]),
            ('Medium format','media',list(dict.fromkeys(d.get('format') for d in release['media']
                                                        if isinstance(d.get('format'), str)))),
            ('barcode','barcode',[release.get('barcode')]),
            ('musicbrainz_releasegroupid','musicbrainz_releasegroupid',[group['id']])):
        if option['identifiers'].get(label) == 'different':
            add({'barcode':'Barcode', 'musicbrainz_releasegroupid':'Release group ID'}.get(label,label), key, actual)
    pairs = option.get('identifier_values', {}).get('pairs', [])
    for index, key in enumerate(('label','catalognumber')):
        if any(option['identifiers'].get(k) == 'different' for k in (key, 'label and number')):
            add(('Label','Catalog number')[index], key, [pair[index] for pair in pairs])
    return rows


def mark_conflicts(options, reports, summary):
    """A tracklist match cannot override a contradictory release-level claim."""
    by_slot = {(o['release_id'],o['track_id']):o for o in options}
    excluded = {}
    # Disqualify a competing focus only when a single eligible alternative
    # actually supplies the explicit slot. A tie or another position on the
    # same edition cannot be settled by deleting the assigned row.
    pinned = [o for o in options if o.get('eligible') and o.get('joint_assignment')
              and not o.get('id_conflict') and not o.get('context_only')
              and o.get('placement_match') and o.get('recording_match') and o.get('unique_acoustic')
              and not o.get('version_conflict') and not o.get('filename_conflicts')
              and {'discnumber','tracknumber'}<=set(o.get('matched_fields',[]))]
    for report in reports:
        item = by_slot.get((report['release'],report.get('focus')))
        if (len(pinned)==1 and pinned[0]['release_id']!=report['release']
                and report.get('missing_tagged_track') and not report.get('tied')
                and not report.get('collisions') and not report.get('order_breaks')):
            report['excluded_by'] = ['release-track ID']
            if item:
                item['excluded_by'] = report['excluded_by']
            excluded[report['release']] = report['excluded_by']
        if not item:
            continue
        reasons = list(report.get('excluded_by',[]))
        if item.get('totals_conflict'):
            reasons.append('track or disc total')
        if 'releasecountry' in item.get('calendar_conflicts', ()) and valid_territory(item['text']['releasecountry']):
            reasons.append('country')
        # A date mismatch on a real positive source claim cannot be an
        # equally supported assignment. Missing dates remain unresolved.
        if 'date' in item.get('calendar_conflicts', ()) and valid_date(item['text']['date']):
            reasons.append('release date')
        reasons.extend(k for k,v in item['identifiers'].items() if v=='different'
                       and k in ('Original release date','Medium format','Release type','barcode',
                                 'label','catalognumber','label and number','musicbrainz_releasegroupid'))
        if reasons:
            report['excluded_by'] = reasons
            item['excluded_by'] = reasons
            report['exclusion_values'] = item.get('exclusion_values', [])
            excluded[report['release']] = reasons
    if excluded:
        summary['edition_conflicts'] = sorted({key for values in excluded.values() for key in values})


def file_relevance(options, summary, supported):
    """Rank saved file assignments after all automatic gates. Preserve ties."""
    from .metadata_fields import safe_display
    reports = {r['release']:r for r in summary.get('editions', [])}
    supported_ids = {id(o) for o in supported}
    entries = []
    for item in options:
        report = reports.get(item.get('release_id'))
        if not report or not report.get('focus') or report['focus'] != item.get('track_id'):
            continue
        key = (int(id(item) in supported_ids), int(bool(item.get('recording_match'))),
               int(bool(item.get('unique_acoustic'))), int(item.get('title_relation') == 'same'),
               report.get('focus_weight', 0))
        entries.append((key,item,report))
    if not entries:
        return
    ranks = {key:i+1 for i,key in enumerate(sorted({k for k,_,_ in entries}, reverse=True))}
    best = []
    for key,item,report in entries:
        rank = ranks[key]
        report['file_rank'] = item['file_rank'] = rank
        if rank == 1 and key[0]:
            best.append(dict(album=safe_display(item['text']['album']) or 'Withheld',
                             disc=item['disc'], track=item['position'], rank=report.get('rank'),
                             excluded=report.get('excluded_by', [])))
    if best:
        summary['file_leaders'] = best


def describe(options, data, summary):
    """Record independent support without writing a provisional catalog identity."""
    supported = [o for o in options if o.get('recording_id') and o.get('release_id') and
                 o.get('assessment',{}).get('recording')=='supported'
                 and o.get('title_relation')=='same' and 'artist' in o.get('matched_fields',[])
                 and not any(o.get(k) for k in ('id_conflict','recording_conflict','version_conflict',
                                                'outside_tolerance','conflicting_tags'))
                 and o.get('identifiers',{}).get('isrc')!='different'
                 and o.get('duration_delta_ms') is not None]
    file_relevance(options, summary, supported)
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
    raw_conflicts = set(data.get('filename', {}).get('conflicts', []))
    if any(o.get('folder_year_match') == 'original' for o in options):
        raw_conflicts.discard('date')
        summary['original_folder_year'] = True
    summary['filename_difference'] = bool(raw_conflicts)
    summary['album_difference'] = bool(supported and all('album' in o.get('mismatches',[]) for o in supported))
    if (summary['album_difference'] and summary.get('supported_recording') and
            any(o.get('recording_match') and o.get('unique_acoustic') and o.get('file_rank') == 1
                and (o.get('totals_conflict') or 'tracknumber' in o['mismatches']) for o in supported)):
        summary['check_album_tags'] = True
