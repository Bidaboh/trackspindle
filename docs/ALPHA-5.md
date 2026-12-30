# TrackSpindle 0.1.0-alpha.5

## Changes since 0.1.0-alpha.4

- **Publication.** Preserve work in progress and review destination conflicts before retrying an interrupted operation.
- **Processing.** Use saved pause and job revisions. Inspect worker limits, current provider evidence and retry activity.
- **Reviews.** Recheck placement choices and tracklists against the current catalog. Earlier previews may need to be opened again.
- **Live updates.** Reopen existing tabs after upgrading. Keep edits while reviewing new information.
- **Diagnostics.** Review the selected cases, local date filters and privacy options. ZIP exports use manifest version 2.
- **Upgrading.** Pause and drain work, finish maintenance and retain the previous image, configuration, keys and database and media backups. Startup advances alpha.4 databases from 0046 through 0054. Allow time and space for indexes. Check the applied migration and saved pause before resuming.
- **Updated components.** Processing, Identification, Reviews, Library, Administration.
- **Performance.** Inspect raw processing time by stage and reuse verified measurements for identical inputs. Each new analysis retains its own scanner verdict.
- **Identification engine.** Engine 71. Inspect ambiguous placements before approval.
- **Configuration.** Compare the changed environment or Compose examples with your installation. Preserve private values and mounts.

## Limits and upgrade

Linux amd64 prerelease. Processing speed and provider coverage vary by library. Existing reviews and interrupted operations can require individual inspection. Startup advances the native database from 0046 through 0054. Allow time and space for migrations. Read the [upgrade guide](UPGRADING.md) and [installation instructions](INSTALL.md) before changing images.
