<p align="center">
  <img src="music_manager/static/brand/trackspindle.svg" width="88" alt="">
</p>

<h1 align="center">TrackSpindle</h1>

<p align="center"><strong>Identify your music, build a lossless collection, and prepare albums for Jellyfin.</strong></p>

<p align="center">
  <a href="#try-trackspindle">Get started</a> ·
  <a href="docs/INSTALL.md">Install with Docker</a> ·
  <a href="docs/FILE_IDENTIFICATION.md">How matching works</a> ·
  <a href="docs/UPGRADING.md">Upgrade</a> ·
  <a href="https://github.com/Bidaboh/trackspindle/releases">Releases</a>
</p>

TrackSpindle is a self-hosted music library manager for files you already own. Point it at an existing collection or drop new rips into a watched folder. It matches tracks to album editions, compares duplicate copies, checks audio quality, and prepares tagged files with cover art. When a match is uncertain, you can listen to the file and see where the evidence disagrees.

> [!WARNING]
> **AI development and limited human review**
>
> AI wrote almost all of TrackSpindle’s code. Very little of it has been reviewed by a human. This is alpha software and may contain bugs or security vulnerabilities. Try it on copies first and keep independent backups of your music and artwork.

[Library](#explore-your-library) · [Matching and reviews](#identify-and-review-tracks) · [Folders and formats](#build-your-output-folders) · [Audio quality](#inspect-audio-and-compare-copies) · [Tags and artwork](#manage-tags-and-artwork) · [Processing](#monitor-processing) · [Administration](#manage-your-server)

## Explore your library

**Which albums are one track away from complete?** Open **Statistics → Nearly complete** to find candidates, or browse **Albums** to see which tracks you can already play.

![Albums showing six editions with track counts, availability bars, and links to missing tracks](docs/screenshots/albums.png)

The *Hot Wheels* soundtrack at the bottom has **13 of 13** tracks available. Open that edition and you'll find **0 of 13** eligible lossless tracks retained.

![Edition status for the Hot Wheels soundtrack showing 13 cataloged playback sources and no eligible lossless tracks](docs/screenshots/edition-status.png)

You can listen to the entire soundtrack in Jellyfin while you collect better copies. TrackSpindle keeps each eligible lossless track as it arrives. Select **Not retained** to see what you still need for a complete lossless edition.

<details>
<summary><strong>Existing libraries</strong> · Scan your folders without rewriting files</summary>

On the first processing run, TrackSpindle scans your permanent folders and catalogs what it finds before processing incoming files. It leaves existing audio in place. Finding a file does not give TrackSpindle permission to replace it.

Open **Dashboard → Existing library** to review unplaced files, missing paths, and change history. Schedule regular rescans or pause and drain processing for a manual scan. In **Audio Catalog**, search by path, track, album, or artist and open **Track locations** to see the recorded copies together.

</details>

<details>
<summary><strong>Artists and album groups</strong> · Find guest appearances and merge duplicate entries</summary>

An artist's own releases tell only part of the story. Open **Recording appearances** and filter by **Other album artist** to find tracks on compilations and other artists' albums. Check aliases and provider IDs when two performers share a name.

If one artist appears under two catalog entries, preview a merge. You can also bring duplicate album groups together while keeping the standard, deluxe, and regional editions distinct. These changes preserve history and leave the files in place.

</details>

<details>
<summary><strong>Local editions</strong> · Add a bonus disc or an unlisted release</summary>

Suppose MusicBrainz lists the ten-track album but your copy has a bonus disc. Choose **Start local edition** to begin with an empty draft, or copy an existing tracklist and add the missing positions. You can list tracks you haven't collected yet.

Copying a tracklist leaves the original edition and its audio alone. In **Reviews**, use **Identify manually** to attach a file to a position, reusing an existing recording or creating one. Confirm the full expected tracklist separately before the edition can qualify for publication.

</details>

## Identify and review tracks

TrackSpindle found two possible places for Daft Punk's *Lose Yourself to Dance* on *Random Access Memories*. Both have the same recording ID, track number, and AcoustID score. **Which disc does this file belong on?**

![Side-by-side comparison of disc 1 and disc 4 with highlighted track IDs, duration gaps, and conflicts](docs/screenshots/compare.png)

**Disc 1** matches the file's MusicBrainz track ID, but the duration differs by 980 milliseconds. **Disc 4** comes within 20 milliseconds, but its track ID conflicts with the file. You can inspect either tracklist, play the source, and check nearby tracks before committing to a position.

<details>
<summary><strong>Matching evidence</strong> · Recognize a retagged file and distinguish a remaster</summary>

- **File and audio matches.** A file hash can find an exact copy. If someone changed only the tags, the decoded audio can still match even though the file hash changed.
- **Acoustic fingerprints.** Compare against the local library or enable AcoustID lookups. Comparing the beginning, middle, and end can reveal two versions that share only an introduction.
- **Edition clues.** TrackSpindle compares MusicBrainz tracklists with tags, filenames, folders, disc numbers, durations, barcodes, and neighboring tracks. Nearby CUE sheets, playlists, and extraction logs can supply additional clues.

A matching recording might appear on a single, an album, and a compilation. For a dated remaster, the tracks on either side can help distinguish the pressing. The rank orders suggestions. A score of 87 does not mean an 87% chance of being right.

[Follow one file](docs/FILE_IDENTIFICATION.md#follow-one-file) · [Read the scores](docs/FILE_IDENTIFICATION.md#read-the-scores) · [Compare editions](docs/FILE_IDENTIFICATION.md#compare-editions)

</details>

<details>
<summary><strong>Automation</strong> · Choose from six identification profiles</summary>

In **Settings → Music identification**, choose one of six profiles.

| Profile | When to use it |
| --- | --- |
| **Balanced** | Start here. Accept well-supported matches and review unresolved conflicts. |
| **Strict** | Require stronger agreement between independent clues and a clear lead over alternatives. |
| **Permissive** | See a wider range of suggestions while keeping the automatic approval checks. |
| **Best match** | Let surrounding tracks help resolve small differences, remasters, and compatible editions. This can assign an inferred edition automatically. |
| **Review everything** | Make identification and quality decisions yourself. |
| **Custom** | Set required evidence, tracklist coverage, timing tolerance, and the minimum lead over alternatives. |

With **Best match**, filter **Audio Catalog** by **Automatic · Edition inferred** to inspect those decisions. TrackSpindle can regroup inferred tracks into a more complete edition when the recordings and positions agree.

Search effort is a separate choice. **Standard**, **Thorough**, and **Exhaustive** change how far TrackSpindle looks for releases. You can also limit MusicBrainz to suggestions. Quality checks still apply across profiles.

</details>

<details>
<summary><strong>Related reviews</strong> · Match a folder of tracks together</summary>

1. Open a review, listen to the source, and check why automatic identification stopped. **Find another placement** searches MusicBrainz by release or recording, or searches your local catalog. Paste a release link if you know the pressing.
2. Open **Related reviews** and add pending files from the same folder. **Select all strong matches** skips shared positions and conflicting evidence. **Select all suggested tracks** fills unassigned rows on the visible page, including suggestions with warnings.
3. Check the disc order, gaps, and any files competing for the same position. Preview and confirm up to 25 placements at a time. Leave the uncertain ones pending.

Group approval settles identity. Each file still goes through its own quality and retention checks. You can save a suggestion from an eligible approval to highlight similar candidates in future reviews. A saved suggestion can't approve another file.

</details>

<details>
<summary><strong>Pending reviews</strong> · Recheck a match after a provider outage</summary>

A provider outage and a search that found no matches call for different follow-up. TrackSpindle can flag pending cases when a provider recovers, new tracks arrive, or you confirm a related local edition.

Use **Statistics → Identification diagnostics &amp; export → Simulate decisions** to explore saved evidence without changing jobs or music. In **Reviews → Reconsider Identification**, preview which cases to try again before confirming. **Preview Best match** can include pending cases outside your current filters. If you enable automatic reconsideration, a retry can place and retain a file on its own.

</details>

<details>
<summary><strong>Corrections</strong> · Send an accepted track back to review</summary>

If you picked the wrong disc, preview a correction for that placement. If you identified the wrong recording, preview all placements using the same verified audio. **Send back to review** shows which albums lose coverage and which managed Share copies would be withdrawn.

The expected tracklist stays intact. TrackSpindle protects the disputed audio and holds it for an explicit decision so an automatic retry can't immediately repeat the mistake.

</details>

## Build your output folders

**Publishing writes a complete album to a local folder.** You decide which folders Jellyfin or other players can see.

| Default folder | What goes there |
| --- | --- |
| `raw` | Incoming files. TrackSpindle reports cleanup eligibility and never deletes them automatically. |
| `pre-share` | Eligible lossless tracks at their original resolution, including tracks from incomplete albums. Hidden review copies also live here by default. |
| `jellyfin` | Playback copies and folder artwork. Point your Jellyfin music library here. |
| `share` | Complete editions in the output formats you enable. |

You can keep **24-bit FLAC** for one player and generate **320 kbps MP3** for another. TrackSpindle evaluates each enabled profile separately and can publish an edition automatically when every track qualifies.

![Publication Profiles showing the six enabled outputs and the requirements for each track](docs/screenshots/profiles.png)

<details>
<summary><strong>Output profiles</strong> · Mix formats and bit depths on one album</summary>

Every position needs an eligible lossless source with at least 16 effective bits and a sample rate of 44.1 kHz or higher. The source formats and sample rates can differ between tracks.

- **FLAC and AIFF** have 16-bit and 24-bit profiles. They preserve each track's sample rate and channels. A single 16-bit recording rules out both 24-bit profiles, even if the file stores 24 bits.
- **MP3** offers 320 and 128 kbps. Every track must be mono or stereo. TrackSpindle won't silently mix a surround recording down to stereo.

Enabling a profile marks editions for another check. Disabling it keeps the existing files and history.

</details>

<details>
<summary><strong>File naming</strong> · Preview separate folder layouts for each library</summary>

Set separate layouts for pre-share, Jellyfin, and Share in **Directory &amp; File Naming**. Use the visual builder or edit templates with album artist, album, year, disc, track, and title. Preview example paths before saving.

For example, group Jellyfin albums by artist and year while including an edition ID in the lossless folder to distinguish two pressings. A new layout applies to future outputs. Existing files stay where they are. To move an eligible published album, review its old and proposed Share directories on the album page and confirm that move separately.

</details>

<details>
<summary><strong>Publication checks</strong> · Find out why an album hasn't published</summary>

Open **Albums → Publication &amp; sources** to inspect the last result for each profile. Preview the current source choices to find a missing track, two competing copies, or a track that falls short of the format requirements. Compare a proposed upgrade with the source used last time.

Before writing, the worker checks the files and destination again. If TrackSpindle can't establish that it installed an existing album, it leaves the contents in place and reports the conflict.

</details>

## Inspect audio and compare copies

A FLAC file can contain audio that was once an MP3. TrackSpindle checks the audio behind the extension and records the evidence behind each decision. It can also recognize a 16-bit signal stored in a 24-bit file.

<details>
<summary><strong>Lossless screening</strong> · Why might a FLAC file qualify only for playback?</summary>

Here FLACCheck flagged a 16-bit, 44.1 kHz FLAC file as **TRANSCODED**. TrackSpindle approved it for Jellyfin playback only. Open **Queue → Processing Details → Audio analysis** to inspect the scanner's findings.

![Audio analysis showing a FLAC file with a TRANSCODED verdict and automatic playback-only approval](docs/screenshots/playback-only.png)

**Genuine** and successfully validated **Inconclusive** scans can qualify for lossless retention if the other checks pass. Inconclusive means the scanner could not establish genuine origin. Suspicious, transcoded, and failed scans cannot qualify.

You can configure how quality concerns reach review. Accepting a playback copy preserves the original verdict.

</details>

<details>
<summary><strong>Audio inspection</strong> · Explore waveforms, spectra, and spectrograms</summary>

Hear something odd near the end of a track? Pause there, select **At playhead**, and choose a channel and a window from 250 milliseconds to 10 seconds. Inspect the waveform, frequency spectrum, and spectrogram. Step through neighboring windows or jump back to the player.

If the browser can't play a review source directly, try **Compatible preview** for a temporary conversion of the first 90 seconds. Listening and inspecting excerpts leave the source and scanner result unchanged.

</details>

<details>
<summary><strong>Duplicates</strong> · Choose a preferred lossless copy</summary>

Open **Duplicates → Compare Sources** to listen to competing versions and compare effective bit depth, sample rate, and scanner evidence. The comparison groups retained lossless copies at the same edition, disc, and track. Several paths to identical bytes count once.

You can select a preferred version without deleting the others. The preference follows those exact file contents for that track. TrackSpindle checks the selected source again before publishing. A repeated raw import that was rejected or reused appears in **Queue** history.

</details>

<details>
<summary><strong>Local measurements</strong> · Check ReplayGain, peaks, tempo, and key</summary>

Choose gain and loudness analysis for whole-track measurements, or enable full analysis to estimate tempo, musical key, and beat grouping from several passages. **File Details** shows which passages agreed and which measurements were unreliable. Complete, compatible albums can also receive album gain and peak values.

Measurement tags let compatible players adjust playback volume without changing the source samples. You can exclude measurement tags from an output or turn off new local measurements.

</details>

## Manage tags and artwork

Keep a detailed catalog and choose what travels with each copy. For example, you can keep contributor credits in your library, embed a front cover for Jellyfin, and leave booklet scans out of your MP3 exports.

<details>
<summary><strong>File Details</strong> · Compare tags on disk with expected values</summary>

Open a file in **Audio Catalog** and select **Embedded text**. Each row shows the value read from the file beside the value TrackSpindle expects. Choose **Needs attention** to find differences or missing fields.

![File Details comparing embedded and expected tags for The City Must Survive, including matching fields and a withheld original date](docs/screenshots/file-tags.png)

For *The City Must Survive*, **23 fields match** and none need attention. The other ten are **Withheld**. For example, the original date is excluded because redistribution permission is missing or withheld. You can also inspect the embedded pictures, their dimensions, and the local folder cover.

</details>

<details>
<summary><strong>Metadata Requests</strong> · Enrich one track or your managed library</summary>

Choose a track, artist, edition, or the managed library. **Enrich catalog only** looks up additional MusicBrainz information for accepted identities. Depending on the release, that can include credits, works, genres, labels, aliases, and links.

In **Catalog Metadata Evidence**, compare competing values and see where each came from. Protect your selection against later provider updates or keep it catalog-only.

When you're ready, apply the catalog metadata to eligible managed copies, or combine enrichment and application in one request. Raw inputs and adopted files stay untouched. An optional refresh of existing Share profiles can update a whole published album even when you selected one track.

</details>

<details>
<summary><strong>Cover art</strong> · Find missing covers or upload your own</summary>

Open an edition's **Artwork** tab to see where its cover came from and what the last search found. Inspect approved fronts from the Cover Art Archive, use an eligible embedded front from a managed Jellyfin copy, upload your own image, or select **Local only**.

Automatic selection can fall back to compatible album artwork when the exact release has no usable front. A borrowed cover leaves the edition identity intact. Missing artwork alone doesn't block publication.

</details>

<details>
<summary><strong>Output policies</strong> · Choose which tags and pictures to embed</summary>

Configure Jellyfin and the six publication profiles separately. Choose which categories to include, such as credits, genres, measurements, and links. Control how much existing tag text to preserve. Required identity fields and privacy restrictions still apply.

Set different rules for front and back covers, booklet pages, disc images, and artist pictures. For example, fill missing fronts for one output and replace existing fronts only when a better image is available for another. Saving a policy leaves existing files unchanged until a managed update or publication uses it.

</details>

## Monitor processing

TrackSpindle watches for files that have stopped changing, queues them, and saves progress as workers finish each step. You can pause new work, let active jobs finish, and come back later. A saved pause survives a restart.

<details>
<summary><strong>Dashboard and Queue</strong> · Follow a large import down to a single file</summary>

The **Dashboard** shows running and queued jobs, items in review, and the remaining time estimate when enough timing data is available. Follow a worker into its current job, or use **Hold view** to keep a live page still while you read.

![Dashboard showing job counts, an active worker preparing track metadata, and a pending time estimate](docs/screenshots/import-progress.png)

Open **Processing Details** to see the saved step, settings used for that attempt, identification evidence, and file operations. Change a job's priority to bring a particular album forward. After fixing a problem, retry an eligible job from its checkpoint or preview a bulk retry for several jobs.

</details>

<details>
<summary><strong>Worker Manager</strong> · Choose a fixed limit or scale workers automatically</summary>

Choose **Manual** for a fixed worker count. In **Adaptive** mode, the count becomes an upper limit. Here the maximum is **24**, the current target is **7**, and **6** workers are busy. The resource panel shows CPU and I/O pressure, audio analysis, and provider waits.

![Worker Manager showing adaptive scaling, a 24-worker maximum, allowed job types, and resource pressure](docs/screenshots/worker-manager.png)

Under **Allowed job types**, you can hold new album publications while incoming tracks continue processing. A change to the allowed types lets jobs already running finish. You can also limit concurrent conversions separately.

</details>

<details>
<summary><strong>Statistics</strong> · Track library growth and diagnose slow imports</summary>

Explore listening time, formats, the artists most represented in your collection, and changes in album completion over time. See how many editions qualified for each output profile and how many still need a track.

For a slow import, compare time spent on processing stages with time waiting for MusicBrainz. The provider report separates cache hits, lookups shared between workers, and time spent waiting for a request slot. If all workers are waiting on the same service, adding more workers may do little.

</details>

## Manage your server

Use the authenticated web interface to configure processing, browse from a phone, manage access, investigate interrupted work, and back up PostgreSQL.

<details>
<summary><strong>Settings</strong> · Control discovery, storage, and provider access</summary>

Set how often to scan, how long a file must stay unchanged, and which temporary files or folders to skip. Choose whether pending reviews keep a protected copy in pre-share or rely on the original raw file. Set a free-space reserve and a limit for temporary work.

Configure your MusicBrainz server, a backup endpoint, request timeouts, and cache lifetime. Search **Settings** to see where a value came from. For adjustable settings, TrackSpindle checks saved overrides first, then environment variables, then defaults. Clear an override to use the underlying value again.

</details>

<details>
<summary><strong>Accounts and accessibility</strong> · Set roles, layouts, and keyboard controls</summary>

Create a **Viewer** account for someone who needs to browse the catalog, queue, and reviews. Administrators can also manage processing, files, and backups. Disabling sign-in preserves the account's decision history.

Choose light, dark, or system appearance and switch between **Standard**, **Compact Operations**, and **Library** layouts. Browser preferences include motion and keyboard controls. Open **Keyboard help** for the current page's shortcuts.

</details>

<details>
<summary><strong>System and recovery</strong> · Investigate stalled jobs and interrupted writes</summary>

Check **System** for low disk space, overdue workers, provider delays, and unresolved file operations. For an interrupted publication, compare the recorded filenames and hashes with the prepared and destination folders before choosing a recovery action. Keep unknown files and recovery copies in place while investigating.

For matching problems, the diagnostics export can show which searches ran, where provider coverage was incomplete, and why the final check stopped. Review export contents privately before sharing an example.

</details>

<details>
<summary><strong>Database</strong> · Schedule backups and review a restore</summary>

Create a PostgreSQL backup on demand or schedule exports. The archive includes accounts, settings, catalog, queue, cache, and history. Keep the dump and its signed manifest together, and protect the signing key separately. **Back up audio and artwork independently.**

Importing a trusted backup stores a copy for review. Restoring it is a separate action that requires processing to be paused and drained. After a successful restore, check the permanent folders against the restored catalog before resuming.

[Backup and recovery guidance](docs/INSTALL.md#4-backups-updates-and-safety)

</details>

## Try TrackSpindle

The prebuilt image targets **Linux amd64**. Docker Compose v2 runs the web interface, discovery, scheduler, and workers in one container and PostgreSQL 17 in another. Keep the four music folders on one volume that supports hard links.

1. Follow the [installation guide](docs/INSTALL.md) with a fresh database and a few copied tracks. For the prebuilt image, use the image digest from the manifest attached to your [chosen release](https://github.com/Bidaboh/trackspindle/releases).
2. Start with a read-only music mount, media writes disabled, and processing paused. Open `http://localhost:8095/` on the host if you kept the default port. Use the one-time code from the private app logs or `/config/initial-setup-code.txt` to create the first administrator account.
3. Check your folders in **Settings**, then start processing from the **Dashboard**. Follow a file through **Queue**, inspect its match, and look for its edition in **Albums**.

Try [enabling media writes](docs/INSTALL.md#3-use-ordinary-workflows) on a disposable library first. For an existing installation, follow the [upgrade guide](docs/UPGRADING.md).

<details>
<summary><strong>Input formats</strong> · Which files can I bring in?</summary>

TrackSpindle recognizes common lossless formats including FLAC, PCM WAV and AIFF, ALAC, Monkey's Audio, and pure lossless WavPack. Playback sources can also include MP3, AAC, Ogg Vorbis, and Opus. It checks the actual codec and container. A recognized extension alone cannot establish quality or guarantee a successful import.

Format coverage, recovery from interruptions, and performance on large collections are still being evaluated during the alpha.

</details>

## Privacy and support

Audio and artwork stay on your music volume. External lookups can send search terms, identifiers, and acoustic fingerprints to providers. Use only metadata and artwork you have permission to use.

<details>
<summary><strong>Provider integrations</strong> · See what each service contributes</summary>

| Service | What TrackSpindle uses it for |
| --- | --- |
| MusicBrainz | Search recordings and releases, compare tracklists, and enrich accepted matches. You can configure your own server. |
| AcoustID | Send an acoustic fingerprint for possible recording matches when lookup is enabled and configured. |
| Cover Art Archive | Look up approved front covers for a release. |
| Discogs | Compare a release on demand during review with a configured token. The comparison is temporary. |
| Credits.fm | Look up songwriter and work information by a selected recording code (ISRC). The preview leaves existing credits unchanged. |

</details>

[Report a bug](https://github.com/Bidaboh/trackspindle/issues) with a redacted example. Keep setup codes, credentials, backups, diagnostic archives, and private library details out of public issues. [Report vulnerabilities privately](SECURITY.md).

<details>
<summary><strong>Release notes and technical details</strong></summary>

Alpha.7 source includes Engine 83 and requires database migrations through 0059.

[How files are identified](docs/FILE_IDENTIFICATION.md) · [Alpha.7 changes](docs/ALPHA-7.md) · [Alpha.6 changes](docs/ALPHA-6.md) · [Alpha.5 changes](docs/ALPHA-5.md) · [Alpha.4 changes](docs/ALPHA-4.md) · [Alpha.3 changes](docs/ALPHA-3.md) · [Alpha.2 changes](docs/ALPHA-2.md) · [First public prerelease](https://github.com/Bidaboh/trackspindle/releases/tag/0.1.0-alpha.1)

[Versioning](docs/VERSIONING.md) · [Building and distributing releases](docs/RELEASING.md)

</details>

[Contributing](CONTRIBUTING.md) · [GPL-3.0-or-later](LICENSE) · [Copyright](COPYRIGHT) · [Third-party notices](THIRD_PARTY_NOTICES.md)
