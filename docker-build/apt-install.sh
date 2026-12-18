#!/usr/bin/env bash
# Install runtime or build-only Debian packages. The reviewed alpha profile
# fixes the runtime inventory and authenticates archived Debian metadata.
set -euo pipefail
profile=${1:?release lock 0 or 1}
stage=${2:?scanner, runtime or psycopg}
options=()
case "$profile" in
  0) ;;
  1)
    # Snapshot near the original candidate build. The exact runtime package
    # inventory is authoritative; if this snapshot cannot supply a version,
    # fail instead of falling back to a different release or insecure mirror.
    sources=$(mktemp --suffix=.list)
    trap 'rm -f "$sources"' EXIT
    cat > "$sources" <<'SNAPSHOT'
deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian/20261218T112412Z/ trixie main
deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian/20261218T112412Z/ trixie-updates main
deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian-security/20261218T112412Z/ trixie-security main
SNAPSHOT
    options=(-o "Dir::Etc::sourcelist=$sources" -o "Dir::Etc::sourceparts=-")
    ;;
  *) echo "Unknown build dependency profile: $profile" >&2; exit 2 ;;
esac

apt-get "${options[@]}" update
case "$stage" in
  scanner)
    apt-get "${options[@]}" install -y --no-install-recommends git ca-certificates pkg-config
    ;;
  runtime)
    if [[ $profile == 1 ]]; then
      [[ $(dpkg --print-architecture) == amd64 ]]
      # Include already installed base packages, retaining exact versions.
      mapfile -t locked < <(awk -F '\t' '{print $1 "=" $2}' /build-inputs/alpha1-linux-amd64-debian.tsv)
      apt-get "${options[@]}" install -y --no-install-recommends "${locked[@]}"
      dpkg-query -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' |
        LC_ALL=C sort > /tmp/actual-debian.tsv
      LC_ALL=C sort /build-inputs/alpha1-linux-amd64-debian.tsv > /tmp/expected-debian.tsv
      diff -u /tmp/expected-debian.tsv /tmp/actual-debian.tsv
      rm /tmp/expected-debian.tsv /tmp/actual-debian.tsv
    else
      apt-get "${options[@]}" install -y --no-install-recommends ffmpeg libchromaprint-tools tzdata postgresql-client
    fi
    ;;
  psycopg)
    # Compiler and headers exist only in the builder. Derive the libpq-dev
    # version from the runtime layer, not whatever APT selects later.
    libpq_version=$(dpkg-query -W -f='${Version}' libpq5)
    apt-get "${options[@]}" install -y --no-install-recommends gcc libc6-dev binutils "libpq-dev=$libpq_version"
    [[ $(dpkg-query -W -f='${Version}' libpq5) == "$libpq_version" ]]
    ;;
  *) echo "Unknown APT stage: $stage" >&2; exit 2 ;;
esac
rm -rf /var/lib/apt/lists/*
