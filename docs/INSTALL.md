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
Fresh installations of this source wait for a confirmed first start even if
an older environment sets PROCESSING_AUTO_START=true. Existing installations
keep their saved pause state. Keep false for the published alpha.1 image.

### Alpha.2 through alpha.7 configuration

For existing installations, follow the [upgrade plan](UPGRADING.md). See [alpha.7 changes](ALPHA-7.md) and [identification examples](FILE_IDENTIFICATION.md). Choose the image digest from the matching release manifest. The historical alpha.1 example below applies only to that version.

| Choice | Initial setting |
| --- | --- |
| Media access | MEDIA_WRITE_ENABLED=false and MUSIC_MOUNT_MODE=ro |
| Workers | NUMBER_OF_WORKERS=1, ADAPTIVE_WORKERS=false, ADAPTIVE_WORKER_PROFILE=balanced |
| Identification | IDENTIFY_PROFILE=balanced, IDENTIFY_WATCH_RETRY=false |
| MusicBrainz | Public endpoint, shared reservations at least 1.1 seconds apart |
| Direct mirror | MUSICBRAINZ_SELF_HOSTED_URL empty, MUSICBRAINZ_SELF_HOSTED_RPS=1 |

Saved UI overrides take priority over environment defaults for runtime settings. Clearing an override restores the environment or built-in value. Worker count zero drains workers. Automatic reconsideration can return changed pending identities to processing, including normal retention.

For faster lookups on your own direct mirror, set the primary or backup endpoint and copy its exact eligible private base URL to MUSICBRAINZ_SELF_HOSTED_URL. Start at one request per second and increase only within the mirror's capacity (1–20). Never opt in a forwarder to the public service. Use final URLs without redirects. A cooldown is not a reason to switch endpoints.

## 2. Choose one installation method

These startup commands include PostgreSQL for a **new** instance. For an
existing project use the application-only instructions in section 4.
The app allows 600 seconds for startup before failed probes count toward
unhealthy status. A successful check can establish readiness earlier. Allow
900 seconds for Compose to wait for the database and application. If it
times out, check private logs, migration progress and health before retrying.

Leave `MUSIC_MANAGER_IMAGE` unset for the source build unless you deliberately
choose a local build tag. The image-only file requires an explicit selection.
Check both your shell and the private environment file for old overrides.

**Build locally from the approved source** (default for custom build UID/GID):


Source builds require modern Docker BuildKit. Psycopg is compiled in a separate builder stage against the system PostgreSQL client library; compiler tools are not retained in the application image. The normal source-build dependency policy differs from the locked alpha candidate (see [release guide](RELEASING.md)).

```sh
docker compose -p trackspindle-demo build app
docker compose -p trackspindle-demo up -d --wait --wait-timeout 900 app
docker compose -p trackspindle-demo logs --tail=100 app
```

### Installing an alpha.2 or later image

For a new installation from an approved alpha.2 or later image, use compose.image.yaml with a private writable APP_CONFIG_HOST_PATH and nonzero PUID and PGID. Set MUSIC_MANAGER_IMAGE to the approved digest when published. For an isolated private preview that you already loaded locally, specify its exact local tag and use the command below without pulling an application image. Do not use the alpha.1 digest or its CLI provisioning instructions for later versions.

```sh
docker compose -f compose.image.yaml -p trackspindle-demo up -d --pull never --wait --wait-timeout 900 app
```

The offline command requires both images to be present, including postgres:17. Preserve the original mounts on an upgrade.

For a published alpha.7 installation, copy the full digest reference from the matching release manifest into `.env` as `MUSIC_MANAGER_IMAGE`. It should start with `ghcr.io/bidaboh/trackspindle@sha256:`. For a new installation with the supplied Compose file, run

```sh
docker compose -f compose.image.yaml -p trackspindle-demo pull
docker compose -f compose.image.yaml -p trackspindle-demo up -d --wait --wait-timeout 900
```

### Browser setup for this source

1. Keep container logs private. Anyone who can read a valid code can claim the first superuser. Read the newest TrackSpindle first setup code from the app container output or the private file `/config/initial-setup-code.txt`. Use your container manager's log viewer if you prefer. Do not share a log capture.
2. Open `http://localhost:8095/` locally or via an SSH tunnel, or use a private HTTPS endpoint. Enter the code. The server issues a replacement after 30 minutes while unclaimed. Using a code consumes it and reserves setup for that browser for 15 minutes. If interrupted, wait for renewal or restart the unclaimed app to invalidate earlier codes and issue a fresh one. If the file is unavailable or occupied, use the newest code in container logs.
3. Choose a username and password. The first account is a superuser. Registration closes on creation. Sign in again to resume unfinished settings. Choose a display timezone and worker count, review the four container paths and media access, then finish paused. Only changed values become saved overrides.
4. Review Settings, Worker Manager and backup options. Start processing separately from Dashboard or Worker Manager when ready. A positive worker count is required. Processing starts with permanent inventory before ordinary claims. Changing settings or restarting the container does not release the first-start hold.

