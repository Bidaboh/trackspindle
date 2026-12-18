# Installation — new independent instance

These examples are for a fresh PostgreSQL catalog, not a legacy database
migration or an update of another installation. Use Docker Engine with
Compose v2, enough disk space for your music, output copies, scratch, the
database and backups, and an existing Linux-container host that supports
ordinary hardlinks for the selected media roles. TrackSpindle does not require
a particular filesystem. Docker/host UID mapping and permissions are the
operator's responsibility.

## 1. Prepare a private configuration and disposable music tree

The project contact is https://github.com/Bidaboh/trackspindle. Use the source
only with authorized provider access, and ensure the application identification
points to a contact the provider can actually reach. Do not send requests to
live providers from a private candidate that lacks a reachable contact.

Clone the public project, use an approved source commit, and choose an
unused Compose project name and port.
Do not reuse production volumes, paths, secrets or data. No stable image tag
is implied by these source-installation instructions.

```sh
git clone https://github.com/Bidaboh/trackspindle.git
cd trackspindle
```

Check out the intended approved revision before continuing.

```bash
umask 077
mkdir -p "$HOME/trackspindle-demo/music"/{raw,pre-share,share,jellyfin}
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
openssl rand -hex 32
id -u
id -g
```

Generate two independent random values locally (do not post them). In
`.env`, set these variables:

| Setting | Example or instruction |
| --- | --- |
| POSTGRES_PASSWORD | First random value |
| DATABASE_URL | `postgresql://music_manager:YOUR_FIRST_VALUE@db:5432/music_manager` |
| SECRET_KEY | Second random value; retain for backup restoration |
| MUSIC_HOST_PATH | Absolute path to the fresh music tree |
| PUID / PGID | Positive numeric host identity suitable for the music and config directories |
| UMASK | `077` for a private first installation, or choose an appropriate shared-media mode |
| HTTP_BIND / HTTP_PORT | `127.0.0.1` / `8095` (choose a free unprivileged port) |
| ALLOWED_HOSTS | `localhost,127.0.0.1` |
| MUSIC_MOUNT_MODE / MEDIA_WRITE_ENABLED | `ro` / `false` |
| PROCESSING_AUTO_START | `false` for this fresh catalog |

Use matching database user/name/password values (URL-encode credentials
when needed). Do not commit the populated file. Provide read/traversal
access to the runtime UID on the selected tree; do not recursively change
existing library permissions. Keep the example paths beneath the same
music mount, and leave the four directory role settings at their defaults.
The program's normal initial auto-start default is true; this example
deliberately starts paused. Saved UI pause/settings take precedence after
the database exists.

## 2. Choose one installation method

**Build locally from the approved source** (default for custom build UID/GID):


Source builds require modern Docker BuildKit. Psycopg is compiled in a separate builder stage against the system PostgreSQL client library; compiler tools are not retained in the application image. The normal source-build dependency policy differs from the locked alpha candidate (see [release guide](RELEASING.md)).

```sh
docker compose -p trackspindle-demo build app
docker compose -p trackspindle-demo up -d --wait --wait-timeout 600 app
docker compose -p trackspindle-demo exec app python manage.py createsuperuser
```

**Prebuilt image** (only after an approved image is actually released):
set `MUSIC_MANAGER_IMAGE` in `.env` to the approved image digest in
`ghcr.io/bidaboh/trackspindle`. The first image platform is Linux amd64.
Do not use the development tag. Create a private existing
config directory writable by the chosen nonroot UID/GID, and set
`APP_CONFIG_HOST_PATH` to its absolute path. Keep this directory separate
from music and the PostgreSQL volume. For example, when the current host
identity is the one the container uses:

```sh
mkdir -m 700 "$HOME/trackspindle-demo/config"
docker compose -f compose.image.yaml -p trackspindle-demo pull
docker compose -f compose.image.yaml -p trackspindle-demo up -d --wait --wait-timeout 600 app
docker compose -f compose.image.yaml -p trackspindle-demo exec app python manage.py createsuperuser
```

The image-only file runs the image using your numeric nonzero UID/GID and
uses the config bind mount instead of the source-build config named volume.
It has no build directive; retain the existing config mount and backup
location on subsequent updates. Do not switch Compose files for an existing
installation without explicitly planning that storage change. It is a
standalone alternative, **not** an override. Use the same file and project
name for all later commands. Do not create an additional administrator if
one already exists.

The browser is available at `http://localhost:8095/` (or your selected port).
PostgreSQL has no published port. Keep the service on localhost; for remote
use configure an authenticated HTTPS reverse proxy, exact ALLOWED_HOSTS and
CSRF_TRUSTED_ORIGINS and SECURE_COOKIES=true. Do not expose it directly to the
internet. Only set allowed hosts/origins for addresses you actually serve.

## 3. Use ordinary workflows

Keep processing paused initially; inspect Dashboard, Settings and System for
directory and provider status. Existing permanent media is observed, not
automatically rewritten. Configure workers and MusicBrainz for your actual
installation. Optional API keys must come from their issuers; enter them
through staff Settings. Disable optional services not authorized for your use.

With a disposable library and backups only, you may later pause/drain,
grant the appropriate media directory access, set BOTH `MUSIC_MOUNT_MODE=rw`
and `MEDIA_WRITE_ENABLED=true`, and recreate just the app. Resume from the
Dashboard when ready. Continue using the normal review gates. Review enabled
publication profiles before resuming; start with disposable media only. Change each of
the three output naming policies independently from Settings if desired;
Legacy preserves the original role layouts and no save moves existing files.

## 4. Backups, updates and safety

Use Database to create, schedule and download signed PostgreSQL backups.
Retain the manifest and archive together and keep the original SECRET_KEY or
configured backup signing key private and available. Protect the config
directory and take independent backups of audio/artwork; database backups
do not contain them. A backup or restore is not a replacement for independent
file backups. Restore only to the intended installation, follow the staff
restore review while paused/drained and reconcile permanent files afterwards.

Before updating: pause/drain workers and maintenance; export a database backup
and retain the old version and credentials. Update to an approved compatible
source revision/image; the app runs Django migrations at startup. For a
source-build update, build with the same project and then `up -d --wait
--wait-timeout 600 app`. For an image update, change to the approved digest,
pull app and run the same up command with the image-only Compose file.
Preserve volumes and configuration; do not use `down -v`. Database major
version upgrades are separate operations.

If either container fails to start, inspect its ordinary logs using your
selected Compose file and project. Fix the reported configuration or
permissions rather than changing file ownership indiscriminately or deleting
database volumes. No legacy migration or special filesystem enrollment is
required.
