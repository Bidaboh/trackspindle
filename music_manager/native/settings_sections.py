"""Presentation metadata only. Configuration validation stays in configuration.py."""
from . import identification_policy, naming, naming_examples

# Stable fragments are shared by the sidebar, mobile selects and search.
SECTIONS = {
    'processing': ('Processing & workers', [
        ('general', 'General', 'PROCESSING_AUTO_START AUTOMATIC_ALBUM_COMPLETION'),
        ('worker-limits', 'Worker management', 'NUMBER_OF_WORKERS ADAPTIVE_WORKERS ADAPTIVE_WORKER_PROFILE MAX_CONCURRENT_CONVERSIONS'),
        ('scheduling', 'Job scheduling', 'PAUSED_JOB_TYPES PROCESSING_MAX_RETRIES'),
        ('permissions', 'Media permissions', 'MEDIA_WRITE_ENABLED')]),
    'music': ('Music directories', [
        ('roots', 'Directory overview', ''),
        ('incoming', 'Incoming music', 'RAW_FILES_DIRECTORY_PATH'),
        ('permanent-roots', 'Permanent storage', 'PRE_SHARE_DIRECTORY_PATH SHARE_DIRECTORY_PATH'),
        ('playback-root', 'Jellyfin playback', 'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH')]),
    'discovery': ('Discovery & reconciliation', [
        ('scanning', 'Automatic discovery', 'DISCOVERY_INTERVAL_SECONDS DISCOVERY_STABLE_SECONDS'),
        ('exclusions', 'Exclusions', 'DISCOVERY_EXCLUDE_GLOBS'),
        ('rescan', 'Permanent library rescan', 'PERMANENT_RESCAN_INTERVAL_SECONDS')]),
    'identification': ('Music identification', [
        ('profiles', 'General & profiles', 'IDENTIFY_PROFILE IDENTIFY_DURATION_MS'),
        ('catalog-matching', 'Local catalog', 'IDENTIFY_CATALOG IDENTIFY_EXACT_BYTES IDENTIFY_EXACT_PCM'),
        ('filename', 'Filename & folder', 'IDENTIFY_FILENAME_HINTS IDENTIFY_FILENAME_REVIEW'),
        ('acoustic', 'Acoustic matching', 'IDENTIFY_LOCAL_ACOUSTIC IDENTIFY_LOCAL_SIMILARITY IDENTIFY_SECTIONS'),
        ('online-identification', 'MusicBrainz & AcoustID', 'IDENTIFY_MUSICBRAINZ IDENTIFY_ACOUSTID IDENTIFY_ACOUSTID_MIN'),
        ('sidecars', 'Disc & sidecar files', 'IDENTIFY_SIDECARS'),
        ('album-matching', 'Album identification', 'IDENTIFY_SEARCH_EFFORT IDENTIFY_SECOND_PASS'),
        ('monitoring', 'Evidence monitoring', 'IDENTIFY_WATCH IDENTIFY_WATCH_PROVIDER IDENTIFY_WATCH_ALBUM IDENTIFY_WATCH_RULES IDENTIFY_WATCH_RETRY'),
        ('custom-profile', 'Custom profile', 'IDENTIFY_REQUIRE_RECORDING IDENTIFY_REQUIRE_EDITION IDENTIFY_REQUIRE_POSITION IDENTIFY_CORROBORATION IDENTIFY_COVERAGE IDENTIFY_MARGIN IDENTIFY_GROUP_MS')]),
    'review-actions': ('Reviews & automation', [
        ('identity-reviews', 'Identification reviews', 'IDENTITY_REVIEW_ACTION'),
        ('quality-reviews', 'Quality reviews', 'QUALITY_REVIEW_ACTION QUALITY_SUSPICIOUS_ACTION QUALITY_TRANSCODED_ACTION QUALITY_TECHNICAL_ACTION'),
        ('holds', 'Review retention', 'REVIEW_RETENTION')]),
    'analysis': ('Audio analysis & quality', [
        ('lossless', 'Lossless analysis', 'FLACCHECK_DETAILED_ANALYSIS'),
        ('measurements', 'Local measurements', 'LOCAL_AUDIO_ANALYSIS'),
        ('eligibility', 'Quality eligibility', '')]),
    'providers': ('Providers', [
        ('musicbrainz', 'MusicBrainz', 'MUSICBRAINZ_SERVER_URL MUSICBRAINZ_SERVER_BACKUP_URL MUSICBRAINZ_SELF_HOSTED_URL MUSICBRAINZ_SELF_HOSTED_RPS MUSICBRAINZ_USER_AGENT'),
        ('requests', 'Request management', 'PROVIDER_REQUEST_TIMEOUT_SECONDS PROVIDER_CACHE_TTL_SECONDS')]),
    'naming': ('Directory & file naming', [('layouts', 'Compare layouts', '')]),
    'outputs': ('Metadata & artwork', [('policy-overview', 'Compare policies', '')]),
    'storage': ('Storage & backups', [
        ('space', 'Space protection', 'MIN_FREE_SPACE_MIB MAX_SCRATCH_MIB'),
        ('estimates', 'Storage estimates', 'COMBINE_STORAGE_ESTIMATES'),
        ('backups', 'Database backups', 'BACKUP_DIRECTORY_PATH BACKUP_INTERVAL_HOURS')]),
    'system': ('System', [
        ('time', 'Time zone', 'TIMEZONE'),
        ('statistics-refresh', 'Statistics refresh', 'STATISTICS_REFRESH_SECONDS STATISTICS_BUSY_DELAY_SECONDS'),
        ('logging', 'Log rotation', 'LOG_RETENTION_DAYS LOG_MAX_BYTES'),
        ('installation', 'Installation', '')]),
    'appearance-worker': ('Browser preferences', [
        ('motion', 'Appearance & motion', ''), ('access', 'Accessibility', ''),
        ('keyboard', 'Keyboard navigation', ''), ('reset-browser', 'Reset preferences', '')]),
}

