<p align="center"><img src="music_manager/static/brand/trackspindle.svg" width="112" alt="TrackSpindle icon"></p>

# TrackSpindle

**Your music library, thoughtfully organized.** Self-hosted audio discovery, identity matching, quality assessment, review, library adoption and album preparation. Built for local music collections, not music downloads or streaming.

[Installation](docs/INSTALL.md) · [How files are identified](docs/FILE_IDENTIFICATION.md) · [Alpha.7 changes](docs/ALPHA-7.md) · [Alpha.6 changes](docs/ALPHA-6.md) · [Alpha.5 changes](docs/ALPHA-5.md) · [Alpha.4 changes](docs/ALPHA-4.md) · [Alpha.3 changes](docs/ALPHA-3.md) · [Alpha.2 changes](docs/ALPHA-2.md) · [Upgrade guide](docs/UPGRADING.md) · [First public prerelease](https://github.com/Bidaboh/trackspindle/releases/tag/0.1.0-alpha.1) · [Report an issue](https://github.com/Bidaboh/trackspindle/issues)

## What it does

- Durable processing queue and review workflows for uncertain identity,
  quality, duplicate files and album completion.
- Internal recording, edition and track identities, MusicBrainz integration,
  optional provider evidence and protected manual corrections.
- Original-resolution lossless retention, independent pre-share, share and
  Jellyfin directory naming, and configurable AIFF, FLAC and MP3 profiles.
- Local playback and audio inspection, catalog search, worker progress,
  statistics, staff settings, PostgreSQL backups and reconciliation.

The application runs in one container, with a separate PostgreSQL 17
container. Audio and artwork stay on your music volume; catalog, reviews,
settings, users and operational history are stored in PostgreSQL. Existing
permanent libraries are observed without assuming that files belong to the
application. The raw directory is never automatically deleted.

## A look at TrackSpindle

The screenshots below show the development interface. The published `0.1.0-alpha.1` release has an earlier layout.

### Monitor processing

Use the dashboard to pause new work, check whether media writes are enabled and see how long the queue might take.

![Dashboard with processing controls, media settings and estimated queue time](docs/screenshots/dashboard.png)

<details>
<summary><strong>Worker Manager</strong> · Set concurrency and choose which jobs can run</summary>

Manual mode uses a fixed count. Adaptive mode treats that count as a ceiling. When the only worker is publishing an album, a second worker can pick up ready jobs if the ceiling and resource conditions allow.

![Worker Manager showing four active slots in manual mode, allowed job types and resource pressure](docs/screenshots/workers.png)

</details>

<details>
<summary><strong>Processing Details</strong> · Follow one file from analysis to review</summary>

Open a job to see the current task, its last saved checkpoint and the evidence behind its quality assessment. In this example, the scanner flagged the audio as suspicious despite its high sample rate.

![Processing Details showing fingerprinting in progress and a suspicious lossless verdict for 24-bit AIFF](docs/screenshots/processing.png)

When TrackSpindle needs your input, the job explains why and links directly to the pending review.

![An identity decision request with the next step and an Open Review button](docs/screenshots/decision.png)

</details>

### Resolve a track identity

Compare the source tags and recording evidence with a proposed release. Here the album artist differs and the source has no release country.

![Review Audio comparing a MusicBrainz placement with the file’s album artist, country and acoustic evidence](docs/screenshots/review.png)

For an album, open **Related reviews** and add pending files from the same folder. **Select all suggested tracks** fills unassigned rows on the visible page while preserving your choices. Check warnings and shared positions, then preview and confirm up to 25 placements at a time.

## Getting started

See [installation](docs/INSTALL.md) for a **new independent installation**, from source or the released Linux amd64 image,
first administrator, configuration, backup and update guidance. Start with
a read-only music mount and a paused processing queue. New builds of this source
guide the first superuser through browser setup using a one-time code from private
container logs or the configuration folder. Discovery waits for a separate first
start. The published alpha.1 image still uses command-line setup.

This is development-stage software. Use copies of files and a fresh
database until the workflow is suitable for your use. Format coverage,
interruption recovery, performance at large catalog sizes and prebuilt
container compatibility are not comprehensively established. Do not use
this as your only copy of your music or backups.

## Privacy, licensing and contributions

Review [third-party notices](THIRD_PARTY_NOTICES.md), [security guidance](SECURITY.md)
and [contribution guidance](CONTRIBUTING.md). External providers receive
identity search details, and optional fingerprint lookup sends acoustic
fingerprint evidence to the configured service. Use only authorized
provider data and artwork; do not publish private files, backups or
credentials.

The original application is licensed under **GPL-3.0-or-later**. See
[LICENSE](LICENSE) and [COPYRIGHT](COPYRIGHT). Third-party components retain their
own licenses.

## Project and release status

Project: [TrackSpindle on GitHub](https://github.com/Bidaboh/trackspindle).
For ordinary support and bug reports, use the
[issue tracker](https://github.com/Bidaboh/trackspindle/issues).
Do not include private library data. Follow [security guidance](SECURITY.md) for vulnerabilities rather than using public issues.

For Linux amd64, use the image digest from the matching prerelease manifest. See [published releases](https://github.com/Bidaboh/trackspindle/releases) for available versions. Alpha.7 source includes Engine 83 and requires database migrations through 0059. Read the upgrade guide before changing images. The project is alpha software, not a stable release. See [versioning](docs/VERSIONING.md) and
[image release preparation](docs/RELEASING.md) for the release numbering, build and distribution policy.