An optional `INITIAL_SETUP_SECRET` in the private .env can be used instead of the generated code during its first issuance window. Use an independent random value of 32–256 characters, for example a third `openssl rand -hex 32` output. Never reuse any other credential. This alternative expires on the first code rotation, restart or successful claim. Remove it from .env after setup. The generated code is still printed. Clearing accounts or disabling administrators cannot reopen setup.

For trusted console recovery on an established installation use `docker compose -p trackspindle-demo exec app python manage.py changepassword USERNAME` for an active account. If no administrator was ever created on an older installation, the trusted `createsuperuser` command is still available. Use the appropriate project and Compose file.

### Published alpha.1 image

The following older image still uses command-line provisioning. Its initial pause does not prevent library inventory.

**Prebuilt image** (released alpha.1, Linux amd64):
set `MUSIC_MANAGER_IMAGE=ghcr.io/bidaboh/trackspindle@sha256:ecb7e5ef350a7f3e79176da4143713558b277abf7a5cfa08d0c25eac4c6625fa` in `.env`. Check the [release](https://github.com/Bidaboh/trackspindle/releases/tag/0.1.0-alpha.1) for source, notices and manifest. Source features after the tagged commit are not available in this image.
Do not use the development tag. Create a private existing
config directory writable by the chosen nonroot UID/GID, and set
`APP_CONFIG_HOST_PATH` to its absolute path. Keep this directory separate
from music and the PostgreSQL volume. For example, when the current host
identity is the one the container uses:

```sh
mkdir -m 700 "$HOME/trackspindle-demo/config"
docker compose -f compose.image.yaml -p trackspindle-demo pull
docker compose -f compose.image.yaml -p trackspindle-demo up -d --wait --wait-timeout 900 app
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
PostgreSQL has no published port. For trusted LAN access only, change `HTTP_BIND` to the server's LAN address, include that address in `ALLOWED_HOSTS` (and the selected hostname if used), and restrict host/network access to the intended subnet. For remote use configure an authenticated HTTPS reverse proxy, exact ALLOWED_HOSTS and
CSRF_TRUSTED_ORIGINS and SECURE_COOKIES=true. Do not expose it directly to the
internet. Only set allowed hosts/origins for addresses you actually serve.

## 3. Use ordinary workflows

Keep processing paused initially; inspect Dashboard, Settings and System for
directory and provider status. Existing permanent media is observed, not
automatically rewritten. Configure workers and MusicBrainz for your actual
installation. In source versions containing Worker Manager, `NUMBER_OF_WORKERS` is the fixed count or adaptive ceiling, `ADAPTIVE_WORKERS=false` by default, and `PAUSED_JOB_TYPES=` permits all types. These are not alpha.1 image features. Optional API keys must come from their issuers; enter them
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

### Update only the existing application

Follow the [upgrade plan](UPGRADING.md) for the installed version. Keep the
existing project name, Compose file and storage. First pause and drain jobs
and maintenance. Preserve credentials, configuration, media, the old image
and a fresh database recovery point. Confirm the existing database service
is healthy and unchanged, and review any pending environment, mount or
Compose edits before recreating the app. Stop for separate database review
if its state or configuration has changed. Never remove the volumes.

For an existing **source build**, after taking the recovery point and
selecting the approved source revision, use the original project name in
place of `trackspindle-demo`.

```sh
docker compose -f compose.yaml -p trackspindle-demo build app
docker compose -f compose.yaml -p trackspindle-demo up -d --no-deps --no-build --pull never --wait --wait-timeout 900 app
```

For an existing **image installation**, change only the approved digest in
the private environment. Use the same image-only file and project as before.

```sh
docker compose -f compose.image.yaml -p trackspindle-demo pull app
docker compose -f compose.image.yaml -p trackspindle-demo up -d --no-deps --no-build --pull never --wait --wait-timeout 900 app
```

Startup applies the bundled migrations. Confirm readiness, the applied
schema, the unchanged database container and the saved pause before resuming.

If either container fails to start, inspect its ordinary logs using your
selected Compose file and project. Fix the reported configuration or
permissions rather than changing file ownership indiscriminately or deleting
database volumes. No legacy migration or special filesystem enrollment is
required.
