#!/usr/bin/env bash
# Compile the exact upstream sdist with system libpq. No binary distribution,
# auditwheel vendoring, or pip build-isolation dependency resolution.
set -euo pipefail
mkdir -p /psycopg-build-info /psycopg-input /wheelhouse
python -m pip install --no-cache-dir --only-binary=:all: --require-hashes \
    --report /psycopg-build-info/psycopg-build-tools-report.json \
    -r /build-inputs/psycopg-build-tools.txt
python -m pip download --no-cache-dir --no-deps --no-binary=:all: \
    --no-build-isolation --require-hashes -r /build-inputs/psycopg-source.txt \
    --dest /psycopg-input
(
    cd /psycopg-input
    sha256sum psycopg_c-3.3.10.tar.gz
) > /psycopg-build-info/psycopg-source-sha256.txt
python -m pip wheel --no-cache-dir --no-index --no-deps --no-build-isolation \
    --wheel-dir /wheelhouse /psycopg-input/psycopg_c-3.3.10.tar.gz
(
    cd /wheelhouse
    sha256sum psycopg_c-3.3.10-*.whl
) > /psycopg-build-info/psycopg-built-wheel-sha256.txt
dpkg-query -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' \
    > /psycopg-build-info/psycopg-builder-debian.tsv
pg_config > /psycopg-build-info/psycopg-pg-config.txt
gcc --version > /psycopg-build-info/psycopg-compiler.txt
# Capture the actual extension ELF dynamic section; a private bundled libpq
# or an embedded library-directory search path is not acceptable.
python - <<'PY'
import pathlib, subprocess, tempfile, zipfile
wheel, = pathlib.Path('/wheelhouse').glob('psycopg_c-3.3.10-*.whl')
with zipfile.ZipFile(wheel) as z, tempfile.TemporaryDirectory() as tmp:
    modules = [n for n in z.namelist() if n.startswith('psycopg_c/') and n.endswith('.so')]
    if len(modules) != 2 or any(not n.startswith(('psycopg_c/pq.', 'psycopg_c/_psycopg.')) for n in modules):
        raise SystemExit('Unexpected compiled Psycopg wheel contents')
    if any('.libs/' in n or 'psycopg_binary' in n for n in z.namelist()):
        raise SystemExit('Privately bundled library found in Psycopg C wheel')
    with open('/psycopg-build-info/psycopg-elf-dynamic.txt', 'w') as report:
        for n in modules:
            path = pathlib.Path(tmp) / pathlib.PurePosixPath(n).name
            path.write_bytes(z.read(n))
            dynamic = subprocess.check_output(['readelf', '-d', str(path)], text=True)
            if 'Shared library: [libpq.so.5]' not in dynamic or '(RPATH)' in dynamic or '(RUNPATH)' in dynamic:
                raise SystemExit(f'Unexpected libpq linkage: {n}')
            report.write(n + '\n' + dynamic + '\n')
PY
