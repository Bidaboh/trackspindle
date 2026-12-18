"""Validated environment and saved overrides; never store startup secrets."""
import os
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from django.core.exceptions import ValidationError
from .models import Setting
from . import naming

DEFAULTS = {
    'RAW_FILES_DIRECTORY_PATH': '/music/raw',
    'PRE_SHARE_DIRECTORY_PATH': '/music/pre-share',
    'SHARE_DIRECTORY_PATH': '/music/share',
    'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH': '/music/jellyfin',
    'NUMBER_OF_WORKERS': 1,
    'MAX_CONCURRENT_CONVERSIONS': 0,
    'MAX_SCRATCH_MIB': 0,
    'MUSICBRAINZ_SERVER_URL': 'https://musicbrainz.org',
    'MUSICBRAINZ_SERVER_BACKUP_URL': '',
    'MUSICBRAINZ_USER_AGENT': 'MusicManager/0.3 (https://github.com/Bidaboh/trackspindle)',
    'TIMEZONE': 'UTC',
    'DISCOVERY_STABLE_SECONDS': 30,
    'DISCOVERY_INTERVAL_SECONDS': 30,
    'DISCOVERY_EXCLUDE_GLOBS': 'test-*, *.part.*, *.tmp.*, *.partial.*, *.download.*, tmp, temp, incomplete, tests, fixtures',
    'PROCESSING_AUTO_START': True,
    'AUTOMATIC_ALBUM_COMPLETION': True,
    'PROVIDER_REQUEST_TIMEOUT_SECONDS': 30,
    'PROVIDER_CACHE_TTL_SECONDS': 604800,
    'PROCESSING_MAX_RETRIES': 3,
    'LOG_RETENTION_DAYS': 30,
    'LOG_MAX_BYTES': 10485760,
    'BACKUP_DIRECTORY_PATH': '/config/backups',
    'BACKUP_INTERVAL_HOURS': 0,
    'PERMANENT_RESCAN_INTERVAL_SECONDS': 86400,
    'STATISTICS_REFRESH_SECONDS': 900,
    'STATISTICS_BUSY_DELAY_SECONDS': 15,
    'MIN_FREE_SPACE_MIB': 256,
    'COMBINE_STORAGE_ESTIMATES': False,
    'REVIEW_RETENTION': 'hold',
    'FLACCHECK_DETAILED_ANALYSIS': True,
    'LOCAL_AUDIO_ANALYSIS': 'full',
    **{key: naming.LEGACY for key in naming.KEYS.values()},
}
ROLES = {'raw': 'RAW_FILES_DIRECTORY_PATH', 'pre-share': 'PRE_SHARE_DIRECTORY_PATH',
         'share': 'SHARE_DIRECTORY_PATH', 'jellyfin': 'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'}
PATH_SETTINGS=set(ROLES.values())|{'BACKUP_DIRECTORY_PATH'}
EDITABLE = set(DEFAULTS) - {'PROCESSING_AUTO_START'} - set(naming.KEYS.values())

def validate(name, value):
    default = DEFAULTS[name]
    try:
        if name in naming.KEYS.values():return naming.validate(value)
        if isinstance(default, bool):
            if str(value).lower() not in ('true', 'false'):
                raise ValueError()
            return str(value).lower() == 'true'
        if isinstance(default, int):
            result = int(value)
            minimum = 0 if name in ('DISCOVERY_STABLE_SECONDS', 'PROCESSING_MAX_RETRIES', 'NUMBER_OF_WORKERS','MAX_CONCURRENT_CONVERSIONS','MAX_SCRATCH_MIB','BACKUP_INTERVAL_HOURS','PERMANENT_RESCAN_INTERVAL_SECONDS','STATISTICS_BUSY_DELAY_SECONDS','MIN_FREE_SPACE_MIB') else 1
            if result < minimum:
                raise ValueError()
            return result
        value = str(value).strip()
        if name in set(ROLES.values()) | {'BACKUP_DIRECTORY_PATH'}:
            path = Path(value)
            if not path.is_absolute() or '..' in path.parts or path == Path('/'):
                raise ValueError()
            return str(path)
        if name in ('MUSICBRAINZ_SERVER_URL', 'MUSICBRAINZ_SERVER_BACKUP_URL'):
            if not value and name.endswith('BACKUP_URL'):
                return ''
            url = urlsplit(value)
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError()
            return value.rstrip('/')
        if name == 'TIMEZONE':
            ZoneInfo(value)
        if name == 'LOCAL_AUDIO_ANALYSIS':
            from .metadata_policy import ANALYSIS_MODES
            if value not in ANALYSIS_MODES:
                raise ValueError()
        if name == 'REVIEW_RETENTION' and value not in ('hold', 'raw'):
            raise ValueError()
        if name == 'MUSICBRAINZ_USER_AGENT' and (not value or '\n' in value or '\r' in value):
            raise ValueError()
        return value
    except (ValueError, TypeError, KeyError):
        raise ValidationError(f'Invalid value for {name}') from None

