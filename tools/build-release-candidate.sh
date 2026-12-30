#!/usr/bin/env bash
# Build and collect private release evidence; never push, publish, or start a service.
set -euo pipefail
umask 077

usage() {
  printf '%s\n' 'Usage: bash tools/build-release-candidate.sh FULL_COMMIT_SHA NEW_ABSOLUTE_OUTPUT_DIR [linux/amd64] [APPROVED_VERSION]' >&2
  exit 2
}
[[ $# -ge 2 && $# -le 4 ]] || usage
ref=$1
output=$2
platform=${3:-linux/amd64}
expected_version=${4:-}
[[ $ref =~ ^[0-9a-f]{40}$|^[0-9a-f]{64}$ ]] || usage
[[ $output == /* ]] || usage
case "$platform" in linux/amd64) ;; *) usage ;; esac
arch=${platform#linux/}
for command in git docker syft gzip tar sha256sum realpath; do
  command -v "$command" >/dev/null || { echo "Required command not found: $command" >&2; exit 1; }
done

repo=$(realpath -e -- "$(git rev-parse --show-toplevel)")
revision=$(git -C "$repo" rev-parse --verify --end-of-options "${ref}^{commit}")
[[ $revision == "$ref" ]] || { echo 'Choose the exact approved commit SHA.' >&2; exit 1; }
# This must be a clean public-repository commit, not a private development export.
for p in LICENSE COPYRIGHT README.md VERSION Dockerfile tools/build-release-candidate.sh docs/RELEASING.md docker-build/alpha1-linux-amd64-debian.tsv docker-build/alpha1-linux-amd64-python.txt docker-build/psycopg-source.txt; do
  git -C "$repo" cat-file -e "$revision:$p" || { echo "Missing release source: $p" >&2; exit 1; }
done
for p in docker-build/alpha1-linux-amd64-python-versions.txt docker-build/apt-install.sh docker-build/build-psycopg.sh docker-build/psycopg-build-tools.txt docker-build/psycopg-source.txt; do
  git -C "$repo" cat-file -e "$revision:$p" || { echo "Missing dependency input: $p" >&2; exit 1; }
done
for p in AGENTS.md release/READINESS.md docs/PROJECT_STATUS.md docs/ENVIRONMENT.md; do
  if git -C "$repo" cat-file -e "$revision:$p" 2>/dev/null; then
    echo 'Refusing to package private development documents.' >&2; exit 1
  fi
done
# The version belongs to the committed source, never to an arbitrary image tag.
version=$(git -C "$repo" show "$revision:VERSION")
[[ ${#version} -le 128 && $version =~ ^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)(-[0-9A-Za-z-]+([.][0-9A-Za-z-]+)*)?$ ]] ||
  { echo 'Commit VERSION must contain a valid registry-compatible SemVer.' >&2; exit 1; }
if [[ $version == *-* ]]; then
  IFS=. read -r -a identifiers <<< "${version#*-}"
  for identifier in "${identifiers[@]}"; do
    [[ ! $identifier =~ ^0[0-9]+$ ]] ||
      { echo 'Numeric prerelease identifiers may not have leading zeros.' >&2; exit 1; }
  done
fi
[[ -z $expected_version || $expected_version == "$version" ]] ||
  { echo "Requested version does not match the approved commit VERSION." >&2; exit 1; }
# These builds share the reviewed amd64 wheel, Debian, base and scanner pins.
case "$version" in
  0.1.0-alpha.1) profile=alpha1-linux-amd64-local-psycopg ;;
  0.1.0-alpha.2) profile=alpha2-linux-amd64-local-psycopg ;;
  0.1.0-alpha.*)
    # Application-only increments can reuse this exact public lock.
    baseline=1bcb67f264340f0b48fd858957574e16fcfa31b0749d78bb78982954fe6ee843
    [[ $version =~ ^0[.]1[.]0-alpha[.]([3-9]|[1-9][0-9]{1,7})$ ]] &&
      git -C "$repo" merge-base --is-ancestor "$baseline" "$revision" &&
      git -C "$repo" diff --quiet --no-ext-diff "$baseline" "$revision" -- Dockerfile docker-build requirements.txt .dockerignore ||
      { echo 'Require full public history and unchanged alpha.2 build inputs. Review this lock separately.' >&2; exit 1; }
    profile="alpha${version##*.}-linux-amd64-local-psycopg" ;;
  *) echo "No reviewed dependency lock for this version." >&2; exit 1 ;;
esac
built_at=$(date -u +%FT%TZ)
parent=$(realpath -e -- "$(dirname -- "$output")")
output="$parent/$(basename -- "$output")"
[[ $output != "$repo" && $output != "$repo/"* && ! -e $output && ! -L $output ]] || {
  echo 'Choose a new output directory outside the checkout.' >&2; exit 1;
}
mkdir -m 700 -- "$output"
printf '%s\n' 'PRIVATE CANDIDATE ONLY — do not distribute until corresponding source, licenses, security and owner approval are complete.' > "$output/DO-NOT-PUBLISH.txt"

# Build from exactly committed source, not the working directory or .env.
git -C "$repo" ls-tree -rz "$revision" > "$output/source-tree.nul"
while IFS= read -r -d '' record; do
  mode=${record%% *}
  path=${record#*$'\t'}
  case "$mode" in 100644|100755) ;; *) echo "Unexpected non-regular Git entry: $path" >&2; exit 1 ;; esac
  case "$path" in
    Dockerfile.dockerignore|Dockerfile.dockerignore/*) echo "Refusing Dockerfile-specific ignore rules." >&2; exit 1 ;;
    .env|*/.env|.env.*|*/.env.*)
      [[ $path == .env.example ]] || { echo "Refusing environment file: $path" >&2; exit 1; } ;;
    *.pem|*.key|*.p12|*.pfx|*.db|*.sqlite|*.sqlite3|*.sql.gz|*.flac|*.mp3|*.wav|*.aiff|*.m4a|*.ogg|*.opus|*.zip|*.tar.gz)
      echo "Refusing private or generated artifact: $path" >&2; exit 1 ;;
    AGENTS.md|docs/PROJECT_*|docs/DECISIONS.md|docs/ENVIRONMENT.md|docs/ROADMAP.md|docs/REQUIREMENTS.md|docs/ARCHITECTURE.md|release/*)
      echo "Refusing private development material: $path" >&2; exit 1 ;;
  esac
done < "$output/source-tree.nul"
git -C "$repo" archive --format=tar "$revision" | gzip -n > "$output/application-source.tar.gz"
mkdir -m 700 "$output/source"
tar -xzf "$output/application-source.tar.gz" -C "$output/source"

# Preserve the exact base manifests and selected amd64 image IDs from the
# original alpha candidate rather than resolving moving tags on a rebuild.
scanner_base=rust@sha256:996ea1f6b13cbc7c6af06cca5e109a178aadc9717bfcd58ca64240f9bbc15e7c
python_base=python@sha256:2ca02f32b4d9d893863367ce07ec1972819f476dd38d8612f2a9cb6a41cbb727
resolve_base() {
  local ref=$1 expected=$2 record=$3 actual
  docker pull --platform "$platform" "$ref" >&2
  actual=$(docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$ref")
  [[ $actual == "$platform $expected" ]] || {
    echo "Unexpected platform or base image ID for $ref: $actual" >&2; return 1;
  }
  docker image inspect "$ref" > "$record"
}
resolve_base "$scanner_base" sha256:bec52fbde938488546f305a43ec70cac665ac8c057c681038cbf1934af3d8fb2 "$output/scanner-base.json"
resolve_base "$python_base" sha256:20872a6793c23eb82b68c1fb90667c110b63587b239891e8f7a5eb53b18667b1 "$output/python-base.json"
tag="trackspindle-release-candidate:${revision:0:12}-$arch-$(date -u +%Y%m%dT%H%M%SZ)-$$"
if docker image inspect "$tag" >/dev/null 2>&1; then
  echo 'Candidate tag already exists; refusing to replace it.' >&2; exit 1
fi
{
  printf 'revision=%s\ncandidate_version=%s\nplatform=%s\nscanner_base=%s\npython_base=%s\nlocal_tag=%s\nbuilt_at_utc=%s\ndependency_profile=%s\n' \
    "$revision" "$version" "$platform" "$scanner_base" "$python_base" "$tag" "$built_at" "$profile"
  docker version
  docker buildx version
  syft version
} > "$output/build-provenance.txt"
docker buildx build --load --no-cache --pull --platform "$platform" \
  --build-arg "SCANNER_BASE_IMAGE=$scanner_base" \
  --build-arg "PYTHON_BASE_IMAGE=$python_base" \
  --build-arg "TRACKSPINDLE_REVISION=$revision" \
  --build-arg "TRACKSPINDLE_BUILT_AT=$built_at" \
  --label "org.opencontainers.image.created=$built_at" \
  --build-arg TRACKSPINDLE_RELEASE_LOCK=1 \
  --label 'org.opencontainers.image.title=TrackSpindle' \
  --label 'org.opencontainers.image.source=https://github.com/Bidaboh/trackspindle' \
  --label 'org.opencontainers.image.licenses=GPL-3.0-or-later' \
  --label "org.opencontainers.image.revision=$revision" \
  --label "org.opencontainers.image.version=$version" \
  --iidfile "$output/build-iid.txt" --tag "$tag" "$output/source" \
  2>&1 | tee "$output/build.log"

image_id=$(docker image inspect --format '{{.Id}}' "$tag")
[[ $(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image_id") == "$platform" ]] ||
  { echo 'Built image platform is not the requested one.' >&2; exit 1; }
[[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image_id") == "$version" ]] ||
  { echo 'Built image version label does not match committed VERSION.' >&2; exit 1; }
printf 'local_image_id=%s\n' "$image_id" >> "$output/build-provenance.txt"
docker image inspect "$image_id" > "$output/image-inspect.json"

# Read files from a created, stopped only, candidate container. Do not start it,
# mount any media, connect to a database or operate on any existing service.
cid=''
cleanup() { if [[ -n $cid ]]; then docker rm "$cid" >/dev/null || true; fi; }
trap cleanup EXIT
cid=$(docker create --entrypoint /bin/true "$image_id")
mkdir -m 700 "$output/build-inventory" "$output/installed-notices"
docker cp "$cid:/usr/share/doc/trackspindle-build/." "$output/build-inventory/"
docker cp "$cid:/usr/share/doc/." "$output/installed-notices/"
docker rm "$cid" >/dev/null
cid=''

# Exact local binary archive and independently generated component inventories.
# Syft must be installed from the operator's trusted distribution. No remote
# registry scan, publication, or runtime test occurs here.
syft "$tag" --from docker -o "spdx-json=$output/image.spdx.json" \
  -o "cyclonedx-json=$output/image.cdx.json"
[[ $(docker image inspect --format '{{.Id}}' "$tag") == "$image_id" ]] ||
  { echo 'Candidate tag changed; refusing to archive.' >&2; exit 1; }
docker image save "$tag" | gzip -n > "$output/image.tar.gz"
(cd "$output" && sha256sum application-source.tar.gz image.tar.gz image.spdx.json image.cdx.json \
  build-provenance.txt image-inspect.json > SHA256SUMS)
printf 'Candidate and private evidence prepared in %s\n' "$output"
printf '%s\n' 'This is not a release: exact third-party corresponding sources and license obligations still require review and completion. Nothing was pushed or published.'
