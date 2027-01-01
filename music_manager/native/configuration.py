"""Validated environment and saved overrides; never store startup secrets."""
import os
import re
from datetime import date
from threading import TIMEOUT_MAX
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from django.core.exceptions import ValidationError
from .models import Setting
from . import naming, identification_policy as identification

JOB_TYPES = {
    'raw': 'Raw processing', 'adopt': 'Library adoption',
    'metadata_update': 'Permanent metadata update', 'enrich': 'Track enrichment',
    'enrich_artist': 'Artist enrichment', 'publish': 'Album publication',
}

def default_agent():
    try:
        version = (Path(__file__).resolve().parents[2] / 'VERSION').read_text(encoding='ascii').strip()
    except OSError:
        version = 'development'
    return f'TrackSpindle/{version or "development"} (https://github.com/Bidaboh/trackspindle)'


WORKER_PROFILES = {'conservative':'Conservative', 'balanced':'Balanced', 'aggressive':'Aggressive'}

DEFAULTS = {
    **{key: spec[0] for key, spec in identification.FIELDS.items()},
    'RAW_FILES_DIRECTORY_PATH': '/music/raw',
    'PRE_SHARE_DIRECTORY_PATH': '/music/pre-share',
    'SHARE_DIRECTORY_PATH': '/music/share',
    'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH': '/music/jellyfin',
    'NUMBER_OF_WORKERS': 1,
    'ADAPTIVE_WORKERS': False,
    'ADAPTIVE_WORKER_PROFILE': 'balanced',
    'PAUSED_JOB_TYPES': '',
    'MAX_CONCURRENT_CONVERSIONS': 0,
    'MAX_SCRATCH_MIB': 0,
    'MUSICBRAINZ_SERVER_URL': 'https://musicbrainz.org',
    'MUSICBRAINZ_SERVER_BACKUP_URL': '',
    'MUSICBRAINZ_USER_AGENT': default_agent(),
    'MUSICBRAINZ_SELF_HOSTED_URL': '',
    'MUSICBRAINZ_SELF_HOSTED_RPS': 1,
    'TIMEZONE': 'UTC',
    'DISCOVERY_STABLE_SECONDS': 30,
    'DISCOVERY_INTERVAL_SECONDS': 30,
    'DISCOVERY_EXCLUDE_GLOBS': 'test-*, *.part.*, *.tmp.*, *.partial.*, *.download.*, tmp, temp, incomplete, tests, fixtures',
    'PROCESSING_AUTO_START': False,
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

PROVIDER_LIMITS = ('PROVIDER_REQUEST_TIMEOUT_SECONDS', 'PROVIDER_CACHE_TTL_SECONDS')
MB_BASES = ('MUSICBRAINZ_SERVER_URL', 'MUSICBRAINZ_SERVER_BACKUP_URL', 'MUSICBRAINZ_SELF_HOSTED_URL')
SECONDS_LIMITS = (*PROVIDER_LIMITS, 'STATISTICS_REFRESH_SECONDS')


def provider_lifetime(today):
    # Reserve calendar space for the current partial day and display in
    # the configured local time zone.
    return ((date.max-today).days-2)*86400


# Preserve room for both subtraction from now and addition to the most
# recent attempt, including time zone conversion near a calendar boundary.
def interval_maxima():
    today = date.today()
    return {
        'BACKUP_INTERVAL_HOURS': (min((today-date.min).days, (date.max-today).days)-1)*24,
        'LOG_RETENTION_DAYS': (today-date.min).days-1,
        'DISCOVERY_INTERVAL_SECONDS': min(int(TIMEOUT_MAX), 2147483647),
        # Socket polling uses signed milliseconds.
        'PROVIDER_REQUEST_TIMEOUT_SECONDS': min(int(TIMEOUT_MAX), 2147483647 // 1000),
        'PROVIDER_CACHE_TTL_SECONDS': provider_lifetime(today),
        'STATISTICS_REFRESH_SECONDS': provider_lifetime(today),
    }


LIMIT_WARNINGS = {
    'NUMBER_OF_WORKERS': 'invalid_worker_limit',
    'BACKUP_INTERVAL_HOURS': 'invalid_backup_interval',
    'LOG_RETENTION_DAYS': 'invalid_log_retention',
    'DISCOVERY_INTERVAL_SECONDS': 'invalid_discovery_interval',
    'PROVIDER_REQUEST_TIMEOUT_SECONDS': 'invalid_provider_timeout',
    'PROVIDER_CACHE_TTL_SECONDS': 'invalid_provider_lifetime',
    'STATISTICS_REFRESH_SECONDS': 'invalid_statistics_interval',
    'MUSICBRAINZ_SERVER_URL': 'invalid_primary_url',
    'MUSICBRAINZ_SERVER_BACKUP_URL': 'invalid_backup_url',
    'MUSICBRAINZ_SELF_HOSTED_URL': 'invalid_mirror_url',
    'MUSICBRAINZ_USER_AGENT': 'invalid_user_agent',
}


def musicbrainz_base(value):
    """Accept only bases that urllib can join and send as an ASCII request."""
    try:
        if (not value.isascii() or any(c.isspace() or not c.isprintable() for c in value)
                or any(c in value for c in '\\?#@')):
            raise ValueError()
        url = urlsplit(value)
        # Accessing port also rejects non-decimal and out-of-range values.
        host = url.hostname
        if (url.scheme not in ('http', 'https') or not host or url.port == 0
                or url.netloc.endswith(':') or '%' in host):
            raise ValueError()
        if ':' in host:
            from ipaddress import IPv6Address
            IPv6Address(host)
            if not re.fullmatch(r'\[[0-9a-fA-F:.]+\](?::[0-9]+)?', url.netloc):
                raise ValueError()
        elif (len(host.rstrip('.')) > 253 or '[' in url.netloc
              or not all(re.fullmatch(r'[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?', part)
                         for part in host.removesuffix('.').split('.'))):
            raise ValueError()
        if not re.fullmatch(r"(?:[A-Za-z0-9/._~!$&'()*+,;=:-]|%[A-Fa-f0-9]{2})*", url.path):
            raise ValueError()
    except ValueError:
        raise ValidationError('Enter an HTTP or HTTPS base URL with a valid host, optional port '
                              'from 1 to 65535 and an encoded path. Omit spaces, credentials, '
                              'query strings and fragments.') from None
    return value.rstrip('/')


def validate(name, value):
    default = DEFAULTS[name]
    try:
        if name == 'ADAPTIVE_WORKER_PROFILE':
            if value not in WORKER_PROFILES:
                raise ValidationError('Choose Conservative, Balanced or Aggressive.')
            return value
        if name in identification.RANGES:
            low, high = identification.RANGES[name]
            if not low <= int(value) <= high:
                raise ValidationError(f'Enter a whole number from {low} to {high}.')
            return int(value)
        if name in identification.CHOICES:
            if value not in identification.CHOICES[name]:
                raise ValueError()
            return value
        if name in naming.KEYS.values():return naming.validate(value)
        if isinstance(default, bool):
            if str(value).lower() not in ('true', 'false'):
                raise ValueError()
            return str(value).lower() == 'true'
        if name == 'MUSICBRAINZ_SELF_HOSTED_RPS':
            if not str(value).isdecimal() or not 1 <= int(value) <= 20:
                raise ValidationError('Enter a whole number from 1 to 20.')
            return int(value)
        if name == 'NUMBER_OF_WORKERS' and not 0 <= int(value) <= 2147483647:
            raise ValidationError('Choose a nonnegative worker count within the supported integer range.')
        if isinstance(default, int):
            if (name in SECONDS_LIMITS or name=='LOG_RETENTION_DAYS') and (
                    type(value) not in (str, int) or not str(value).strip().isdecimal()):
                raise ValidationError(f'Enter a whole number from 1 to {interval_maxima()[name]}.')
            result = int(value)
            minimum = 0 if name in ('DISCOVERY_STABLE_SECONDS', 'PROCESSING_MAX_RETRIES', 'NUMBER_OF_WORKERS','MAX_CONCURRENT_CONVERSIONS','MAX_SCRATCH_MIB','BACKUP_INTERVAL_HOURS','PERMANENT_RESCAN_INTERVAL_SECONDS','STATISTICS_BUSY_DELAY_SECONDS','MIN_FREE_SPACE_MIB') else 1
            if name in LIMIT_WARNINGS and name != 'NUMBER_OF_WORKERS':
                maximum = interval_maxima()[name]
                if not minimum <= result <= maximum:
                    raise ValidationError(f'Enter a whole number from {minimum} to {maximum}.')
            if result < minimum:
                raise ValueError()
            return result
        if name in MB_BASES or name == 'MUSICBRAINZ_USER_AGENT':
            if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValidationError('Use a single line with no control characters.')
        value = str(value).strip()
        if name in set(ROLES.values()) | {'BACKUP_DIRECTORY_PATH'}:
            path = Path(value)
            if not path.is_absolute() or '..' in path.parts or path == Path('/'):
                raise ValueError()
            return str(path)
        if name in MB_BASES:
            if not value and name != 'MUSICBRAINZ_SERVER_URL':
                return ''
            value = musicbrainz_base(value)
            if name == 'MUSICBRAINZ_SELF_HOSTED_URL':
                from .musicbrainz_policy import eligible
                if not eligible(value):
                    raise ValidationError('Use a private network address or local server name that you control.')
            return value
        if name == 'TIMEZONE':
            ZoneInfo(value)
        if name == 'LOCAL_AUDIO_ANALYSIS':
            from .metadata_policy import ANALYSIS_MODES
            if value not in ANALYSIS_MODES:
                raise ValueError()
        if name == 'PAUSED_JOB_TYPES':
            kinds = {v.strip() for v in value.split(',') if v.strip()}
            if not kinds.issubset(JOB_TYPES):
                raise ValueError()
            return ','.join(k for k in JOB_TYPES if k in kinds)
        if name == 'REVIEW_RETENTION' and value not in ('hold', 'raw'):
            raise ValueError()
        if name == 'MUSICBRAINZ_USER_AGENT':
            if not value or not value.isprintable() or any(ord(c) > 255 for c in value):
                raise ValidationError('Enter a nonempty User-Agent using printable Latin-1 characters.')
        return value
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ValidationError(f'Invalid value for {name}') from None

def effective():
    saved = dict(Setting.objects.filter(name__in=DEFAULTS).values_list('name', 'value'))
    return resolve(saved, tolerate_invalid_limits=True)


def resolve(saved, *, tolerate_invalid_limits=False):
    values = {}
    for k, default in DEFAULTS.items():
        try:
            values[k] = validate(k, saved.get(k, os.environ.get(k, default)))
        except ValidationError:
            if not tolerate_invalid_limits or k not in LIMIT_WARNINGS:
                raise
            # Keep the UI reachable for correcting a historical override.
            if k in MB_BASES:
                # Never silently replace a private mirror with a public endpoint.
                values[k] = ''
            else:
                values[k] = 0 if k in ('NUMBER_OF_WORKERS', 'BACKUP_INTERVAL_HOURS') else default
            values[LIMIT_WARNINGS[k]] = True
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
    **{key: spec[2] for key, spec in identification.FIELDS.items()},
    'RAW_FILES_DIRECTORY_PATH':'Incoming transient audio. Music Manager never automatically deletes raw files.',
    'PRE_SHARE_DIRECTORY_PATH':'Eligible lossless tracks (validated GENUINE or INCONCLUSIVE) and optional hidden review holds.',
    'SHARE_DIRECTORY_PATH':'Six publication profile directories. Changing this setting never moves existing media.',
    'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH':'Permanent playback audio and album artwork.',
    'MAX_CONCURRENT_CONVERSIONS':'Maximum simultaneous track builds across albums, including verification. 0 uses the worker limit. Up to four tracks per album can run together. CPU, memory and storage pressure can reduce concurrency. Running builds finish normally.',
    'MAX_SCRATCH_MIB':'Maximum combined estimated scratch space in MiB for publication builds and temporary lossless scans. 0 disables this extra limit. If one track exceeds this limit, raise it before retrying. An initial adoption failure holds raw processing until retried or deferred. This is an estimate, not a filesystem quota.',
    'NUMBER_OF_WORKERS':'Concurrent processing jobs (maximum in adaptive mode); 0 stops new worker slots after active jobs finish. More workers require additional CPU, memory, scratch space and PostgreSQL connections.',
    'ADAPTIVE_WORKERS':'Check ready work and resource pressure about every five seconds. Active jobs drain after reductions. Zero keeps workers off.',
    'ADAPTIVE_WORKER_PROFILE':'Conservative adds one slot per step. Balanced adds up to four. Aggressive adds up to eight. All respect the worker limit and pause controls. Manual mode ignores this setting.',
    'PAUSED_JOB_TYPES':'Comma-separated paused kinds. Running work finishes; initial adoption remains a prerequisite. Change using Worker Manager or this setting.',
    'MUSICBRAINZ_SERVER_URL':'Primary MusicBrainz server base URL, without /ws/2.',
    'MUSICBRAINZ_SERVER_BACKUP_URL':'Optional backup endpoint for appropriate service failures, not rate-limit evasion.',
    'MUSICBRAINZ_USER_AGENT':'Application identification sent to MusicBrainz. Clear old overrides and environment values to use the installed TrackSpindle version.',
    'MUSICBRAINZ_SELF_HOSTED_URL':'Optional. Copy the exact primary or backup base URL of your own MusicBrainz mirror. Use a private IP, single-label host, .lan, .local, .internal or .home.arpa name. Never select a proxy to the public service. All other servers keep at least 1.1 seconds between reservations. Use final URLs without redirects.',
    'MUSICBRAINZ_SELF_HOSTED_RPS':'Whole requests per second (1–20) shared by workers on the selected mirror. Start low and increase only within its capacity. Cooldowns still apply.',
    'TIMEZONE':'IANA display timezone, for example America/Boise. Database timestamps remain UTC.',
    'DISCOVERY_STABLE_SECONDS':'Wait for an unchanged raw observation before queueing audio.',
    'DISCOVERY_INTERVAL_SECONDS':'Seconds between raw scans.',
    'DISCOVERY_EXCLUDE_GLOBS':'Comma-separated case-insensitive file or directory name patterns. Hidden paths are always excluded.',
    'PROCESSING_AUTO_START':'Compatibility setting. Fresh installations wait for explicit first start regardless of this value. Existing installations keep their saved state.',
    'AUTOMATIC_ALBUM_COMPLETION':'Automatically queue eligible complete editions; manual publication remains available.',
    'PROVIDER_REQUEST_TIMEOUT_SECONDS':'Network request timeout in whole seconds for provider lookups.',
    'PROVIDER_CACHE_TTL_SECONDS':'Provider response cache lifetime in whole seconds. Processing history is retained.',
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
    from .settings_sections import SECTIONS
    groups = [(key, title, ' '.join(names for _, _, names in specs))
              for key, (title, specs) in SECTIONS.items()]
    for row in rows:
        label = row['name'].replace('_', ' ').capitalize()
        row['label'] = label.replace('Musicbrainz','MusicBrainz').replace('Flaccheck','FLACCheck').replace(' url',' URL').replace(' mib',' MiB').replace(' ttl',' TTL')
        if row['name'] in identification.FIELDS:
            row['label'] = identification.FIELDS[row['name']][1]
    remaining = {row['name']: row for row in rows}
    for key, title, names in groups:
        yield key, title, [remaining.pop(name) for name in names.split() if name in remaining]
    if remaining:
        yield 'other', 'Other settings', list(remaining.values())