def effective():
    saved = dict(Setting.objects.filter(name__in=DEFAULTS).values_list('name', 'value'))
    values = {k: validate(k, saved.get(k, os.environ.get(k, d))) for k, d in DEFAULTS.items()}
    roots = [Path(values[k]) for k in ROLES.values()]
    for i, a in enumerate(roots):
        for b in roots[i+1:]:
            if a.is_relative_to(b) or b.is_relative_to(a):
                raise ValidationError('Music role directories must not overlap.')
    backup=Path(values['BACKUP_DIRECTORY_PATH'])
    if any(backup.is_relative_to(r) or r.is_relative_to(backup) for r in roots):
        raise ValidationError('Backup and music directories must not overlap.')
    flag=os.environ.get('MEDIA_WRITE_ENABLED','false').lower()
    if flag not in ('true','false'):
        raise ValidationError('MEDIA_WRITE_ENABLED must be true or false')
    values['MEDIA_WRITE_ENABLED']=flag=='true'
    return values

def source(name):
    if Setting.objects.filter(name=name).exists():
        return 'Saved override'
    return 'Environment' if name in os.environ else 'Default'



HELP={
    'RAW_FILES_DIRECTORY_PATH':'Incoming transient audio. Music Manager never automatically deletes raw files.',
    'PRE_SHARE_DIRECTORY_PATH':'Eligible lossless tracks (validated GENUINE or INCONCLUSIVE) and optional hidden review holds.',
    'SHARE_DIRECTORY_PATH':'Six publication profile directories. Changing this setting never moves existing media.',
    'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH':'Permanent playback audio and album artwork.',
    'MAX_CONCURRENT_CONVERSIONS':'Simultaneous publication track builds, including audio verification. 0 uses the available workers. Lower this if conversions compete for CPU. Running builds finish normally.',
    'MAX_SCRATCH_MIB':'Maximum combined estimated scratch space in MiB for publication builds and temporary lossless scans. 0 disables this extra limit. If one track exceeds this limit, raise it before retrying. An initial adoption failure holds raw processing until retried or deferred. This is an estimate, not a filesystem quota.',
    'NUMBER_OF_WORKERS':'Concurrent processing jobs; 0 stops new worker slots after active jobs finish. More workers require additional CPU, memory, scratch space and PostgreSQL connections.',
    'MUSICBRAINZ_SERVER_URL':'Primary MusicBrainz server base URL, without /ws/2.',
    'MUSICBRAINZ_SERVER_BACKUP_URL':'Optional backup endpoint for appropriate service failures, not rate-limit evasion.',
    'MUSICBRAINZ_USER_AGENT':'Application identification sent to MusicBrainz.',
    'TIMEZONE':'IANA display timezone, for example America/Boise. Database timestamps remain UTC.',
    'DISCOVERY_STABLE_SECONDS':'Wait for an unchanged raw observation before queueing audio.',
    'DISCOVERY_INTERVAL_SECONDS':'Seconds between raw scans.',
    'DISCOVERY_EXCLUDE_GLOBS':'Comma-separated case-insensitive file or directory name patterns. Hidden paths are always excluded.',
    'PROCESSING_AUTO_START':'Initial pause preference only. Later changes use Dashboard Pause/Resume.',
    'AUTOMATIC_ALBUM_COMPLETION':'Automatically queue eligible complete editions; manual publication remains available.',
    'PROVIDER_REQUEST_TIMEOUT_SECONDS':'Network request timeout for provider lookups.',
    'PROVIDER_CACHE_TTL_SECONDS':'Provider response cache lifetime in seconds; processing history is retained.',
    'PROCESSING_MAX_RETRIES':'Automatic retries after the first failed attempt; conflicts need explicit resolution.',
    'LOG_RETENTION_DAYS':'Age limit for rotated application logs, not database history.',
    'LOG_MAX_BYTES':'Maximum active log size before rotation.',
    'BACKUP_DIRECTORY_PATH':'Private non-media directory, mode 0700; signed database archives do not include audio.',
    'BACKUP_INTERVAL_HOURS':'0 disables scheduled backups.',
    'PERMANENT_RESCAN_INTERVAL_SECONDS':'0 disables periodic online reconciliation; startup/manual scans still run.',
    'STATISTICS_REFRESH_SECONDS':'Seconds after a completed statistics snapshot before the next collection starts.',
    'STATISTICS_BUSY_DELAY_SECONDS':'Minimum seconds between count queries while workers are processing. Collection checks every five seconds. Set 0 for normal pacing.',
    'COMBINE_STORAGE_ESTIMATES':'Add media, conversion scratch and backup estimates (including browser imports) together for space checks. Enable when they compete for the same free space. Separate logical budgets by default.',
    'MIN_FREE_SPACE_MIB':'Advisory minimum free-space reserve in MiB; 0 disables reserve, not ordinary write errors.',
    'REVIEW_RETENTION':'hold keeps a hidden pre-share copy; raw relies on original input remaining available.',
    'FLACCHECK_DETAILED_ANALYSIS':'Enabled uses FLACCheck max mode (exhaustive quantization analysis on every lossless candidate); disabled uses balanced mode (full artifact analysis, deeper quantization on suspects). Both retain detector evidence. A successfully validated GENUINE or INCONCLUSIVE verdict can qualify for lossless completion if the other eligibility requirements pass; unsuccessful scans and suspicious/transcoded verdicts cannot. Applies to new analyses and explicit Review → Retry analysis; existing results and resumable checkpoints are not rewritten.',
    'LOCAL_AUDIO_ANALYSIS':'Full analysis checks tempo, key and repeating accents in up to six 20-second sections. For tracks over 121 seconds with known duration, these span the beginning, middle and end. Both measurement modes use whole-track loudness and peaks. Complete compatible sets can receive album gain and peak. Beat grouping and loudness range are shown in file details only. Saving does not start analysis or change audio.',
    'MEDIA_WRITE_ENABLED':'Startup-only safety switch. Also requires a writable music mount.',
}


