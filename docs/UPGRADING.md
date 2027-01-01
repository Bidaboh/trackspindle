# Upgrading TrackSpindle

## Existing installations

Every application-only update assumes a healthy, unchanged PostgreSQL service
and the original Compose project, mounts and environment. Review any pending
configuration changes separately. Record the database container ID and check it
again after the upgrade. Use `--no-deps` when recreating the application.
The supplied Compose files allow ten minutes of startup grace. Wait up to
15 minutes and inspect private logs if readiness is delayed. Older Compose
files may report unhealthy earlier. Do not restart a migration on a timer.

## From alpha.6 to alpha.7

1. Pause processing, drain jobs and finish maintenance. Back up PostgreSQL, configuration, keys and media. Preserve the old image digest.
2. Use the published 0.1.0-alpha.7 manifest digest. Replace only the application image. Startup advances the native database from 0055 through 0059. Allow time and space for migrations.
3. Check readiness, schema, saved pause, media permissions, pending operations and live updates before resuming. See [changes](ALPHA-7.md).
4. If startup fails, stay paused and inspect the database. Do not automatically downgrade a migrated database.

## From alpha.5 to alpha.6

1. Pause processing, drain jobs and finish maintenance. Back up PostgreSQL, configuration, keys and media. Preserve the old image digest.
2. Use the published 0.1.0-alpha.6 manifest digest. Replace only the application image. Startup advances the native database from 0054 through 0055. Allow time and space for migrations.
3. Check readiness, schema, saved pause, media permissions, pending operations and live updates before resuming. See [changes](ALPHA-6.md).
4. If startup fails, stay paused and inspect the database. Do not automatically downgrade a migrated database.

## From alpha.4 to alpha.5

1. Pause processing, drain jobs and finish maintenance. Back up PostgreSQL, configuration, keys and media. Preserve the old image digest.
2. Use the published 0.1.0-alpha.5 manifest digest. Replace only the application image. Startup advances the native database from 0046 through 0054. Allow time and space for migrations.
3. Check readiness, schema, saved pause, media permissions, pending operations and live updates before resuming. See [changes](ALPHA-5.md).
4. If startup fails, stay paused and inspect the database. Do not automatically downgrade a migrated database.

## From alpha.3 to alpha.4

1. Pause processing and wait for running jobs to finish. Record the current app digest, database schema and Compose project. Preserve the Compose configuration, environment, keys and mount permissions. Take a fresh PostgreSQL backup and back up media separately.
2. Use the alpha.4 digest from the matching published manifest. Pull the pinned image and recreate only the application service in the existing project. Keep the PostgreSQL 17 container and volumes in place. Use your existing service name and project name, including on shared Compose installations.
3. Allow startup to apply 0041 through 0046. These cover live counts and notifications, identification diagnostics, search progress, hypotheses and reusable comparisons. Allow time for initial counts. If startup times out, inspect private logs and migration state before taking action.
4. Confirm health, About version 0.1.0-alpha.4, schema `0046_frontier_comparison`, saved pause, media access and provider settings. Review pending file operations before resuming. If using a reverse proxy, check live updates through it. No bulk retry is required.

**Recovery after migration.** Keep processing paused. Do not point the older application at the upgraded database. Pair the previous image and configuration with the pre-upgrade database restored separately and reconcile any changes to media. Protect the original backup and keys.

## From alpha.2 to alpha.3

1. Pause processing and wait for active jobs to drain. Save a fresh PostgreSQL backup, configuration, keys and the current image digest. Back up media separately.
2. Obtain the alpha.3 image digest from its published release manifest. Change only the application image reference and recreate only the application service. Preserve PostgreSQL 17, mounts, media permissions, keys and saved settings.
3. Check About, system health and the paused state before resuming. Alpha.3 adds no migration after 0040. Existing reviews keep their evidence. See [alpha.3 changes](ALPHA-3.md).
4. If startup fails, keep processing paused and preserve logs and data. Restore the previous app digest with its matching configuration if the database remains compatible. Use a separate database for any backup restoration. Changing the app image cannot undo media writes.

