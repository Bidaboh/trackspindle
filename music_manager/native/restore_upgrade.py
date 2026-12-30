"""Upgrade trusted older native backups without mutating the live catalog.

The temporary database is ordinary PostgreSQL in the same DB service, never
a second persistent catalog. Only this invocation's newly created database
is eligible for automatic removal. Crash leftovers are reported, not guessed.
"""
from contextlib import contextmanager
import os
import hashlib
import sys
import uuid
from urllib.parse import urlsplit,urlunsplit
import psycopg
from psycopg import sql
from django.conf import settings
from django.db import connections

def db_connection(name,autocommit=True):
    db=settings.DATABASES['default']
    return psycopg.connect(dbname=name,host=db['HOST'],port=db['PORT'],user=db['USER'],
        password=db['PASSWORD'],connect_timeout=10,autocommit=autocommit)

def applied(name):
    with db_connection(name) as db:
        if db.execute('SELECT current_database()').fetchone()[0]!=name:
            raise ValueError('Unexpected restore database')
        return set(db.execute('SELECT app,name FROM django_migrations').fetchall())

def release_created(db,name,oid):
    # Only called for CREATE DATABASE that succeeded in this invocation.
    # Compare on the live connection immediately before the non-FORCE drop.
    row=db.execute('''SELECT oid FROM pg_database WHERE datname=%s
                      AND datname<>current_database() AND NOT datistemplate
                      AND pg_get_userbyid(datdba)=current_user''',(name,)).fetchone()
    if not oid or not row or row[0]!=oid:
        raise ValueError('Temporary database identity changed. Inspect Database before retrying.')
    db.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


@contextmanager
def prepared_archive(archive,data,config,event,progress,persist):
    from . import archive_io, backups, space
    schema=backups.require_supported(data)
    if schema==backups.SCHEMA:
        yield archive
        return
    # Compare with the running version's actual applied migration set, not
    # an assumed or user-supplied migration label.
    live=settings.DATABASES['default']['NAME']
    expected=backups.installed_history(schema)
    from django.db.migrations.loader import MigrationLoader
    ancestors=set(MigrationLoader(None,ignore_no_migrations=True).graph.forwards_plan(('native',schema)))
    required={node for node in expected if node[0]!='native' or node in ancestors}
    connections.close_all()
    scratch='mm_restore_'+uuid.uuid4().hex
    if scratch==live:raise ValueError('Temporary restore database name collision')
    folder=backups.root(config)
    # At least room for another compressed archive; PostgreSQL storage must
    # separately have room for scratch data, indexes and the live transaction.
    space.require(folder,data['size'],config)
    with archive_io.private_stage(folder, upgrade=True) as (stage, upgraded):
        created=False
        oid=None
        try:
            event.details={**event.details,'temporary_database':scratch,'temporary_archive':stage.name,'source_schema':schema,
                           'target_schema':backups.SCHEMA,'phase':'Creating isolated restore database'}
            persist()
            progress('Creating isolated restore database')
            with db_connection(live) as db:
                try:
                    db.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(scratch)))
                except psycopg.errors.InsufficientPrivilege as exc:
                    raise ValueError('Earlier-schema restore needs PostgreSQL CREATEDB privilege; live catalog unchanged') from exc
                created=True
                oid=db.execute('SELECT oid FROM pg_database WHERE datname=%s',(scratch,)).fetchone()[0]
            event.details={**event.details,'temporary_oid':oid}
            persist()
            progress('Restoring older backup into isolated database')
            backups.command(['pg_restore','--dbname',scratch,'--exit-on-error','--single-transaction',
                             '--no-owner','--no-privileges'],env=backups.pg_env(scratch),stdin=archive)
            if applied(scratch)!=required:
                raise ValueError('Archive migration history differs from its signed schema or installed Django version')
            progress('Applying native schema migrations in isolated database')
            url=urlsplit(os.environ['DATABASE_URL'])
            env={**os.environ,'DATABASE_URL':urlunsplit(url._replace(path='/'+scratch))}
            # The command uses a separate process and connection configuration;
            # the supervisor's Django connection still points at the live DB.
            backups.command([sys.executable,'manage.py','migrate','--noinput'],env=env)
            if applied(scratch)!=expected:
                raise ValueError('Upgraded migration history does not match the running application')
            # Keep restored accounts/settings and all historical records; normal
            # transactional install handles pause/reconcile and maintenance state.
            phase='Exporting migrated native database'
            progress(phase)
            connections.close_all()
            stage.check_folder()
            stage.check(links=1)
            size,checksum=archive_io.export_dump(upgraded,folder,config,backups.pg_env(scratch),progress,phase)
            # Verify the actual stream retained for pg_restore. Never reopen the name.
            stamp=backups.file_stamp(stage.check(links=1))
            upgraded.seek(0)
            digest=hashlib.sha256()
            count=0
            while chunk:=upgraded.read(archive_io.BLOCK):
                count+=len(chunk)
                if count>size:raise ValueError('Migrated archive grew during read-back')
                digest.update(chunk)
                progress('Checking migrated native database',count,size)
            if count!=size or digest.hexdigest()!=checksum:
                raise ValueError('Migrated archive differs from the completed export')
            upgraded.seek(0)
            # Drop only our own created scratch database, before touching live
            # contents. No FORCE and no wildcard deletion.
            progress('Releasing isolated restore database')
            with db_connection(live) as db:
                release_created(db,scratch,oid)
            created=False
            event.details={**event.details,'temporary_database_released':True,'phase':'Migrated archive ready'}
            persist()
            stage.check_folder()
            if backups.file_stamp(stage.check(links=1))!=stamp:
                raise ValueError('Migrated archive changed after export')
            yield upgraded
        finally:
            if created:
                try:
                    with db_connection(live) as db:
                        release_created(db,scratch,oid)
                    event.details={**event.details,'temporary_database_released':True}
                    persist()
                except Exception:
                    # The event already names the exact temporary database.
                    # An operator can inspect it; never delete another database.
                    pass
