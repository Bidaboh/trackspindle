"""Metadata output policies for text, artwork and local measurements.

No policy edit queues publication, changes audio, or dirties existing
editions. Policies apply during normal processing or explicit managed updates.
"""
from copy import deepcopy
import hashlib
import json
import re

CATEGORIES = {
    'core': 'Core identification and manually confirmed metadata (always included)',
    'extended': 'Extended track and release details',
    'industry': 'Industry identifiers, labels and rights',
    'credits': 'Credits, contributors and works',
    'genres': 'Genres, styles and mood',
    'analysis': 'Musical characteristics and audio measurements',
    'lyrics_notes': 'Lyrics and music notes',
    'links': 'Official links',
}
INHERITANCE = {
    'standardized': 'Only Standardized',
    'useful': 'Preserve Useful',
    'all': 'Preserve all (except sensitive/application data)',
}
ARTWORK_TYPES = {
    'front': 'Front cover',
    'back': 'Back cover',
    'booklet': 'Booklet / liner notes',
    'medium': 'Disc / medium',
    'artist': 'Artist / performer',
    'other': 'Other artwork',
}
ARTWORK_MODES = {
    'force_embed': 'Force Embed',
    'force_remove': 'Force Remove',
    'upgrade': 'Upgrade Original',
    'missing': 'Add If Missing',
    'ignore': 'Ignore Embedded Artwork',
}
DIMENSIONS = {0: 'Best quality', **{n: f'{n} × {n}' for n in
    (128, 256, 512, 768, 1080, 1200, 1600, 2048, 3000)}}
ANALYSIS_MODES = {
    'full': 'Tempo, key, beat grouping evidence, ReplayGain, loudness range and peaks',
    'gain_loudness': 'ReplayGain, loudness, range and peaks only',
    'none': 'No new local measurements',
}
OUTPUTS = ('jellyfin', 'aiff-24bit', 'aiff-16bit', 'flac-24bit',
           'flac-16bit', 'mp3-320kbps', 'mp3-128kbps')
SETTING_PREFIX = 'METADATA_OUTPUT_POLICY:'


def default_policy(master=False):
    return {
        'categories': list(CATEGORIES),
        'inheritance': 'useful' if master else 'standardized',
        'artwork': {
            kind: {'mode': 'upgrade' if kind == 'front' else 'ignore',
                   'dimensions': 0, 'size_kb': 0}
            for kind in ARTWORK_TYPES
        },
    }


def validate_policy(value):
    if not isinstance(value, dict) or set(value) != {'categories', 'inheritance', 'artwork'}:
        raise ValueError('Invalid metadata output policy')
    categories = value['categories']
    if not isinstance(categories, list) or any(
            not isinstance(v, str) or v not in CATEGORIES for v in categories):
        raise ValueError('Choose recognized metadata categories')
    if value['inheritance'] not in INHERITANCE:
        raise ValueError('Choose a recognized inherited-tag policy')
    artwork = value['artwork']
    if not isinstance(artwork, dict) or set(artwork) != set(ARTWORK_TYPES):
        raise ValueError('Choose settings for every artwork type')
    result = {'categories': [k for k in CATEGORIES if k == 'core' or k in categories],
              'inheritance': value['inheritance'], 'artwork': {}}
    for kind, rule in artwork.items():
        if not isinstance(rule, dict) or set(rule) != {'mode', 'dimensions', 'size_kb'}:
            raise ValueError('Invalid artwork rule')
        mode, dimensions, size = rule['mode'], rule['dimensions'], rule['size_kb']
        if (mode not in ARTWORK_MODES or type(dimensions) is not int or dimensions not in DIMENSIONS
                or type(size) is not int or size < 0):
            raise ValueError('Choose a valid artwork mode, dimensions and nonnegative integer kB')
        result['artwork'][kind] = {'mode': mode, 'dimensions': dimensions, 'size_kb': size}
    return result


def edit_fields(post):
    """Read only recognized controls. Keep validation and redisplay in sync."""
    errors = {}
    def choice(key, choices, message):
        values = post.getlist(key)
        if len(values) != 1 or values[0] not in choices:
            errors[key] = message
            return None
        return values[0]

    categories = post.getlist('categories')
    if any(key not in CATEGORIES for key in categories):
        errors['categories'] = 'Select recognized metadata categories.'
    inheritance = choice('inheritance', INHERITANCE, 'Choose how to preserve inherited tags.')
    artwork = {}
    dimensions = {str(k): k for k in DIMENSIONS}
    for kind, label in ARTWORK_TYPES.items():
        mode = choice(kind + '_mode', ARTWORK_MODES, f'{label} needs an embedding rule.')
        target = choice(kind + '_dimensions', dimensions, f'{label} needs a target dimension.')
        key = kind + '_size_kb'
        values = post.getlist(key)
        raw = values[0] if len(values) == 1 else ''
        try:
            if not raw.isascii() or not raw.isdecimal():
                raise ValueError()
            size = int(raw)
        except ValueError:
            errors[key] = f'{label} needs a nonnegative whole number of kB.'
            size = raw if len(raw) <= 64 and re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', raw) else ''
        artwork[kind] = {'mode': mode, 'dimensions': dimensions.get(target), 'size_kb': size}
    return dict(categories=[k for k in CATEGORIES if k in categories],
                inheritance=inheritance, artwork=artwork), errors