## From alpha.1 to alpha.2

This plan applies to the native PostgreSQL 17 installation. Use an approved image digest for installation. A local image ID is not a registry digest.

## Before changing the app

1. Keep the existing project name, Compose file, database volume, configuration mount, music mount, role directories and numeric UID/GID. Record the installed digest and retain the matching Compose file, application image and private environment. Preserve SECRET_KEY and any BACKUP_SIGNING_KEY. Keep them outside Git.
2. Pause processing. Let active workers, publication, metadata edits and maintenance finish. Resolve pending file operations. Pause does not stop every background task or filesystem observation.
3. In Database, create and download a signed backup while the old version is still running. Keep it independently with its keys. Back up audio, artwork and configuration separately. A database export contains no audio.
4. Stop the app before taking a consistent PostgreSQL recovery point. Keep a restorable pre-upgrade database snapshot or PostgreSQL dump outside the live volume. A raw copy of a running PostgreSQL data directory is unsafe. Preserve the original rollback point until the upgrade and library reconciliation are complete.
5. Allow free disk space and downtime for index creation on large catalogs. Keep the database on PostgreSQL 17. A major database upgrade is a separate operation.

## Update only the application

Run from the existing installation directory. The image-only example assumes you already use compose.image.yaml. Substitute your existing project name for trackspindle-demo. Keep the same media permissions. Do not remove volumes.

```sh
docker compose -f compose.image.yaml -p trackspindle-demo stop app
# Take the recovery point described above, then set MUSIC_MANAGER_IMAGE to the approved digest in .env.
docker compose -f compose.image.yaml -p trackspindle-demo pull app
docker compose -f compose.image.yaml -p trackspindle-demo up -d --no-deps --no-build --pull never --wait --wait-timeout 900 app
docker compose -f compose.image.yaml -p trackspindle-demo logs --tail=100 app
```

For an existing source installation, retain compose.yaml and its original config volume. Stop the app, take the same recovery point, select the approved source revision, then build and start only the app with the original project name. See the [application-only commands](INSTALL.md#update-only-the-existing-application). Never combine both Compose files.

Startup applies migrations 0024 through 0040 after 0023_local_editions. The first private alpha.2 preview stopped at 0039_identity_progress. That build can report unapplied model changes even with all bundled migrations applied. Migration 0040_primary_key_serialization aligns Django's serialization metadata for four primary keys without changing table definitions or stored values. Use ordinary startup on a build containing 0040. Do not generate migrations inside the container. It prepares static assets, recovers interrupted work and starts the web interface. A Compose timeout alone does not mean a migration failed. Inspect private logs before restarting. Do not share setup codes or database credentials.

Existing installations retain accounts and the saved pause state. Do not provision another administrator. Check About for the expected version and 0040_primary_key_serialization, then inspect permanent inventory, paths, provider settings, worker limits and outstanding operations before resuming. Previously blocked missing-year jobs need an eligible retry. Pending identities can be previewed separately.

## If the upgrade fails

Keep processing paused. Stop the new app and preserve the failed database and private logs. If migrations started, assume the database changed. Never start alpha.1 on the migrated database or attempt an in-place downgrade.

Restore the pre-upgrade PostgreSQL recovery point into a separate clean PostgreSQL 17 database with the original roles. Pair it with the old application digest, matching configuration and keys. Alternatively, use the alpha.1 Database restore workflow on an isolated compatible installation with the original signing key and pre-upgrade archive. Never import a 0039 or 0040 archive into alpha.1. The corrected build accepts supported older archives including 0039. The original preview cannot import 0040 archives.

Keep media read-only during recovery. Check the inventory and reconcile changes since the backup before reconnecting writers. Database rollback does not undo media operations or preserve later catalog edits. Keep the failed volume until recovery is accepted.
