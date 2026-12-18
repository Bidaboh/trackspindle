# Ordinary builds retain these upstream defaults; approved release candidates
# can pass the actual immutable base references as build arguments.
ARG SCANNER_BASE_IMAGE=rust:1-slim-trixie
ARG PYTHON_BASE_IMAGE=python:3.14.4-slim-trixie
# Build the pinned scanner from its upstream source.
FROM ${SCANNER_BASE_IMAGE} AS scanner-build
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates pkg-config && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git init -q && git remote add origin https://github.com/dasunNimantha/flaccheck.git \
    && git fetch --depth=1 origin f9b011ce80512d8e23f106e0abd28b8d3f8580ce \
    && git checkout --detach FETCH_HEAD \
    && cargo build --locked --release -p flaccheck \
    && mkdir -p /scanner-build-info \
    && git rev-parse HEAD > /scanner-build-info/flaccheck-revision.txt \
    && cp Cargo.lock /scanner-build-info/flaccheck-Cargo.lock \
    && cargo tree --locked -p flaccheck --edges normal,build > /scanner-build-info/flaccheck-cargo-tree.txt
FROM ${PYTHON_BASE_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libchromaprint-tools tzdata postgresql-client && rm -rf /var/lib/apt/lists/*
COPY --from=scanner-build /src/target/release/flaccheck /usr/local/bin/flaccheck
COPY --from=scanner-build /src/LICENSE /usr/share/doc/flaccheck/LICENSE
WORKDIR /app
COPY requirements.txt .
RUN mkdir -p /usr/share/doc/trackspindle-build \
    && pip install --no-cache-dir --report /usr/share/doc/trackspindle-build/pip-install-report.json -r requirements.txt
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


