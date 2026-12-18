# Third-party software and service notices

This is the initial dependency notice, not a complete license inventory for a built
image. Each dependency retains its own copyright, license and notices; the
application source license does not license third-party software, data or artwork.

## Application and build dependencies

| Component | Source / license information |
| --- | --- |
| Django | [Source and BSD license](https://github.com/django/django) |
| Gunicorn | [Source and license](https://github.com/benoitc/gunicorn) |
| Mutagen | [Source and GPL-2.0-or-later license](https://github.com/quodlibet/mutagen) |
| WhiteNoise | [Source and license](https://github.com/evansd/whitenoise) |
| Psycopg (including pool and locally compiled C extension) | [Source and LGPL license](https://github.com/psycopg/psycopg); linked system libraries retain their own licenses |
| Pillow | [Source and license](https://github.com/python-pillow/Pillow) |
| NumPy | [Source and license](https://github.com/numpy/numpy) |
| cryptography | [Source and license](https://github.com/pyca/cryptography); bundled libraries have their own licenses |
| FLACCheck | [Pinned scanner source](https://github.com/dasunNimantha/flaccheck/tree/f9b011ce80512d8e23f106e0abd28b8d3f8580ce); upstream license is retained in the image |
| FFmpeg | [Source and legal information](https://ffmpeg.org/legal.html); effective license depends on the actual package build |
| Chromaprint / fpcalc | [Source and license](https://github.com/acoustid/chromaprint) |
| Python, Debian and PostgreSQL client | [Python](https://www.python.org/download/releases/), [Debian sources](https://sources.debian.org/), [PostgreSQL](https://www.postgresql.org/about/licence/) |
| PostgreSQL server (separate image) | [Official image source](https://github.com/docker-library/postgres), [PostgreSQL license](https://www.postgresql.org/about/licence/) |

Locally served Bootstrap, Alpine.js and htmx retain their original included
license files in `music_manager/static/vendor/`. Preserve those files and
the bundled minified assets together.

For a constructed app image, `/usr/share/doc/trackspindle-build/` will contain
the installed Python and Debian package inventories, pip installation report
with selected download metadata, Python and FFmpeg version information,
scanner revision, Cargo lock and resolved scanner dependency tree. The C extension build records the selected upstream sdist hash, compiler, system libpq development package, generated wheel hash, actual extension linkage and runtime implementation. See the release guide for source and replacement materials. Debian package notices and Python distribution metadata
remain installed. These inventories do not constitute a complete SBOM,
corresponding source archive, or compliance determination. An actual
released image needs its own exact notices, architecture-specific resolved
components (including bundled native libraries and Rust dependencies),
and corresponding source/other required materials. Upstream links above
are informational and do not substitute for those materials.

## Music data and artwork

MusicBrainz [data licensing](https://musicbrainz.org/doc/About/Data_License),
[Cover Art Archive](https://coverartarchive.org/), [AcoustID](https://acoustid.org/),
[Credits.fm terms](https://credits.fm/terms) and
[Discogs API terms](https://support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use)
are separate from software licenses. MusicBrainz core data is CC0;
supplementary data has different terms. The free AcoustID web service is
noncommercial; commercial use requires appropriate arrangements. Use
credentials and data only as authorized. No provider credentials, fetched catalog data, music files,
cover artwork or populated database are distributed with this source.
Discogs remains temporary comparison evidence. The availability of a
provider does not confer commercial-use or redistribution rights.