LABELS = {
    'MUSICBRAINZ_SELF_HOSTED_URL': 'Self-hosted MusicBrainz URL for custom pacing',
    'MUSICBRAINZ_SELF_HOSTED_RPS': 'Self-hosted requests per second',
    'RAW_FILES_DIRECTORY_PATH': 'Raw incoming directory',
    'PRE_SHARE_DIRECTORY_PATH': 'Pre-share directory',
    'SHARE_DIRECTORY_PATH': 'Share directory',
    'JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH': 'Jellyfin music directory',
    'PROCESSING_AUTO_START': 'Start processing automatically',
    'AUTOMATIC_ALBUM_COMPLETION': 'Publish complete eligible albums automatically',
    'MEDIA_WRITE_ENABLED': 'Allow media writes',
    'NUMBER_OF_WORKERS': 'Worker limit',
    'ADAPTIVE_WORKERS': 'Adjust workers automatically',
    'ADAPTIVE_WORKER_PROFILE': 'Adaptive scaling speed',
    'MAX_CONCURRENT_CONVERSIONS': 'Simultaneous conversions',
    'PROCESSING_MAX_RETRIES': 'Maximum retries after failure',
    'DISCOVERY_EXCLUDE_GLOBS': 'File and folder exclusion patterns',
    'DISCOVERY_STABLE_SECONDS': 'Wait for stable files (seconds)',
    'DISCOVERY_INTERVAL_SECONDS': 'Time between scans (seconds)',
    'PERMANENT_RESCAN_INTERVAL_SECONDS': 'Rescan interval (seconds)',
    'PROVIDER_CACHE_TTL_SECONDS': 'Keep provider responses (seconds)',
    'PROVIDER_REQUEST_TIMEOUT_SECONDS': 'Request timeout (seconds)',
    'BACKUP_INTERVAL_HOURS': 'Scheduled backup interval (hours)',
    'LOG_MAX_BYTES': 'Rotate logs at this size (bytes)',
    'MIN_FREE_SPACE_MIB': 'Free space reserve (MiB)',
    'MAX_SCRATCH_MIB': 'Temporary space limit (MiB)',
}

ALIASES = {
    'musicbrainz': 'rate limit throttle speed mirror pacing rps',
    'worker-limits': 'cpu threads parallel concurrency processor',
    'acoustic': 'fingerprints chromaprint fpcalc',
    'online-identification': 'fingerprints api keys',
    'providers': 'api keys tokens credentials authorization',
    'outputs': 'album cover art embedded image pictures tags preservation size dimensions',
    'rescan': 'rescan reconciliation missing moved',
    'exclusions': 'ignore skip wildcard glob filter',
    'holds': 'hidden raw files retention',
    'motion': 'theme dark light animation layout density',
    'space': 'disk capacity temporary scratch',
}


