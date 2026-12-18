"""Upgrade trusted older native backups without mutating the live catalog.

The temporary database is ordinary PostgreSQL in the same DB service, never
a second persistent catalog. Only this invocation's newly created database
is eligible for automatic removal. Crash leftovers are reported, not guessed.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import logging
import sys
import tempfile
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
def prepared_archive(archive,data,config,event,progress):
    from . import backups, space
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
    fd,name=tempfile.mkstemp(prefix='.upgrade-',suffix='.dump',dir=folder)
    os.close(fd);tmp=Path(name)
    created=False
    oid=None
    try:
        event.details={**event.details,'temporary_database':scratch,'temporary_archive':tmp.name,'source_schema':schema,
                       'target_schema':backups.SCHEMA,'phase':'Creating isolated restore database'}
        event.save(update_fields=['details','updated_at'])
        progress('Creating isolated restore database')
        with db_connection(live) as db:
            try:
                db.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(scratch)))
            except psycopg.errors.InsufficientPrivilege as exc:
                raise ValueError('Earlier-schema restore needs PostgreSQL CREATEDB privilege; live catalog unchanged') from exc
            created=True
            oid=db.execute('SELECT oid FROM pg_database WHERE datname=%s',(scratch,)).fetchone()[0]
        event.details={**event.details,'temporary_oid':oid}
        event.save(update_fields=['details','updated_at'])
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
        progress('Exporting migrated native database')
        backups.command(['pg_dump','--format=custom','--no-owner','--no-privileges','--file',str(tmp)],env=backups.pg_env(scratch))
        with tmp.open('rb') as stream:os.fsync(stream.fileno())
        space.require(folder,0,config)
        if tmp.stat().st_size<=0:raise ValueError('Migrated archive is empty')
        # Drop only our own created scratch database, before touching live
        # contents. No FORCE and no wildcard deletion.
        progress('Releasing isolated restore database')
        with db_connection(live) as db:
            release_created(db,scratch,oid)
        created=False
        event.details={**event.details,'temporary_database_released':True,'phase':'Migrated archive ready'}
        event.save(update_fields=['details','updated_at'])
        with tmp.open('rb') as upgraded:
            yield upgraded
    finally:
        if created:
            try:
                with db_connection(live) as db:
                    release_created(db,scratch,oid)
                event.details={**event.details,'temporary_database_released':True}
                event.save(update_fields=['details','updated_at'])
            except Exception:
                # The event already names the exact temporary database.
                # An operator can inspect it; never delete another database.
                pass
        try:tmp.unlink(missing_ok=True)
        except OSError:
            # Do not turn a successful live commit into a reported restore
            # failure because a private scratch archive could not be removed.
            logging.getLogger(__name__).warning('Temporary upgraded archive remains: %s',tmp.name)
