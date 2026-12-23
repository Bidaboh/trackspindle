# Ordinary builds retain these upstream defaults; approved release candidates
# can pass the actual immutable base references as build arguments.
ARG SCANNER_BASE_IMAGE=rust:1-slim-trixie
ARG PYTHON_BASE_IMAGE=python:3.14.4-slim-trixie
ARG TRACKSPINDLE_RELEASE_LOCK=0
# Build the pinned scanner from its upstream source.
FROM ${SCANNER_BASE_IMAGE} AS scanner-build
ARG TRACKSPINDLE_RELEASE_LOCK
RUN --mount=type=bind,source=docker-build,target=/build-inputs \
    bash /build-inputs/apt-install.sh "$TRACKSPINDLE_RELEASE_LOCK" scanner
WORKDIR /src
RUN git init -q && git remote add origin https://github.com/dasunNimantha/flaccheck.git \
    && git fetch --depth=1 origin f9b011ce80512d8e23f106e0abd28b8d3f8580ce \
    && git checkout --detach FETCH_HEAD \
    && cargo build --locked --release -p flaccheck \
    && mkdir -p /scanner-build-info \
    && git rev-parse HEAD > /scanner-build-info/flaccheck-revision.txt \
    && cp Cargo.lock /scanner-build-info/flaccheck-Cargo.lock \
    && cargo tree --locked -p flaccheck --edges normal,build > /scanner-build-info/flaccheck-cargo-tree.txt \
    && rustc -Vv > /scanner-build-info/scanner-rustc-version.txt \
    && dpkg-query -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' > /scanner-build-info/scanner-builder-debian.tsv \
    && notice=$(find "$(rustc --print sysroot)" -type f -name COPYRIGHT-library.html -print -quit) \
    && if [ -n "$notice" ]; then cp "$notice" /scanner-build-info/scanner-rust-COPYRIGHT-library.html; fi
# Both the C builder and final image derive from the exact same runtime base.
FROM ${PYTHON_BASE_IMAGE} AS python-runtime
ARG TRACKSPINDLE_RELEASE_LOCK
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN --mount=type=bind,source=docker-build,target=/build-inputs \
    bash /build-inputs/apt-install.sh "$TRACKSPINDLE_RELEASE_LOCK" runtime

FROM python-runtime AS psycopg-build
ARG TRACKSPINDLE_RELEASE_LOCK
RUN --mount=type=bind,source=docker-build,target=/build-inputs \
    bash /build-inputs/apt-install.sh "$TRACKSPINDLE_RELEASE_LOCK" psycopg
RUN --mount=type=bind,source=docker-build,target=/build-inputs \
    bash /build-inputs/build-psycopg.sh

FROM python-runtime AS app
ARG TRACKSPINDLE_RELEASE_LOCK
# Require C, rather than silently falling back to a different implementation.
ENV PSYCOPG_IMPL=c
COPY --from=scanner-build /src/target/release/flaccheck /usr/local/bin/flaccheck
COPY --from=scanner-build /src/LICENSE /usr/share/doc/flaccheck/LICENSE
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=bind,from=psycopg-build,source=/wheelhouse,target=/wheelhouse \
    --mount=type=bind,source=docker-build,target=/build-inputs \
    set -eu; \
    info=/usr/share/doc/trackspindle-build; mkdir -p "$info"; \
    python -m pip install --no-cache-dir --no-index --no-deps \
        --report "$info/psycopg-install-report.json" /wheelhouse/psycopg_c-3.3.10-*.whl; \
    if [ "$TRACKSPINDLE_RELEASE_LOCK" = 1 ]; then \
        python -m pip install --no-cache-dir --only-binary=:all: --require-hashes \
            --report "$info/pip-install-report.json" -r /build-inputs/alpha1-linux-amd64-python.txt; \
        python -m pip list --format=freeze | LC_ALL=C sort > /tmp/actual-python.txt; \
        LC_ALL=C sort /build-inputs/alpha1-linux-amd64-python-versions.txt > /tmp/expected-python.txt; \
        diff -u /tmp/expected-python.txt /tmp/actual-python.txt; \
        rm /tmp/actual-python.txt /tmp/expected-python.txt; \
    else \
        python -m pip install --no-cache-dir --only-binary=psycopg-c \
            --report "$info/pip-install-report.json" -r requirements.txt; \
    fi; \
    python -c 'from psycopg import pq; print(pq.__impl__, pq.version(), pq.__build_version__)' > "$info/psycopg-runtime.txt"; \
    for module in /usr/local/lib/python*/site-packages/psycopg_c/*.so; do \
        printf '%s\n' "$module"; ldd "$module" > /tmp/psycopg-ldd.txt; \
        cat /tmp/psycopg-ldd.txt; \
        libpq=$(awk '$1 == "libpq.so.5" && $2 == "=>" {print $3}' /tmp/psycopg-ldd.txt); \
        case "$libpq" in /usr/lib/*|/lib/*) ;; *) exit 1;; esac; \
        dpkg-query -L libpq5 | grep -Fx "$(realpath "$libpq")"; \
        if grep -F 'not found' /tmp/psycopg-ldd.txt; then exit 1; fi; \
        rm /tmp/psycopg-ldd.txt; \
    done > "$info/psycopg-runtime-ldd.txt"
COPY --from=psycopg-build /psycopg-build-info/ /usr/share/doc/trackspindle-build/
COPY --from=scanner-build /scanner-build-info/ /usr/share/doc/trackspindle-build/
COPY LICENSE COPYRIGHT THIRD_PARTY_NOTICES.md /usr/share/doc/trackspindle-build/
RUN python --version > /usr/share/doc/trackspindle-build/python-version.txt \
    && python -m pip list --format=freeze > /usr/share/doc/trackspindle-build/python-packages.txt \
    && dpkg-query -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' > /usr/share/doc/trackspindle-build/debian-packages.tsv \
    && ffmpeg -version > /usr/share/doc/trackspindle-build/ffmpeg-version.txt
ARG PUID=1000
ARG PGID=1000
RUN test "$PUID" -gt 0 && test "$PGID" -gt 0 \
    && (getent group "$PGID" >/dev/null || groupadd -g "$PGID" manager) \
    && useradd -u "$PUID" -g "$PGID" -m manager \
    && install -d -o "$PUID" -g "$PGID" /config /music
COPY manage.py VERSION .
# Optional immutable build metadata for About. Local builds may omit both.
ARG TRACKSPINDLE_REVISION
ARG TRACKSPINDLE_BUILT_AT
RUN printf '%s\n%s\n' "$TRACKSPINDLE_REVISION" "$TRACKSPINDLE_BUILT_AT" > /app/build-info.txt
COPY music_manager/__init__.py music_manager/settings.py music_manager/urls.py music_manager/wsgi.py ./music_manager/
COPY music_manager/native ./music_manager/native
COPY music_manager/templates/base.html ./music_manager/templates/
COPY music_manager/templates/registration ./music_manager/templates/registration
COPY music_manager/templates/native ./music_manager/templates/native
COPY music_manager/static ./music_manager/static
# COPY preserves checkout modes; a private host umask must not block runtime imports.
# Keep root-owned application source readable/traversable, but not writable by manager.
RUN chmod -R a+rX,go-w /app
USER manager
CMD ["python", "-m", "music_manager.native.supervisor"]