def organize(groups, roles, outputs, credentials, values):
    client_missing = any(c['id'] == 'acoustid' and c['state'] not in ('Saved', 'Environment')
                         for c in credentials)
    pending = {row['name']: row for _, _, rows in groups for row in rows}
    result = []
    for key, (title, specs) in SECTIONS.items():
        parts = []
        for slug, label, names in specs:
            rows = [pending.pop(name) for name in names.split() if name in pending]
            for row in rows:
                name = row['name']
                row['label'] = LABELS.get(name, row['label'])
                dependency = None
                if name == 'ADAPTIVE_WORKER_PROFILE' and not values['ADAPTIVE_WORKERS']:
                    dependency = ('ADAPTIVE_WORKERS', 'Enable adaptive workers to use this profile.')
                elif name == 'MUSICBRAINZ_SELF_HOSTED_RPS' and (
                        not values['MUSICBRAINZ_SELF_HOSTED_URL'] or values['MUSICBRAINZ_SELF_HOSTED_URL']
                        not in (values['MUSICBRAINZ_SERVER_URL'], values['MUSICBRAINZ_SERVER_BACKUP_URL'])):
                    dependency = ('MUSICBRAINZ_SELF_HOSTED_URL', 'Select a matching self-hosted server first.')
                elif slug == 'custom-profile' and values['IDENTIFY_PROFILE'] != 'custom':
                    dependency = ('IDENTIFY_PROFILE', 'Choose Custom to use these limits.')
                elif slug == 'monitoring' and name != 'IDENTIFY_WATCH' and not values['IDENTIFY_WATCH']:
                    dependency = ('IDENTIFY_WATCH', 'Enable evidence monitoring first.')
                elif name in ('IDENTIFY_LOCAL_SIMILARITY', 'IDENTIFY_SECTIONS') and not values['IDENTIFY_LOCAL_ACOUSTIC']:
                    dependency = ('IDENTIFY_LOCAL_ACOUSTIC', 'Enable local acoustic matching first.')
                elif name == 'IDENTIFY_ACOUSTID' and client_missing:
                    row['credential_missing'] = True
                elif name == 'IDENTIFY_ACOUSTID_MIN' and not values['IDENTIFY_ACOUSTID']:
                    dependency = ('IDENTIFY_ACOUSTID', 'Enable AcoustID lookup first.')
                elif name == 'IDENTIFY_FILENAME_REVIEW' and not values['IDENTIFY_FILENAME_HINTS']:
                    dependency = ('IDENTIFY_FILENAME_HINTS', 'Enable filename hints first.')
                elif name.startswith('QUALITY_') and values['IDENTIFY_PROFILE'] == 'review':
                    dependency = ('IDENTIFY_PROFILE', 'Review everything requires human quality decisions.')
                row['dependency'] = dependency
            parts.append(dict(id=slug, label=label, rows=rows, aliases=ALIASES.get(slug, '')))
        if key == 'providers' and credentials:
            parts.append(dict(id='credentials', label='Credential status'))
            parts.extend(dict(id='keys-' + c['id'], label=c['label'], credential=c) for c in credentials)
        if key == 'naming':
            for role in roles:
                rule = values[role['name']]
                role['example'] = naming_examples.example(role['role'], rule, naming_examples.DEFAULT_PROFILE,
                                                         naming_examples.SAMPLES[0], values)
                role['changed'] = rule != naming.LEGACY
                parts.append(dict(id='layout-' + role['role'], label=role['role'].capitalize(), role=role))
        if key == 'outputs':
            parts.extend(dict(id='output-' + o['name'], label=o['label'], output=o) for o in outputs)
        result.append(dict(id=key, title=title, parts=parts, aliases=ALIASES.get(key, '')))
    if pending:
        result.append(dict(id='other', title='Other settings',
                           parts=[dict(id='additional', label='Additional settings', rows=list(pending.values()))]))
    return dict(categories=result, limits=identification_policy.limits(values), values=values)

