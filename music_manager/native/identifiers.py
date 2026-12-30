"""Separate recording identifiers from release claims. Keep the raw tags."""
import re
from uuid import UUID
from .matching import normalize


PEER_ROLES = ('musicbrainz_albumid', 'musicbrainz_releasetrackid', 'musicbrainz_recordingid',
              'musicbrainz_trackid', 'musicbrainz_artistid', 'musicbrainz_albumartistid',
              'musicbrainz_releasegroupid')


def peer_ids(tags):
    """Keep every claim, including a marker for an invalid supplied UUID."""
    def canonical_id(value):
        try:
            return str(UUID(str(value)))
        except ValueError:
            return ''
    return {key: sorted({canonical_id(v) for v in tags.get(key, [])}) for key in PEER_ROLES}


def peer_conflicts(row, release, track):
    """Check each claim against its own role, including discarded copies."""
    ids = row.get('peer_ids')
    if not isinstance(ids, dict) or not all(k in ids for k in PEER_ROLES):
        return ['missing_peer_ids']
    recording = track['recording']
    valid = {'musicbrainz_albumid': {release['id']},
             'musicbrainz_releasetrackid': {track['id']},
             'musicbrainz_recordingid': {recording['id']},
             'musicbrainz_trackid': {track['id'], recording['id']}}
    conflicts = {key for key,allowed in valid.items() if set(ids[key]) - allowed}
    conflicts.update(key for key in PEER_ROLES if '' in ids[key])
    conflicts.update(key for key,status in credits(ids,release,track,recording).items() if status!='match')
    return sorted(conflicts)


def canonical(field, value):
    if not isinstance(value, str) or len(value) > 160:
        return ''
    compact = re.sub(r'[\s-]', '', value.upper())
    if field == 'isrc':
        return compact if re.fullmatch('[A-Z]{2}[A-Z0-9]{3}[0-9]{7}', compact) else ''
    if field == 'barcode':
        if not re.fullmatch('[0-9]{12,13}', compact) or not int(compact):
            return ''
        return compact if sum(int(n)*(3 if i%2 else 1) for i,n in enumerate(compact[::-1]))%10 == 0 else ''
    key = normalize(value)
    if not key or key in ('unknown', 'none', 'n a', 'not on label') or any(c in value for c in '/\\:\n\r'):
        return ''
    return key.replace(' ', '') if field == 'catalognumber' else key


def claims(tags):
    result = {'invalid': [], 'multiple': []}
    for field in ('isrc','barcode','label','catalognumber'):
        values = set()
        for raw in tags.get(field, []):
            value = canonical(field, raw)
            if value:
                values.add(value.zfill(13) if field=='barcode' else value)
            elif field not in result['invalid']:
                result['invalid'].append(field)
        if len(values) == 1:
            result[field] = values.pop()
        elif values:
            result['multiple'].append(field)
            result.setdefault('sets', {})[field] = sorted(values)
    return result


def recording_codes(wanted, raw):
    """Classify selected facts or one provider response without discarding malformed codes."""
    if not isinstance(raw, (list, tuple)):
        return 'Invalid'
    if not raw:
        return 'Missing'
    codes = {canonical('isrc', v) for v in raw}
    if '' in codes or not wanted:
        return 'Invalid'
    if codes == wanted:
        return 'Exact'
    return 'Overlapping' if codes & wanted else 'Disjoint'


def recording_evidence(status, *, rival=False, present=False):
    if rival and (present or status in ('Exact', 'Overlapping')):
        return 'Contradictory'
    if status == 'Inconsistent':
        return 'Contradictory'
    if status in ('Missing', 'Invalid'):
        return 'Unknown'
    if rival:
        return 'Excluded' if status == 'Disjoint' else 'Unknown'
    return {'Exact':'Confirmed', 'Overlapping':'Compatible', 'Disjoint':'Contradictory'}.get(status, 'Unknown')


def searches(values):
    if values.get('isrc'):
        yield 'recording', [('isrc', values['isrc'])]
    if values.get('barcode'):
        yield 'release', [('barcode', values['barcode'])]
        if len(values['barcode'])==13 and values['barcode'].startswith('0'):
            yield 'release', [('barcode', values['barcode'][1:])]
    if values.get('catalognumber') and values.get('label'):
        yield 'release', [('catno',values['catalognumber']), ('label',values['label'])]


