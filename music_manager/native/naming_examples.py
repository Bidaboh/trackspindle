"""Illustrative paths only. No catalog, storage or provider access."""
from types import SimpleNamespace

from . import naming
from .conversion import PROFILES
from .retention import component, local_folder

LABELS = {'pre-share': 'Pre-share', 'share': 'Share', 'jellyfin': 'Jellyfin'}
DEFAULT_PROFILE = 'flac-24bit'
FOLDERS = ('album_artist', 'album', 'year', 'edition_id')
FILENAMES = ('disc', 'track', 'title', 'track_artist') + FOLDERS
NUMBERED = naming.DEFAULT_CUSTOM['filename']
CREDIT = '{disc}-{track} - {track_artist} - {title}'
STARTERS = (
    ('Artist / Album (Year)', naming.DEFAULT_CUSTOM['folder'], NUMBERED),
    ('Artist / (Year) Album', '{album_artist}/({year}) {album}', NUMBERED),
    ('Artist / Year / Album', '{album_artist}/{year}/{album}', NUMBERED),
    ('Compilation friendly', naming.DEFAULT_CUSTOM['folder'], CREDIT),
    ('Edition separated', '{album_artist}/{album} ({year}) [{edition_id}]', NUMBERED),
)
SAMPLES = (
    ('Single disc', 'Mira Coast', 'Tidal Atlas', '2026', 1, 1, 'Glass Harbor', 'Mira Coast', False),
    ('Compilation · disc 2', 'Various Artists', 'Night Signals', '2002', 2, 3, 'Night Drive', 'Juniper Park', False),
    ('Missing year and track artist', 'Mira Coast', 'Undated Sessions', '', 1, 2, 'Low Tide', '', False),
    ('Local draft · track 15', 'Aster Vale', 'Expanded Edition', '', 2, 15, 'Bonus Track', 'Aster Vale', True),
    ('Joint album credit', 'Mira Coast & Aster Vale', 'Between Shores', '2024', 1, 4, 'Wind / Water', 'Aster Vale', False),
    ('Missing album artist', '', 'Northern Lights', '2023', 1, 5, 'Dawn', 'Mira Coast', False),
)


def example(role, rule, profile, sample, config):
    label, artist, album, year, disc, position, title, credit, local = sample
    edition = SimpleNamespace(album_artist_credit=artist, title=album, date=year,
                              pk='11111111-2222-4333-8444-555555555555',
                              local_state='draft' if local else '')
    track = SimpleNamespace(edition=edition, disc=disc, position=position, title=title,
                            manual_fields=[], provenance={'track_artist_credit': credit},
                            recording=SimpleNamespace(manual_fields=[], artist=None))
    share = role == 'share'
    ext = '.' + PROFILES[profile][0] if share else '.flac'
    try:
        if rule['preset'] == 'custom':
            relative = naming.relative(track, ext, rule)
        else:
            # Legacy sample topology is supplied here instead of querying real tracks.
            if not artist:
                raise ValueError('Resolve the missing album artist before generating a path.')
            if local:
                folder = local_folder(edition)
            elif share:
                folder = f'({naming.folder_year(edition)}) {component(album)}'
            else:
                folder = f'{component(album)} ({naming.folder_year(edition)})'
            number = f'{position:02d}'
            if local or share or disc > 1:
                number = f'{disc}-{number}'
            relative = f'{component(artist)}/{folder}/{number} - {component(title)}{ext}'
        path = (profile + '/' if share else '') + relative
        naming.require_discoverable(path, config)
        return {'label': label, 'path': path, 'parts': [(part, False) for part in path.split('/')]}
    except ValueError as exc:
        return {'label': label, 'error': str(exc)}


def comparison(role, current, proposed, profile, config):
    rows = []
    for sample in SAMPLES:
        before = example(role, current, profile, sample, config)
        after = example(role, proposed, profile, sample, config) if proposed else None
        status = ''
        if after:
            if 'error' in after:
                status = 'Cannot generate'
            elif 'error' in before:
                status = 'Path now available'
            else:
                old = before['path'].split('/')
                new = after['path'].split('/')
                folder = old[:-1] != new[:-1]
                filename = old[-1] != new[-1]
                status = {(True, True): 'Folder and filename change', (True, False): 'Folder changes',
                           (False, True): 'Filename changes', (False, False): 'Same example path'}[folder, filename]
                after['parts'] = [(part, i >= len(old)-1 or part != old[i])
                                  for i, part in enumerate(new[:-1])] + [(new[-1], filename)]
        rows.append({'label': sample[0], 'before': before, 'after': after, 'status': status})
    return rows
