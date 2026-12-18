# Maintainer guide — release candidate and distribution

TrackSpindle is a development preview. The independent source repository is
public; source and binary publication are separate decisions. Do not
announce a stable release, publish a registry package, or deploy to an
existing site simply because a source commit or image build exists. See
[versioning](VERSIONING.md) for the proposed initial release series and
version/tag policy.

## Public source preparation

- Review the intended revision and independent history. Do not add private
  development history, configuration, logs, library data, audio, backups,
  real provider evidence or credentials.
- Keep LICENSE and COPYRIGHT (GPL-3.0-or-later original source), upstream
  notices, and the appropriate project/contact link. Confirm contributor
  rights and copyright attribution. Retain the included frontend license
  files and approved original branding.
- The ordinary contact is the [project issue tracker](https://github.com/Bidaboh/trackspindle/issues)
  for ordinary support. Enable private vulnerability reporting and follow
  SECURITY.md before announcing a release. Do not require a maintainer's
  personal email to be published. Make sure providers have a reachable
  application contact; use appropriately authorized provider services.
- The separate project is now public with owner approval. Keep any private
  development history and operational data separate. Source publication
  does not authorize image publication.

## Build a private candidate (manual, not an automatic release)

Use an isolated release-builder host with a modern Docker Engine and Buildx,
Git, trusted [Syft](https://oss.anchore.com/docs/installation/syft/), Bash and
sufficient space for a build, image archive, logs, SBOM and corresponding
sources. No registry credentials, music mounts, running database, application
secrets or production server are needed. Do not run a build in an existing
production Compose project. Build only for a platform supported by the
builder; Linux amd64 is the approved initial target. Arm64 is outside the
initial release scope and would require a separate approval, candidate,
resolved dependencies and review, not a compatibility promise.

From an authorized clone of this independent repository, after the owner
approves the actual build, select the exact reviewed commit and a new private
output directory outside the checkout:

```bash
git clone https://github.com/Bidaboh/trackspindle.git
cd trackspindle
git switch main
git pull --ff-only
revision="$(git rev-parse HEAD)"
# Confirm the intended revision before executing.
bash tools/build-release-candidate.sh "$revision" \
  "$HOME/trackspindle-candidate-amd64-${revision:0:12}" linux/amd64
```

After the maintainer confirms a candidate version, pass it as the optional
fourth argument (for example, `0.1.0-alpha.1` if that version is approved).
An omitted version produces an unversioned private build, identified only
by commit and local image ID, and must not be presented as a versioned
release. The script writes a supplied version into build provenance and
the OCI image version label; it never creates a Git tag or registry tag.

The script archives the selected commit, uses immutable upstream base
references resolved for the platform, builds one local image from that
archive, captures the actual local image ID and build/tool provenance,
extracts installed package inventories and notices from a stopped container,
generates SPDX and CycloneDX SBOMs from the local image, and saves the
candidate image archive with checksums. It never starts the application,
runs a dedicated test suite, connects to providers or media, pushes a tag,
or creates a registry package or release. If it fails, review the ordinary
error and keep any partial evidence private; use a fresh output directory
rather than overwriting an old candidate.

This is not a bit-for-bit reproducible-build guarantee. The base references
are pinned for that build, the scanner revision is pinned, and actual apt,
Cargo and pip resolutions are recorded, but some dependencies and package
repository contents remain variable between fresh builds. Do not rebuild
and substitute different bytes when claiming a particular release's
inventory or corresponding source. Retain the exact candidate archive and
review before distributing it. For a multi-platform release capture and
review each distinct image separately.

## Complete exact-source/license review before distributing binaries

Review the candidate's SPDX and CycloneDX SBOMs together with the Dockerfile,
actual base digests, Debian package/source inventory, pip installation report
and distribution metadata, upstream scanner revision/Cargo.lock/tree,
installed notices, and bundled static assets. Scanning does not discover
every embedded native library or Rust crate; dependency inventory and SBOM
are evidence, not fulfillment of the licenses.

Prepare, retain and review a corresponding-source bundle for the exact
distributed app image. For applicable copyleft components make complete
machine-readable corresponding source and required materials available
under applicable terms (including patches, build/install scripts, notices,
and where needed relinking materials). For other components meet their own
notice and source/licensing conditions. In particular:

| Component | Required review/materials |
| --- | --- |
| Original application | Exact reviewed commit source archive, original application license/copyright, Dockerfile and relevant build tooling. |
| Base images and OS packages | Exact resolved upstream base digests and package source names/versions. Retrieve original source packages, Debian patches and build rules for covered software; use official archives/snapshots for the exact versions, not latest. Confirm Python base image build scripts and exact bundled source, and review base OS/license notices. |
| FFmpeg, Chromaprint, PostgreSQL client and native libraries | Exact Debian binary and source versions and effective build configuration, with corresponding source and required notices for covered components. |
| Python packages and native wheel libraries | Review actual pip report/download checksums and installed distributions; obtain matching source, notices, native library and wheel build materials. Wheels may contain additional code such as libpq, OpenSSL, codecs or BLAS. A generic PyPI source link is not sufficient for bundled components. |
| FLACCheck scanner executable | Exact upstream commit, Cargo.lock, build dependencies, resolved transitive crate sources/checksums and required licenses/build materials. Include applicable patches, if any. |
| Locally bundled frontend | Preserve minified files and upstream licenses; determine and retain exact preferred modification source/build information where applicable. |
| PostgreSQL service | Separately supplied upstream image, not bundled into this app candidate. If redistributing the database image too, perform its own exact component and license review. |

Keep a component-to-source/notice manifest listing the exact versions
or revisions, actual notices, artifact SHA-256 hashes, archived source
locations, source/relinking conditions and any outstanding gaps. Resolve
unknown or missing licensing/source entries before distributing. Avoid
additional copyrighted media and provider data. Review the applicable
license texts and [GNU GPL FAQ](https://www.gnu.org/licenses/gpl-faq.html)
and [FFmpeg legal guidance](https://ffmpeg.org/legal.html); upstream project
homepages alone do not supply the complete corresponding source for the
actual binary. Seek appropriate licensing/legal review where uncertain.

The candidate build script intentionally leaves a DO-NOT-PUBLISH marker.
Its output is private build evidence. A final release needs reviewed exact
source materials, notices, artifact digests, install/update instructions,
known limitations, and separate ordinary-use approval. Do not publish raw
build logs or reports that contain machine-specific or private information;
review/redact appropriately without omitting required attribution or source.

## Registry publication (separate owner approval)

The approved registry is GitHub Container Registry
(`ghcr.io/bidaboh/trackspindle`) and the initial platform is Linux amd64.
No image is advertised by this guide. Confirm the version/release name,
exact image digest and corresponding-source delivery mechanism after the
candidate and license review. Follow VERSIONING.md: exact version tags are
immutable, and never promote a pre-release to `latest`. Registry/package
visibility is separate from source repository visibility. Do not assume making the source repository public
makes an image public.

When explicitly authorized, use only the reviewed exact image artifact.
Publish the matching source and notices/manifest with accessible
archive/download links for recipients of that binary; retain immutable
digests and use the image-only Compose configuration with the approved
digest. Do not move a stable tag onto an unreviewed image, publish an
unsigned/unreviewed source offer, or publish a registry-only binary while
its corresponding source remains unavailable. The registry upload workflow
will be chosen once these materials are complete. No automatic publish
workflow or credential is provided by this preparation.
