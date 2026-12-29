"""Public-safe About notes, available without contacting a release service.

Keep published releases newest first. Record the actual UTC publication
instant and exact tag. Move shipped development notes into a release only
after publication, and omit the development entry when there are no changes.
"""
from datetime import datetime, timezone

PROJECT = 'https://github.com/Bidaboh/trackspindle'

RELEASES = (
    {
        'key': '0.1.0-alpha.3',
        'title': 'Recording and edition comparisons',
        'stage': 'Prerelease',
        'published': datetime(2026, 12, 23, 9, 27, 31, tzinfo=timezone.utc),
        'changes': (
            ('Identification', 'Recognize certain soundtrack and tutorial naming differences when independent evidence confirms the placement.'),
            ('Album positions', 'Inspect numbering shifts and conflicting versions before choosing a placement. Search for other editions by recording.'),
            ('Reviews', 'Filter by reason, request counts and preview reconsideration. Compare missing evidence and edition conflicts in a wider layout.'),
            ('Playback', 'Distinguish equal measured lossy properties from upgrades and exact duplicates.'),
            ('Upgrading', 'Keep the alpha.2 schema and settings. Existing pending reviews retain their evidence.'),
        ),
    },
    {
        'key': '0.1.0-alpha.2',
        'title': 'Identification and library management',
        'stage': 'Prerelease',
        'published': datetime(2026, 12, 23, 5, 9, 6, tzinfo=timezone.utc),
        'changes': (
            ('Identification', 'Compare recording, edition and position evidence. Inspect album assignments, reconsider pending identities and choose a matching profile. Equivalent country variants favor the most precise compatible date.'),
            ('Metadata', 'Retain and publish eligible undated editions without inventing dates. Correct the release date independently.'),
            ('Providers', 'Share MusicBrainz pacing across workers and configure a separate limit for a direct private mirror.'),
            ('Workers', 'Choose an adaptive speed and monitor demand, resource pressure and reasons for holding the current worker count.'),
            ('Upgrading', 'Pause and drain before updating. Keep a pre-upgrade database backup, keys and the old image. Startup applies migrations through 0040.'),
            ('Processing', 'Inspect active work from the redesigned Dashboard and Worker Manager. Select eligible jobs for reviewed retries in Queue.'),
            ('Reviews', 'Move between reviews, approve and open the next file, compare candidates and filter metadata differences in both review layouts.'),
            ('Manual identification', 'Choose a local draft, inspect disc positions, compare existing tracks and review source tag differences before approving a single placement.'),
            ('First-time setup', 'Create the first superuser in a browser with the private code from app container logs or the configuration folder. Review timezone, workers and paths before explicitly starting discovery and processing.'),
            ('Directory naming', 'Compare all three destinations, build Custom folders with tokens or starters, and review the exact layout or fallback before saving. Existing music stays in place.'),
            ('Catalog metadata', 'Compare field values, inspect recorded decisions and review protection and output rights before saving. Apply to eligible managed copies separately.'),
            ('Recording links', 'Compare saved MusicBrainz evidence, inspect every affected placement and review recording associations with a searchable decision timeline.'),
            ('Local editions', 'Find album groups and recordings, map open positions and review draft imports and full tracklists before saving.'),
            ('Group Approval', 'Compare files for a MusicBrainz release, explore suggested positions and preview explicit choices before approval.'),
            ('Database', 'Browse backup archives, review restore requirements and compare recent backup sizes.'),
            ('System', 'Inspect storage warnings, provider delays, file conflicts and cleanup results in focused sections.'),
            ('Settings', 'Find settings by source and review changes to overrides and output policies before confirming.'),
            ('About', 'Browse version history, find support channels and search software credits.'),
            ('Accounts', 'Filter local accounts by username, role and sign-in access. Review the named account and access change before confirming.'),
        ),
    },
    {
        'key': '0.1.0-alpha.1',
        'title': 'First public alpha',
        'stage': 'Prerelease',
        'published': datetime(2026, 12, 19, 0, 46, 59, tzinfo=timezone.utc),
        'changes': (
            ('Library', 'Discover incoming music and inventory existing permanent files without moving them.'),
            ('Identification', 'Compare provider evidence, listen to tracks and resolve uncertain matches manually.'),
            ('Publication', 'Keep eligible lossless sources and prepare Jellyfin, AIFF, FLAC and MP3 outputs.'),
            ('Operations', 'Follow worker progress, manage PostgreSQL backups and reconcile the library.'),
            ('Distribution', 'Install the Linux amd64 container with a separate PostgreSQL service. Source and notice archives accompany the release.'),
        ),
    },
)

DEVELOPMENT = {
    'key': '0.1.0-alpha.4',
    'title': '0.1.0-alpha.4 · Identification and live updates',
    'stage': 'Development',
    'published': None,
    'changes': (
        ('Identification', 'Compare recordings, editions and track positions separately. Reuse current release evidence during extended searches.'),
        ('Reconsideration', 'Preview earlier cases with limited search results before scheduling artist release searches.'),
        ('Live updates', 'Follow queue and review counts without reloading the entire page.'),
        ('Upgrading', 'Pause and drain processing, save a database recovery point and allow startup to apply migrations through 0046.'),
        ('Reviews', 'Keep candidate comparisons visible when MusicBrainz identifiers disagree.'),
        ('Diagnostics', 'Report server errors using route patterns and code locations. Omit request URLs and headers from access logs.'),
    ),
}


def history(selected, installed):
    entries = ((DEVELOPMENT,) if DEVELOPMENT else ()) + RELEASES
    # Prefer the installed label, then the latest bundled public release.
    latest = entries.index(RELEASES[0]) if RELEASES else 0
    if selected == 'development' and DEVELOPMENT:
        selected = DEVELOPMENT['key']
    default = next((i for i, item in enumerate(entries) if item['key'] == installed), latest)
    index = next((i for i, item in enumerate(entries) if item['key'] == selected), default)
    entry = entries[index] if entries else None
    return {
        'project': PROJECT,
        'versions': entries,
        'entry': entry,
        'unknown_version': bool(selected and (not entry or entry['key'] != selected)),
        'newer': entries[index - 1] if index else None,
        'older': entries[index + 1] if index + 1 < len(entries) else None,
    }
