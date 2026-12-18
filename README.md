# TrackSpindle

Self-hosted music-library processing and management. TrackSpindle discovers
music, assembles identity evidence, evaluates audio quality, retains eligible
sources, assists manual review and prepares compatible playback and sharing
outputs. It works with a local library; it is not a streaming or music
download service.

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

## Getting started

See [installation](docs/INSTALL.md) for a **new isolated source installation**,
first administrator, configuration, backup and update guidance. Start with
a read-only music mount and a paused processing queue.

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

The source repository is public; main is a development preview, not an
announced stable release. The first candidate source version is
`0.1.0-alpha.1` (see [VERSION](VERSION)). No supported prebuilt image or release is
advertised yet. The initial image target is Linux amd64 on GitHub Container
Registry. See [versioning](docs/VERSIONING.md) and
[image release preparation](docs/RELEASING.md) for the release numbering, build and distribution policy.