def claimed(values, field):
    if field in values.get('multiple', []):
        return set(values.get('sets', {}).get(field, []))
    return {values[field]} if values.get(field) else set()


def unresolved(values, results):
    """Only provider-confirmed label claims or exact recording ISRC sets can resolve multiplicity."""
    multiple = values.get('multiple', [])
    if not multiple:
        return False
    if values.get('invalid') or any(
            field not in ('label', 'catalognumber', 'isrc') or len(claimed(values, field)) < 2
            or results.get(field) != 'match' for field in multiple):
        return True
    return bool(claimed(values, 'label') and claimed(values, 'catalognumber')
                and results.get('label and number') != 'match')


def label_pairs(release):
    rows = release.get('label-info')
    if isinstance(rows, list):
        for item in rows:
            if isinstance(item, dict):
                label = item.get('label')
                yield (label.get('name') if isinstance(label, dict) else None,
                       item.get('catalog-number'))


def compare(values, release, rec, *, snapshot=None):
    raw_pairs = list(label_pairs(release))
    codes = rec.get('isrcs')
    raw = {'isrc': codes if isinstance(codes, list) else [],
           'barcode': [release.get('barcode')],
           'label': [a for a,b in raw_pairs], 'catalognumber': [b for a,b in raw_pairs]}
    result = {}
    for key, options in raw.items():
        wanted = claimed(values, key)
        if not wanted:
            continue
        known = {canonical(key, v) for v in options} - {''}
        if key == 'barcode':
            known = {v.zfill(13) for v in known}
        if not known:
            result[key] = 'missing'
        elif key == 'isrc' and len(wanted) > 1:
            # Never union codes across recordings or ignore malformed extra codes.
            relation = recording_codes(wanted, options)
            result[key] = ('unverified' if key in values.get('invalid', []) else
                           {'Exact':'match', 'Overlapping':'partial', 'Disjoint':'different'}.get(relation, 'unverified'))
        elif key == 'barcode' and len(wanted) > 1:
            result[key] = 'multiple'
        elif wanted <= known:
            result[key] = 'match'
        else:
            result[key] = 'partial' if wanted & known else 'different'

    # FLAC stores independent lists. Never zip them, assume a Cartesian
    # product or combine information from different releases.
    labels = claimed(values, 'label')
    numbers = claimed(values, 'catalognumber')
    if labels and numbers and result.get('label') == result.get('catalognumber') == 'match':
        pairs = ((canonical('label', a), canonical('catalognumber', b)) for a,b in raw_pairs)
        linked = {(a,b) for a,b in pairs if a in labels and b in numbers}
        if {a for a,b in linked} != labels or {b for a,b in linked} != numbers:
            result['label and number'] = 'different'
        elif {'label', 'catalognumber'}.intersection(values.get('multiple', [])):
            result['label and number'] = 'match'

    if snapshot is not None:
        from .metadata_fields import safe_display
        def display(value):
            return (safe_display(value) or 'Withheld') if isinstance(value, str) and value else 'Unavailable'
        for field in ('barcode', 'isrc'):
            if (field in values.get('invalid', []) or field in values.get('multiple', [])
                    or field in result and result[field] != 'match'):
                snapshot[field] = [display(v) for v in raw[field] if v]
        if ({'label', 'catalognumber'}.intersection(values.get('invalid', []) + values.get('multiple', []))
                or any(result.get(k, 'match') != 'match' for k in ('label', 'catalognumber', 'label and number'))):
            snapshot['pairs'] = [[display(a), display(b)] for a,b in raw_pairs]
    return result


def credits(tags,release,track,recording, *, snapshot=None):
    def members(items):
        return {v['artist']['id'] for v in items or [] if isinstance(v,dict) and
                isinstance(v.get('artist'),dict) and v['artist'].get('id')}
    fields={'musicbrainz_releasegroupid':{release['release-group']['id']},
            'musicbrainz_artistid':members(track.get('artist-credit') or recording.get('artist-credit')),
            'musicbrainz_albumartistid':members(release.get('artist-credit'))}
    result={}
    for key,known in fields.items():
        values={v.lower() for v in tags.get(key,[]) if v}
        if values:
            result[key]='missing' if not known else 'match' if values<=known else 'different'
            if snapshot is not None and result[key] != 'match':
                snapshot[key] = sorted(v for v in known if isinstance(v, str))
    return result