def settings_groups(rows):
    groups = [
        ('processing', 'Processing and workers', 'NUMBER_OF_WORKERS MAX_CONCURRENT_CONVERSIONS PROCESSING_AUTO_START PROCESSING_MAX_RETRIES AUTOMATIC_ALBUM_COMPLETION MEDIA_WRITE_ENABLED'),
        ('music', 'Music directories', 'RAW_FILES_DIRECTORY_PATH PRE_SHARE_DIRECTORY_PATH SHARE_DIRECTORY_PATH JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'),
        ('discovery', 'Discovery and reconciliation', 'DISCOVERY_STABLE_SECONDS DISCOVERY_INTERVAL_SECONDS DISCOVERY_EXCLUDE_GLOBS PERMANENT_RESCAN_INTERVAL_SECONDS'),
        ('analysis', 'Audio quality and reviews', 'FLACCHECK_DETAILED_ANALYSIS LOCAL_AUDIO_ANALYSIS REVIEW_RETENTION'),
        ('providers', 'MusicBrainz and providers', 'MUSICBRAINZ_SERVER_URL MUSICBRAINZ_SERVER_BACKUP_URL MUSICBRAINZ_USER_AGENT PROVIDER_REQUEST_TIMEOUT_SECONDS PROVIDER_CACHE_TTL_SECONDS'),
        ('storage', 'Storage and backups', 'MIN_FREE_SPACE_MIB MAX_SCRATCH_MIB COMBINE_STORAGE_ESTIMATES BACKUP_DIRECTORY_PATH BACKUP_INTERVAL_HOURS'),
        ('system', 'Time, statistics and logs', 'TIMEZONE STATISTICS_REFRESH_SECONDS STATISTICS_BUSY_DELAY_SECONDS LOG_RETENTION_DAYS LOG_MAX_BYTES'),
    ]
    for row in rows:
        label = row['name'].replace('_', ' ').capitalize()
        row['label'] = label.replace('Musicbrainz','MusicBrainz').replace('Flaccheck','FLACCheck').replace(' url',' URL').replace(' mib',' MiB').replace(' ttl',' TTL')
    remaining = {row['name']: row for row in rows}
    for key, title, names in groups:
        yield key, title, [remaining.pop(name) for name in names.split() if name in remaining]
    if remaining:
        yield 'other', 'Other settings', list(remaining.values())
