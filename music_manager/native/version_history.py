"""Public-safe About notes, available without contacting a release service.

Keep published releases newest first. Record the actual UTC publication
instant and exact tag. Move shipped development notes into a release only
after publication, and omit the development entry when there are no changes.
"""
from datetime import datetime, timezone

PROJECT = 'https://github.com/Bidaboh/trackspindle'

RELEASES = (
    {
        'key': '0.1.0-alpha.6',
        'revision': '9266260e694aab5285c5dd6c8ec6bdda31f33a6ae1eb06482bd7f554053f18bc',
        'title': 'TrackSpindle 0.1.0-alpha.6',
        'stage': 'Prerelease',
        'published': datetime(2026, 12, 30, 8, 5, 29, tzinfo=timezone.utc),
        'changes': (('Updated components', 'Processing, Library, Administration.'), ('Identification engine', 'Engine 71. Inspect ambiguous placements before approval.')),
    },
    {
        'key': '0.1.0-alpha.5',
        'revision': '4347f70e19302f9bed372237641d7d886853785507678faa7be9a9e8f4c9e7b9',
        'title': 'TrackSpindle 0.1.0-alpha.5',
        'stage': 'Prerelease',
        'published': datetime(2026, 12, 30, 5, 20, 39, tzinfo=timezone.utc),
        'changes': (('Publication', 'Preserve work in progress and review destination conflicts before retrying an interrupted operation.'), ('Processing', 'Use saved pause and job revisions. Inspect worker limits, current provider evidence and retry activity.'), ('Reviews', 'Recheck placement choices and tracklists against the current catalog. Earlier previews may need to be opened again.'), ('Live updates', 'Reopen existing tabs after upgrading. Keep edits while reviewing new information.'), ('Diagnostics', 'Review the selected cases, local date filters and privacy options. ZIP exports use manifest version 2.'), ('Upgrading', 'Pause and drain work, finish maintenance and retain the previous image, configuration, keys and database and media backups. Startup advances alpha.4 databases from 0046 through 0054. Allow time and space for indexes. Check the applied migration and saved pause before resuming.'), ('Updated components', 'Processing, Identification, Reviews, Library, Administration.'), ('Performance', 'Inspect raw processing time by stage and reuse verified measurements for identical inputs. Each new analysis retains its own scanner verdict.'), ('Identification engine', 'Engine 71. Inspect ambiguous placements before approval.'), ('Configuration', 'Compare the changed environment or Compose examples with your installation. Preserve private values and mounts.')),
    },
    {
        'key': '0.1.0-alpha.4',
        'revision': '3d79c2a9287189c4ff103f91aa0dc2c0a528fbec376440e8007fe0b7ae8e4984',
        'title': 'Identification and live updates',
        'stage': 'Prerelease',
        'published': datetime(2026, 12, 29, 2, 7, 51, tzinfo=timezone.utc),
        'changes': (
            ('Identification', 'Compare recordings, editions and track positions separately. Reuse current release evidence during extended searches.'),
            ('Reconsideration', 'Preview earlier cases with limited search results before scheduling artist release searches.'),
            ('Live updates', 'Follow queue and review counts without reloading the entire page.'),
            ('Upgrading', 'Pause and drain processing, save a database recovery point and allow startup to apply migrations through 0046.'),
            ('Reviews', 'Keep candidate comparisons visible when MusicBrainz identifiers disagree.'),
            ('Diagnostics', 'Report server errors using route patterns and code locations. Omit request URLs and headers from access logs.'),
        ),
    },
    {
        'key': '0.1.0-alpha.3',
        'revision': 'a79fe0478c53680be5d9797175ac5fb5d3da27519f9b55f1752dff9774ce23de',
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
        'revision': '1bcb67f264340f0b48fd858957574e16fcfa31b0749d78bb78982954fe6ee843',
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
        'revision': '59798848aaaac4e091476e601586368cb5fac441986a60596ce353ecdb884f85',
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

DEVELOPMENT = {'key': 'development',
 'candidate': '0.1.0-alpha.7',
 'title': 'TrackSpindle 0.1.0-alpha.7',
 'stage': 'Candidate',
 'published': None,
 'changes': (('Review',
              'Use Best Match for supported placements or send an accepted track back to review.'),
             ('Discovery',
              'Compare shared fingerprints and dated remasters, prioritize likely editions and see '
              'unfinished searches.'),
             ('Diagnostics',
              'Inspect provider health, search effort and failed registration checks in the '
              'diagnostic export.'),
             ('Albums', 'Reconcile compatible editions and reuse eligible publication work.'),
             ('Updated components',
              'Processing, Identification, Reviews, Library, Administration.'),
             ('Identification engine', 'Engine 83. Inspect ambiguous placements before approval.'),
             ('Configuration',
              'Compare the changed environment or Compose examples with your installation. '
              'Preserve private values and mounts.'))}


def history(selected, installed, revision=''):
    entries = ((DEVELOPMENT,) if DEVELOPMENT else ()) + RELEASES
    # A source version can remain unchanged for many development commits.
    published = next((item for item in RELEASES if revision and
                      item['key'] == installed and item.get('revision') == revision), None)
    default = entries.index(published) if published else 0
    index = next((i for i, item in enumerate(entries) if item['key'] == selected), default)
    entry = entries[index] if entries else None
    return {
        'project': PROJECT,
        'installed_release': published,
        'channel': published['stage'] if published else 'Development · release identity unconfirmed',
        'versions': entries,
        'entry': entry,
        'unknown_version': bool(selected and (not entry or entry['key'] != selected)),
        'newer': entries[index - 1] if index else None,
        'older': entries[index + 1] if index + 1 < len(entries) else None,
    }
