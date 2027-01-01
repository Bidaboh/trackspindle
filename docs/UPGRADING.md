# Upgrading TrackSpindle

## Existing installations

Every application-only update assumes a healthy, unchanged PostgreSQL service
and the original Compose project, mounts and environment. Review any pending
configuration changes separately. Record the database container ID and check it
again after the upgrade. Use `--no-deps` when recreating the application.
The supplied Compose files allow ten minutes of startup grace. Wait up to
15 minutes and inspect private logs if readiness is delayed. Older Compose
files may report unhealthy earlier. Do not restart a migration on a timer.

Read the [version notes](#version-notes) for the releases between your installation and your target. Then follow the same preparation, application update and checks below. A fresh installation uses the [installation guide](INSTALL.md).

## Before changing the app

1. Keep the existing project name, Compose file, database volume, configuration mount, music mount, role directories and numeric UID/GID. Record the installed digest and retain the matching Compose file, application image and private environment. Preserve SECRET_KEY and any BACKUP_SIGNING_KEY. Keep them outside Git.
2. Pause processing. Let active workers, publication, metadata edits and maintenance finish. Resolve pending file operations. Pause does not stop every background task or filesystem observation.
3. In Database, create and download a signed backup while the old version is still running. Keep the archive and signed manifest together. Retain the signing key separately. Back up audio, artwork and configuration separately. A database export contains no audio.
4. Stop the app before taking a consistent PostgreSQL recovery point. Keep a restorable pre-upgrade database snapshot or PostgreSQL dump outside the live volume. A raw copy of a running PostgreSQL data directory is unsafe. Preserve the original rollback point until the upgrade and library reconciliation are complete.
5. Allow free disk space and downtime for index creation on large catalogs. Keep the database on PostgreSQL 17. A major database upgrade is a separate operation.

## Update only the application

Run commands from the existing installation directory. The examples use the supplied service names `app` and `db`. Replace `trackspindle-demo`, the file and service names with your existing values. For a shared Compose project, keep the original files, environment and project name. Never combine the two standalone TrackSpindle examples.

### Published image

Record the database container ID and stop only the app after draining work.

```sh
docker compose -f compose.image.yaml -p trackspindle-demo ps -q db
docker compose -f compose.image.yaml -p trackspindle-demo stop app
```

**Take the recovery point before continuing.** Change only `MUSIC_MANAGER_IMAGE` in the private environment to the full registry reference from the target [release manifest](https://github.com/Bidaboh/trackspindle/releases). Check for a conflicting shell override. A local image ID is different from the registry digest.

```sh
docker compose -f compose.image.yaml -p trackspindle-demo pull app
docker compose -f compose.image.yaml -p trackspindle-demo up -d --no-deps --no-build --pull never --wait --wait-timeout 900 app
docker compose -f compose.image.yaml -p trackspindle-demo ps
docker compose -f compose.image.yaml -p trackspindle-demo ps -q db
```

### Local source build

Preserve the original named configuration volume. Stop the app using the original Compose file.

```sh
docker compose -f compose.yaml -p trackspindle-demo ps -q db
docker compose -f compose.yaml -p trackspindle-demo stop app
```

**Take the recovery point before continuing.** Select the reviewed source revision and check for changes to the Compose configuration before rebuilding.

```sh
docker compose -f compose.yaml -p trackspindle-demo build app
docker compose -f compose.yaml -p trackspindle-demo up -d --no-deps --no-build --pull never --wait --wait-timeout 900 app
docker compose -f compose.yaml -p trackspindle-demo ps
docker compose -f compose.yaml -p trackspindle-demo ps -q db
```

## Check the upgrade

1. Confirm both services are healthy and the database container ID is unchanged. Startup applies the migrations bundled with the target app. Do not generate migrations inside the container.
2. Sign in and check **About** against the version and schema for the release you installed. For example, alpha.7 uses Engine 83 and `0059_artwork_search`. The older schema numbers below apply only to their respective versions.
3. Check the saved pause on **Dashboard**, the four folders, media permissions, provider settings, worker limits and any unresolved file operations. Check live updates through your normal access route.
4. Review inventory and recovery warnings before resuming. Existing accounts and reviews carry over. There is no routine need to create a new administrator or retry the whole queue.

## If the upgrade fails

Keep processing paused. Inspect private app logs and migration progress before restarting. If recovery is necessary, stop the app and preserve the failed database. Treat any started migration as a possible schema change. Do not run the previous app against a migrated database.

Restore the pre-upgrade recovery point into a separate clean PostgreSQL 17 database with the original roles. Pair it with the matching old application, configuration and keys. Keep media read-only during recovery and reconcile changes before allowing writes. A database restore cannot undo media operations. Keep the failed volume until recovery is accepted.

## Version notes

## From alpha.6 to alpha.7

The four migrations cover returned placements, Best match, identification routes and artwork searches. Balanced stays the default. Review automatic reconsideration and output settings before starting workers. Keep reset and erase options disabled during upgrades.

1. Pause processing, drain jobs and finish maintenance. Back up PostgreSQL, configuration, keys and media. Preserve the old image digest.
2. Use the published 0.1.0-alpha.7 manifest digest. Replace only the application image. Startup advances the native database from 0055 through 0059. Allow time and space for migrations.
3. Check readiness, schema, saved pause, media permissions, pending operations and live updates before resuming. See [changes](ALPHA-7.md).
4. If startup fails, stay paused and inspect the database. Do not automatically downgrade a migrated database.

## From alpha.5 to alpha.6

Migration 0055 adds publication history. Inspect any blocked destinations before retrying. See [alpha.6 changes](ALPHA-6.md).

## From alpha.4 to alpha.5

Migrations 0047–0054 add indexes and changes to job and review handling. Reopen browser tabs and inspect outstanding publication operations. See [alpha.5 changes](ALPHA-5.md).

## From alpha.3 to alpha.4

Migrations 0041–0046 add live counts, identification diagnostics and reusable comparisons. Allow time for initial counts and check live updates through your proxy. See [alpha.4 changes](ALPHA-4.md).

## From alpha.2 to alpha.3

The schema remains at 0040. Pending reviews retain their saved evidence. See [alpha.3 changes](ALPHA-3.md).

## From alpha.1 to alpha.2

Startup advances from 0023 through 0040. The released schema ends at `0040_primary_key_serialization`. Preserve the existing configuration mount, accounts and signing key. An alpha.2 backup cannot be imported into alpha.1. See [alpha.2 changes](ALPHA-2.md).
