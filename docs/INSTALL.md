# Installation — new independent instance

Use this guide for a **new installation**. If you already have a catalog, go to [Upgrading TrackSpindle](UPGRADING.md). Keep your current Compose project, database and mounts.

Choose one standalone file and use it for every command in that installation.

| Installation | Compose file | Configuration storage |
| --- | --- | --- |
| [Published Linux amd64 image](#installing-an-alpha2-or-later-image) | `compose.image.yaml` | Private host directory mounted at `/config` |
| [Local source build](#build-from-source) | `compose.yaml` | Named Docker volume |

Use Docker Engine with Compose v2, a Linux container host, and one music volume that supports hard links between the four music folders. Allow space for output copies, temporary files, PostgreSQL and backups. Keep the configuration directory outside the music tree.

## 1. Prepare a private configuration and disposable music tree

Clone the public project, use an approved source commit, and choose an
unused Compose project name and port.
Do not reuse production volumes, paths, secrets or data. No stable image tag
is implied by these source-installation instructions.

```sh
git clone https://github.com/Bidaboh/trackspindle.git
cd trackspindle
```

For a published image, check out the matching tag from [Releases](https://github.com/Bidaboh/trackspindle/releases) so that the Compose file and configuration example match that image. For example, run `git switch --detach 0.1.0-alpha.7` when installing that release. For a source build, select the revision you intend to run.

Run the following in Bash as the nonroot user who will own the demo files. Use a new directory and project name if these already exist.

```bash
umask 077
mkdir -p "$HOME/trackspindle-demo/music"/{raw,pre-share,share,jellyfin}
cp -n .env.example .env
chmod 600 .env
openssl rand -hex 32
openssl rand -hex 32
id -u
id -g
```

The two OpenSSL commands generate independent secrets. Keep both private. Set the following values in `.env`.

| Setting | Example or instruction |
| --- | --- |
| POSTGRES_PASSWORD | First random value |
| DATABASE_URL | `postgresql://music_manager:YOUR_FIRST_VALUE@db:5432/music_manager` |
| SECRET_KEY | Keep the second random value for backup restoration |
| MUSIC_HOST_PATH | Absolute path to the fresh music tree |
| APP_CONFIG_HOST_PATH | Image only. Uncomment and set to the absolute path created below. |
| PUID / PGID | Positive numeric host identity suitable for the music and config directories |
| UMASK | `077` for a private first installation, or choose an appropriate shared-media mode |
| HTTP_BIND / HTTP_PORT | `127.0.0.1` / `8095` (choose a free unprivileged port) |
| ALLOWED_HOSTS | `localhost,127.0.0.1` |
| MUSIC_MOUNT_MODE / MEDIA_WRITE_ENABLED | `ro` / `false` |
| PROCESSING_AUTO_START | `false` for this fresh catalog |

For the **published image**, create the bind mount before starting Compose. These commands assume you set `PUID` and `PGID` to the results of `id -u` and `id -g`. The image rejects zero for either ID.

```sh
mkdir -m 700 "$HOME/trackspindle-demo/config"
printf 'APP_CONFIG_HOST_PATH=%s\n' "$HOME/trackspindle-demo/config"
```

Copy the printed setting into `.env`. Compose will not create a missing directory. The selected user must be able to write here even while music is read-only.

Use matching database user/name/password values (URL-encode credentials
when needed). Do not commit the populated file. Provide read/traversal
access to the runtime UID on the selected tree; do not recursively change
existing library permissions. Keep the example paths beneath the same
music mount, and leave the four directory role settings at their defaults.
Fresh installations of this source wait for a confirmed first start even if
an older environment sets PROCESSING_AUTO_START=true. Existing installations
keep their saved pause state.

### Alpha.2 through alpha.7 configuration

For existing installations, follow the [upgrade plan](UPGRADING.md). See [alpha.7 changes](ALPHA-7.md) and [identification examples](FILE_IDENTIFICATION.md). Choose the image digest from the matching release manifest.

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

These commands start PostgreSQL and the app. Use only the block for your chosen method. A fresh database or large migration can take time. The supplied health check allows ten minutes of startup grace. If Compose reaches its 900-second timeout, inspect private logs and migration progress before retrying.

### Installing an alpha.2 or later image

For a published alpha.7 installation, open the [matching release](https://github.com/Bidaboh/trackspindle/releases) and copy the full Linux amd64 registry reference from its manifest. Uncomment `MUSIC_MANAGER_IMAGE` in `.env` and set it to that reference, including `ghcr.io/bidaboh/trackspindle@sha256:`. Check that an exported shell variable does not override it.

```sh
docker compose -f compose.image.yaml -p trackspindle-demo pull
docker compose -f compose.image.yaml -p trackspindle-demo up -d --wait --wait-timeout 900
docker compose -f compose.image.yaml -p trackspindle-demo logs --tail=100 app
```

Continue to [browser setup](#browser-setup). For a historical alpha.1 installation, use the [original release instructions](https://github.com/Bidaboh/trackspindle/tree/0.1.0-alpha.1). That version uses command-line provisioning.

### Build from source

Use Docker BuildKit. Leave `MUSIC_MANAGER_IMAGE` unset in both your shell and `.env` to use the local development tag. Ordinary source builds compile Psycopg against the system PostgreSQL library. See the [release guide](RELEASING.md) for the separate candidate dependency locks.

```sh
docker compose -f compose.yaml -p trackspindle-demo build app
docker compose -f compose.yaml -p trackspindle-demo up -d --wait --wait-timeout 900 app
docker compose -f compose.yaml -p trackspindle-demo logs --tail=100 app
```

### Browser setup

1. Keep container logs private. Anyone who can read a valid code can claim the first superuser. Read the newest TrackSpindle first setup code from the app container output or the private file `/config/initial-setup-code.txt`. Use your container manager's log viewer if you prefer. Do not share a log capture.
2. Open `http://localhost:8095/` locally or via an SSH tunnel, or use a private HTTPS endpoint. Enter the code. The server issues a replacement after 30 minutes while unclaimed. Using a code consumes it and reserves setup for that browser for 15 minutes. If interrupted, wait for renewal or restart the unclaimed app to invalidate earlier codes and issue a fresh one. If the file is unavailable or occupied, use the newest code in container logs.
3. Choose a username and password. The first account is a superuser. Registration closes on creation. Sign in again to resume unfinished settings. Choose a display timezone and worker count, review the four container paths and media access, then finish paused. Only changed values become saved overrides.
4. Review Settings, Worker Manager and backup options. Start processing separately from Dashboard or Worker Manager when ready. A positive worker count is required. Processing starts with permanent inventory before ordinary claims. Changing settings or restarting the container does not release the first-start hold.

An optional `INITIAL_SETUP_SECRET` in the private .env can be used instead of the generated code during its first issuance window. Use an independent random value of 32–256 characters, for example a third `openssl rand -hex 32` output. Never reuse any other credential. This alternative expires on the first code rotation, restart or successful claim. Remove it from .env after setup. The generated code is still printed. Clearing accounts or disabling administrators cannot reopen setup.

For trusted console password recovery on an existing active account, use `docker compose -f compose.image.yaml -p trackspindle-demo exec app python manage.py changepassword USERNAME`. Substitute your original file, project name, service and username. Existing installations keep their accounts.

### Network access

Use `http://localhost:8095/` on the host, substituting your chosen port.
PostgreSQL has no published port. For trusted LAN access only, change `HTTP_BIND` to the server's LAN address, include that address in `ALLOWED_HOSTS` (and the selected hostname if used), and restrict host/network access to the intended subnet. For remote use configure an authenticated HTTPS reverse proxy, exact ALLOWED_HOSTS and
CSRF_TRUSTED_ORIGINS and SECURE_COOKIES=true. Do not expose it directly to the
internet. Only set allowed hosts and origins for addresses you serve. Forward WebSocket upgrades on `/workers/live/` and preserve Host and Origin so live updates work through the proxy.

## 3. Use ordinary workflows

Keep processing paused while you inspect Dashboard, Settings and System for
directory and provider status. Existing permanent media is observed, not
automatically rewritten. Configure workers and MusicBrainz for your actual
installation. In Worker Manager, `NUMBER_OF_WORKERS` is the fixed count or adaptive ceiling, `ADAPTIVE_WORKERS=false` by default, and `PAUSED_JOB_TYPES=` permits all types. Optional API keys must come from their issuers; enter them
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

Follow the [app-only commands](UPGRADING.md#update-only-the-application) for your installation method, then [check the result](UPGRADING.md#check-the-upgrade) before resuming. Startup applies the bundled migrations automatically.