def parse_form(post):
    from django.core.exceptions import ValidationError
    fields, errors = edit_fields(post)
    if errors:
        raise ValidationError(list(errors.values()))
    return validate_policy(fields)


def redisplay(row, post):
    fields, errors = edit_fields(post)
    row['redisplayed'] = True
    row['categories_error'] = errors.get('categories')
    row['inheritance_error'] = errors.get('inheritance')
    for option in row['categories']:
        option['checked'] = option['key'] in fields['categories']
    for option in row['inheritance']:
        option['selected'] = option['key'] == fields['inheritance']
    for art in row['artwork']:
        key = art['key']
        proposal = fields['artwork'][key]
        for name in ('mode', 'dimensions', 'size_kb'):
            art[name + '_error'] = errors.get(key + '_' + name)
        for option in art['modes']:
            option['selected'] = option['key'] == proposal['mode']
        for option in art['dimensions']:
            option['selected'] = option['key'] == proposal['dimensions']
        art['size'] = proposal['size_kb']


def for_output(output, saved=None):
    if output == 'pre-share':
        return default_policy(master=True)
    if output not in OUTPUTS:
        raise ValueError('Unknown metadata output')
    if saved is None:
        from .models import Setting
        saved = dict(Setting.objects.filter(pk=SETTING_PREFIX + output).values_list('name', 'value'))
    value = saved.get(SETTING_PREFIX + output)
    return default_policy() if value is None else validate_policy(value)


def for_location(location, saved=None):
    if location.role == 'share':
        output = location.relative_path.split('/', 1)[0]
        return for_output(output, saved) if output in OUTPUTS and output != 'jellyfin' else None
    if location.role in ('pre-share', 'jellyfin'):
        return for_output(location.role, saved)
    return None


def includes(policy, category, manual=False):
    return manual or category == 'core' or category in policy['categories']


def artwork_target(rule):
    """Return a target kind and value, not a hard maximum or resize instruction."""
    if rule['mode'] in ('force_remove', 'ignore'):
        return None
    if rule['size_kb']:
        return ('bytes', rule['size_kb'] * 1000)
    if rule['dimensions']:
        return ('dimensions', rule['dimensions'])
    return ('best', None)


def signature(policy):
    value = validate_policy(deepcopy(policy))
    # Targets ignored by the mode or by a positive byte target are not effective.
    for rule in value['artwork'].values():
        if rule['mode'] in ('force_remove', 'ignore'):
            rule['dimensions'] = rule['size_kb'] = 0
        elif rule['size_kb']:
            rule['dimensions'] = 0
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def policy_fields(value):
    fields = {'Metadata': ', '.join(label for k, label in CATEGORIES.items() if k in value['categories']),
              'Inherited tags': INHERITANCE[value['inheritance']]}
    for key, label in ARTWORK_TYPES.items():
        art = value['artwork'][key]
        fields[label] = '{} · {} · {} kB'.format(ARTWORK_MODES[art['mode']],
                                                  DIMENSIONS[art['dimensions']], art['size_kb'])
    return fields


def policy_differences(value):
    current = policy_fields(value)
    return [(field, default, current[field]) for field, default in policy_fields(default_policy()).items()
            if default != current[field]]


def settings_rows():
    from .models import Setting
    saved = dict(Setting.objects.filter(name__in=[SETTING_PREFIX + o for o in OUTPUTS])
                 .values_list('name', 'value'))
    rows = []
    for output in OUTPUTS:
        policy = for_output(output, saved)
        rows.append({
            'name': output, 'label': 'Jellyfin playback' if output == 'jellyfin' else output,
            'saved': SETTING_PREFIX + output in saved,
            'changed': policy != default_policy(),
            'effective': policy_fields(policy),
            'differences': policy_differences(policy),
            'included': len(policy['categories']),
            'preserve': INHERITANCE[policy['inheritance']],
            'front': ARTWORK_MODES[policy['artwork']['front']['mode']],
            'categories': [{'key': k, 'label': v, 'checked': k in policy['categories']}
                           for k, v in CATEGORIES.items() if k != 'core'],
            'inheritance': [{'key': k, 'label': v, 'selected': k == policy['inheritance']}
                            for k, v in INHERITANCE.items()],
            'artwork': [{'key': k, 'label': v, 'size': policy['artwork'][k]['size_kb'],
                         'modes': [{'key': m, 'label': label, 'selected': m == policy['artwork'][k]['mode']}
                                   for m, label in ARTWORK_MODES.items()],
                         'dimensions': [{'key': n, 'label': label,
                                         'selected': n == policy['artwork'][k]['dimensions']}
                                        for n, label in DIMENSIONS.items()]}
                        for k, v in ARTWORK_TYPES.items()],
        })
    return rows
