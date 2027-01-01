# TrackSpindle 0.1.0-alpha.7

[Published release and manifest](https://github.com/Bidaboh/trackspindle/releases/tag/0.1.0-alpha.7) · [Upgrade from alpha.6](UPGRADING.md#from-alpha6-to-alpha7) · [Identification profiles](FILE_IDENTIFICATION.md#choose-a-profile)

## Changes since 0.1.0-alpha.6

- **Review.** Balanced remains the default. Preview Best match against pending identities before enabling it. Send an accepted track back to review after inspecting affected albums and any planned Share withdrawals.
- **Discovery.** Compare shared fingerprints and dated remasters, prioritize likely editions and see unfinished searches.
- **Diagnostics.** Inspect provider health, search effort and failed registration checks in the diagnostic export.
- **Albums.** Reconcile compatible editions and reuse eligible publication work.
- **Artwork.** Inspect cover sources and rejected images, request a fresh search, or choose a local cover. A cover from a compatible edition leaves the recording identity unchanged.
- **Local editions.** Preview extra tracks as a separate draft. Copying the tracklist leaves the original edition intact. Attach audio and confirm the tracklist separately.
- **Administration.** Reset and erase controls are disabled by default. Leave them disabled during upgrades.
- **Identification engine.** Engine 83. Inspect ambiguous placements before approval.
- **Configuration.** Compare the changed environment or Compose examples with your installation. Preserve private values and mounts.

## Limits and upgrade

Linux amd64 prerelease. Processing speed and provider coverage vary by library. Existing reviews and interrupted operations can require individual inspection. Upgrading from alpha.6 applies migrations 0056 through `0059_artwork_search`. Allow time and space for migrations. Read the [upgrade guide](UPGRADING.md) and [installation instructions](INSTALL.md) before changing images.
