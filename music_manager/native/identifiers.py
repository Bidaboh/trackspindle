"""Separate recording identifiers from release claims. Keep the raw tags."""
import re
from .matching import normalize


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
    return result


def searches(values):
    if values.get('isrc'):
        yield 'recording', [('isrc', values['isrc'])]
    if values.get('barcode'):
        yield 'release', [('barcode', values['barcode'])]
        if len(values['barcode'])==13 and values['barcode'].startswith('0'):
            yield 'release', [('barcode', values['barcode'][1:])]
    if values.get('catalognumber') and values.get('label'):
        yield 'release', [('catno',values['catalognumber']), ('label',values['label'])]


def compare(values, release, rec):
    labels = release.get('label-info') or []
    pairs = [(canonical('label', item['label'].get('name')) if isinstance(item.get('label'),dict) else '',
              canonical('catalognumber',item.get('catalog-number')))
             for item in labels if isinstance(item,dict)] if isinstance(labels,list) else []
    codes = rec.get('isrcs')
    expected = {'isrc': [canonical('isrc', v) for v in codes] if isinstance(codes,list) else [],
                'barcode': [canonical('barcode', release.get('barcode'))],
                'label': [a for a,b in pairs], 'catalognumber':[b for a,b in pairs]}
    result = {}
    for key, options in expected.items():
        if key not in values:
            continue
        normalize = (lambda x: x.zfill(13)) if key == 'barcode' else str
        known = {normalize(v) for v in options if v}
        result[key] = 'missing' if not known else 'match' if normalize(values[key]) in known else 'different'
    if result.get('label') == result.get('catalognumber') == 'match' and (
            values['label'], values['catalognumber']) not in pairs:
        result['label and number'] = 'different'
    return result


def credits(tags,release,track,recording):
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
    return result
