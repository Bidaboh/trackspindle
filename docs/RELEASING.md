# Maintainer guide — release candidate and distribution

Installing a published image? Use [Installation](INSTALL.md) or [Upgrading](UPGRADING.md). This guide covers the manual candidate builder and distribution checks for maintainers. The [releases page](https://github.com/Bidaboh/trackspindle/releases) lists published prereleases.

A source commit, a private build, binary publication and deployment are separate decisions. Follow the [versioning policy](VERSIONING.md). A documentation commit can advance the branch without changing the version or the image.

## Public source preparation

- Review the intended revision and independent history. Do not add private
  development history, configuration, logs, library data, audio, backups,
  real provider evidence or credentials.
- Keep LICENSE and COPYRIGHT (GPL-3.0-or-later original source), upstream
  notices, and the appropriate project/contact link. Confirm contributor
  rights and copyright attribution. Retain the included frontend license
  files and approved original branding.
- Use the [issue tracker](https://github.com/Bidaboh/trackspindle/issues) for support and the [security policy](../SECURITY.md) for private reports. Check the provider contact and authorized use of each service.
- Inspect the actual exported tree, including screenshot crops. Documentation images can show third-party cover art, track metadata and paths. Review them separately from the software inventory in [third-party notices](../THIRD_PARTY_NOTICES.md). Keep private review files out of the distribution.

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

Use a full clone with the public history. Obtain the approved commit and version independently before starting. In Bash, set `APPROVED_REVISION` to the full public commit ID and `APPROVED_VERSION` to the assigned candidate version. The output directory must be new and outside the checkout.

```bash
(
  set -eu
  : "${APPROVED_REVISION:?Set the approved public commit ID}"
  : "${APPROVED_VERSION:?Set the approved candidate version}"
  git clone https://github.com/Bidaboh/trackspindle.git
  cd trackspindle
  git switch --detach "$APPROVED_REVISION"
  test "$(git rev-parse HEAD)" = "$APPROVED_REVISION"
  test "$(cat VERSION)" = "$APPROVED_VERSION"
  bash tools/build-release-candidate.sh "$APPROVED_REVISION" \
    "$HOME/trackspindle-candidate-amd64-${APPROVED_REVISION:0:12}" linux/amd64 "$APPROVED_VERSION"
)
```

Use a new, explicitly approved version for every changed release. The script
reads VERSION from the selected commit, validates it, and rejects any
explicit fourth argument that differs from that version. It records this
version in build provenance and the OCI image version label; it never
creates a Git tag or registry tag. The image also contains VERSION for the
About page.

The script archives the selected commit, uses the original alpha candidate’s exact immutable upstream base
references and checks their selected amd64 image IDs, builds one local image from that
archive, captures the actual local image ID and build/tool provenance,
extracts installed package inventories and notices from a stopped container,
generates SPDX and CycloneDX SBOMs from the local image, and saves the
candidate image archive with checksums. It never starts the application,
runs a dedicated test suite, connects to providers or media, pushes a tag,
or creates a registry package or release. If it fails, review the ordinary
error and keep any partial evidence private; use a fresh output directory
rather than overwriting an old candidate.

### Targeted alpha dependency lock

For the revised alpha.1 Linux amd64 build, the original base digests and the
full runtime Debian package/version/source inventory are locked, and all 14
unaffected Python artifacts are selected by exact wheel SHA-256. Inherited pip
also remains at the original base's recorded version. The build selects a
signed historical Debian snapshot near the original build timestamp and
requires the resulting full package inventory to match. If the snapshot,
artifact or exact versions are unavailable, stop; do not silently upgrade
dependencies or disable signature checks. Build-only dependencies can differ
and are separately recorded. Cargo remains locked to the same scanner revision
and original Rust base. A clean build is required; the old image must never be
a base for the replacement.

Psycopg 3.3.10 and pool 3.3.4 remain pinned. The optional C extension is
compiled from the official hash-pinned 3.3.10 sdist, which contains generated C,
using hash-pinned build tools in a separate stage and `libpq-dev` matching
the runtime Debian `libpq5` package. Runtime uses `PSYCOPG_IMPL=c`;
there is no bundled Psycopg binary wheel or fallback to pure Python. The
generated wheel and compiler never become separately installed runtime build
tools. The shared library must resolve to Debian libpq.so.5; compile/link
records and native loader output are saved with build evidence.

This is not a bit-for-bit reproducible-build guarantee. The candidate must
still be reviewed against actual package, native and layer evidence. Exact
software versions do not prove identical Debian package or scanner bytes
without additional evidence, and a compiler-built wheel is new object code.
The Linux amd64 helper also accepts subsequent numbered 0.1.0 alphas with full public history and unchanged alpha.2 Dockerfile, docker-build tree, requirements.txt and .dockerignore. A changed build input requires separate lock review. Each accepted alpha records its own numbered provenance profile. Alpha.2 retains the alpha1-named immutable dependency files, upstream base digests, scanner revision and local Psycopg build. Its provenance profile is alpha2-linux-amd64-local-psycopg. Compare the new inventories and notices before distribution. A private development snapshot cannot substitute for a candidate built from the approved public commit. Ordinary source
builds use current signed Debian repositories and the existing non-Psycopg
requirements; they still compile Psycopg from pinned source.

### Library modification and replacement materials

The C extension uses ordinary dynamically linked Debian libpq rather than
a renamed private copy. A recipient can create a derivative from the
published Dockerfile and matching preferred source, use compatible modified
Debian library packages supplying the same SONAME/interface, and rebuild
the extension using the provided C source build recipe and matching
development headers if necessary. The alpha lock is an exact-candidate
admission rule, not a restriction on recipients' modified builds; use
`TRACKSPINDLE_RELEASE_LOCK=0` or adjust the lock for the chosen sources
and dependencies. Do not edit a shared production container in place.
For redistribution, provide the actual complete corresponding library
source (including Debian patches and any modifications), upstream Psycopg
preferred Cython source at the pinned revision and the exact generated-C
sdist, notices and any required relink/installation materials. A matching
ABI is necessary, and replacement instructions and obligations must still
be reviewed against the built image. Do not treat this design as a
completed licensing determination.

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

## Application-only release checks after alpha.4

Compare the reviewed builder at the published alpha.4 revision and all
dependency inputs at the published alpha.2 revision. Check the base manifests,
selected Linux amd64 image IDs, candidate tree and inventory against the
reviewed evidence. Changes to these inputs require a separate build review.

## Registry publication (separate owner approval)

The approved registry is GitHub Container Registry
(`ghcr.io/bidaboh/trackspindle`) and the initial platform is Linux amd64.
Confirm the version/release name,
exact image digest and corresponding-source delivery mechanism after the
candidate and license review. Keep exact version tags immutable and never promote a prerelease to `latest`. Registry/package
visibility is separate from source repository visibility. Do not assume making the source repository public
makes an image public.

When explicitly authorized, use only the reviewed exact image artifact.
Publish the matching source and notices/manifest with accessible
archive/download links for recipients of that binary; retain immutable
digests and use the image-only Compose configuration with the approved
digest. Do not move a stable tag onto an unreviewed image, publish an
unsigned/unreviewed source offer, or publish a registry-only binary while
its corresponding source remains unavailable. After approval, check the public
source revision, release identity, tag, asset identities and digests again.
Confirm anonymous downloads remain available, the staged image is unchanged
and the registry version is still free. Use one publisher at a time. GitHub
and the registry cannot commit these operations together.
