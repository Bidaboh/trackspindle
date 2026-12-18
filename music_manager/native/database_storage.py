"""Advisory PostgreSQL measurements. Never connect to a candidate database."""
import re

from django.db import DatabaseError, connection, transaction

from .models import MaintenanceEvent


def live_bytes():
    # Optional even when writing a signed backup. A slow size scan must not
    # prevent exports or leave the surrounding transaction in an error state.
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '2s'")
            cursor.execute('SELECT pg_database_size(current_database())')
            return cursor.fetchone()[0]
    except DatabaseError:
        return None


def byte_count(data,key):
    value=data.get(key)
    return value if type(value) is int and 0<value<2**63 else None


def restore_plan(data,upgrade,free,reserve,minimum):
    live=live_bytes()
    source=byte_count(data,'database_bytes')
    # A legacy dump has no measured footprint. The live catalog is a comparison
    # only. Compressed bytes do not establish the restored database size.
    incoming=source or live
    last=MaintenanceEvent.objects.filter(kind='backup',state='succeeded').order_by('-pk').first()
    previous=last.details.get('backup',{}) if last else {}
    if not isinstance(previous,dict):previous={}
    safety=byte_count(previous,'size')
    baseline=byte_count(previous,'database_bytes')
    scaled=bool(live and safety and baseline and live>baseline)
    if scaled:
        safety=(safety*live+baseline-1)//baseline
    migrated=data['size'] if upgrade else 0
    planned=max(minimum,reserve+migrated+safety) if safety else None
    return {'live':live,'source':source,'incoming':incoming,
            'combined':live+incoming if live and incoming else None,
            'safety':safety,'scaled':scaled,'migrated':migrated,'minimum':minimum,
            'planned':planned,'shortfall':max(0,planned-free) if planned else None}


def temporary_databases(after):
    """Page through exact scratch names, including ones with lost event history."""
    if not re.fullmatch(r'mm_restore_[0-9a-f]{32}',after):
        after=''
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '2s'")
            cursor.execute("""
                SELECT datname, oid, pg_get_userbyid(datdba) = current_user,
                       pg_stat_get_db_numbackends(oid)
                  FROM pg_database
                 WHERE NOT datistemplate AND datname <> current_database()
                   AND datname ~ '^mm_restore_[0-9a-f]{32}$' AND datname > %s
                 ORDER BY datname LIMIT 26
            """,[after])
            results=cursor.fetchall()
            page=results[:25]
            events={}
            if page:
                matches=MaintenanceEvent.objects.filter(kind='restore',
                    details__temporary_database__in=[row[0] for row in page]).order_by('-pk')
                for event in matches.iterator():
                    events.setdefault(event.details['temporary_database'],event)
    except DatabaseError:
        return {'unavailable':True}
    rows=[]
    for name,oid,owned,sessions in page:
        event=events.get(name)
        recorded=event.details.get('temporary_oid') if event else None
        if sessions or (event and event.state in ('queued','running')):
            status='In use or restore pending'
        elif not owned:
            status='Different owner'
        elif not event:
            status='No matching restore history'
        elif event.details.get('temporary_database_released') or (recorded and recorded!=oid):
            status='Database identity or release history differs'
        elif event.state in ('failed','interrupted'):
            status='Possible leftover' if recorded else 'Possible leftover · name match only'
        else:
            status='Inspect restore history'
        rows.append({'name':name,'oid':oid,'owned':owned,'sessions':sessions,'event':event,'status':status})
    return {'rows':rows,'after':after,'next':page[-1][0] if len(results)>25 else ''}
