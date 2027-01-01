# Versioning and release identity

TrackSpindle uses Semantic Versioning 2.0.0
([specification](https://semver.org/)). See [VERSION](../VERSION) for the product version on this branch and [Releases](https://github.com/Bidaboh/trackspindle/releases) for published images. Alpha.1 through alpha.7 are published prereleases.

The app reads its version from the file bundled in the image. Documentation and development commits can still have the alpha.7 label. Match the source revision and registry digest to the release manifest. Check the applied database schema separately in **About**.

## Numbering

- MAJOR.MINOR.PATCH: incompatible public contracts, compatible new
  functionality, compatible bug/security fixes, respectively.
- For 0.x development, breaking changes may advance the minor version;
  explicitly document user-facing incompatibilities and upgrade guidance.
  Do not promise stable contracts before 1.0.
- Suffixes such as alpha.1, beta.1 and rc.1 distinguish early previews,
  feature-complete previews and release candidates. Increment the number
  for changed builds; do not silently reuse an assigned published version.
  A dependency-only security or packaging rebuild of an existing release
  needs its own version and corresponding exact source records.
- 0.1.0 is the proposed first normal public development preview, not a
  stable 1.0 release. Choose 1.0.0 only when the maintainer explicitly
  accepts stable support and upgrade expectations. No dates or fixed
  number of pre-release stages are implied.

## Git, GHCR and installation

This example uses the [alpha.7 release](https://github.com/Bidaboh/trackspindle/releases/tag/0.1.0-alpha.7). For any other version, use its own manifest.

| Artifact | Published release |
| --- | --- |
| Git tag and GitHub release | 0.1.0-alpha.7, marked pre-release |
| GHCR exact image version | ghcr.io/bidaboh/trackspindle:0.1.0-alpha.7 |
| Platform | linux/amd64 |
| OCI version and revision | 0.1.0-alpha.7 and exact source commit |
| Install/update identity | `ghcr.io/bidaboh/trackspindle@sha256:0e314368a794b48fe424465dff2f36424973c0e0c45885107cd5038e837ac3c6` |

Use the same approved version string in release notes and image metadata,
including the Git tag without a prefix. Do not silently reassign published
version tags or rebuild and substitute different binary bytes. A private
candidate has its own unique local tag, commit, platform, image ID and
checksums; the version label is taken from the selected commit's VERSION file; an
explicit candidate argument must agree with it. A local image ID is not a published OCI manifest digest.

Do not create tags, GitHub releases, registry images or a latest alias
just because source has been committed. Never set latest to a pre-release.
A latest alias, if explicitly introduced later, should point only to an
approved supported release; use exact versions and preferably digests for
installation. Promote the reviewed exact binary, not an unreviewed rebuild.
Keep release notes, source archives, component license materials, upgrade
instructions and exact binary identifiers together; see the [release guide](RELEASING.md).

## Independent internal identifiers

Application release numbering is separate from Django database migration
names, backup schema labels, metadata-planner and measurement algorithm
versions, and persistent IDs. Do not change those just to assign a release
version. By default, MusicBrainz requests identify the installed TrackSpindle version. A saved or environment override for `MUSICBRAINZ_USER_AGENT` can keep an older identifier. Clear both overrides to restore the default.
