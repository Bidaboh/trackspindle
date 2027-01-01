# TrackSpindle 0.1.0-alpha.2

**Published Linux amd64 prerelease.** See the [upgrade plan](UPGRADING.md) before changing an existing installation.

## Changes since alpha.1

- **Identification.** Inspect recording, edition and position evidence, section comparisons, disc clues and album assignments. Strong country-only equivalents prefer the most precise compatible date. A missing year no longer blocks otherwise eligible retention or publication. [Follow example files](FILE_IDENTIFICATION.md).
- **Reviews.** Compare placements, move between reviews, inspect new evidence and preview reconsideration. Check suggested positions before group approval or create a local edition. Quality and identity decisions remain separate.
- **Processing.** Track activity in Dashboard and Worker Manager. Optionally scale workers within a ceiling, inspect pressure and retry eligible queue selections. Public MusicBrainz pacing is shared across workers. Direct private mirrors require explicit opt-in for faster requests.
- **Library.** Compare catalog evidence, recording links and publication profiles. Inspect statistics, backup sizes, recovery guidance and version history. Review naming changes before applying them.
- **Interface.** Browser-guided first setup, grouped settings, accessible keyboard controls, responsive comparison screens, selectable tables and live status with hold controls.

## What to expect

Fresh installations wait for an owner and explicit first start. Existing accounts and saved settings are retained. PostgreSQL startup migrations may take longer on large libraries. Folder names already in use are not automatically rewritten. New statistics cover recorded evidence and do not reconstruct every past decision.

See the [published alpha.2 release](https://github.com/Bidaboh/trackspindle/releases/tag/0.1.0-alpha.2) for its image manifest and matching source. This prerelease carries no performance guarantee.
