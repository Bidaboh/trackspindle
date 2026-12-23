"""Ordinary read-only scans. No filesystem topology checks or media writes."""
from contextlib import contextmanager
import fnmatch
import hashlib
import os
import stat
import time
import uuid
from pathlib import Path
from django.db import connection, transaction
from django.db.models.expressions import RawSQL
from django.db.models import F
from django.utils import timezone
from .configuration import ROLES
from .models import Location, Job, Edition, PermanentChange, Statistics
from .queue import retire_stale

AUDIO_SUFFIXES = frozenset('.flac .mp3 .aif .aiff .aifc .wav .wave .m4a .m4b .aac .alac .ogg .oga .opus .ape .wv .wma .mpc .dsf .dff .ac3 .mka .amr .au'.split())

def signature(info):
    return hashlib.sha256(f'{info.st_size}:{info.st_mtime_ns}:{info.st_ino}:{info.st_dev}'.encode()).hexdigest()

def portable_signature(info):
    # Device numbers can be assigned differently after a remount/reboot.
    # Keep size, nanosecond mtime and inode as ordinary observation evidence.
    return hashlib.sha256(f'{info.st_size}:{info.st_mtime_ns}:{info.st_ino}'.encode()).hexdigest()

def observation_matches(info, recorded, portable=''):
    return signature(info)==recorded or bool(portable and portable_signature(info)==portable)

def path_key(role, root, relative):
    return hashlib.sha256(('\0'.join((role, str(root), relative))).encode()).hexdigest()

def identification_scope(role,root,relative):
    from .path_hints import album_directory
    folder=str(album_directory(relative))
    return path_key(role,root,folder) if folder!='.' else None


def checked_path(location, config):
    root = Path(config[ROLES['pre-share' if location.role=='hold' else location.role]])
    if str(root) != location.root or root.resolve(strict=True) != root:
        raise ValueError('Configured directory changed or is not canonical.')
    path = root / location.relative_path
    if not path.is_relative_to(root) or path.resolve(strict=True) != path or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('Missing or unsafe audio source.')
    return path

def exclusion_patterns(value):
    return [p.strip() for p in value.split(',') if p.strip()]


def excluded(name, patterns):
    return name.startswith('.') or any(fnmatch.fnmatchcase(name.casefold(), p.casefold()) for p in patterns)

def change(row,kind):
    return PermanentChange(location=row,kind=kind,generation=row.generation,signature=row.signature,
        portable_signature=row.portable_signature,previous_asset=row.asset_id,
        previous_track=row.track_id,was_managed=row.managed)


@transaction.atomic
def mark_absent(rows,reasons):
    """Only scanner observations belong here, never deliberate manager moves."""
    locked=list(rows.filter(pk__in=reasons,present=True).select_for_update().order_by('pk')
                .only('id','generation','signature','portable_signature','track_id','asset_id','managed'))
    if not locked:return 0
    PermanentChange.objects.bulk_create([change(row,reasons[row.pk]) for row in locked],batch_size=500)
    Edition.objects.filter(track__pk__in=[row.track_id for row in locked if row.track_id]).update(publication_dirty=True)
    return Location.objects.filter(pk__in=[row.pk for row in locked]).update(
        present=False,managed=False,updated_at=timezone.now())


@transaction.atomic
def observe(role, root, relative, info, scan_id, stable_seconds, blocking_adoption=True, *, content_changed=False):
    now = timezone.now()
    sig = signature(info)
    row, created = Location.objects.select_for_update().get_or_create(path_key=path_key(role, root, relative),
        defaults=dict(role=role, root=str(root), relative_path=relative, signature=sig, portable_signature=portable_signature(info),
                      stable_since=now, last_scan=scan_id))
    same=not content_changed and row.present and observation_matches(info,row.signature,row.portable_signature)
    portable=portable_signature(info)
    if not created and same and role!='raw' and row.asset_id and row.track_id:
        Location.objects.filter(pk=row.pk).update(last_scan=scan_id,portable_signature=portable)
        return
    if not created and not same:
        if role in ('pre-share','share','jellyfin'):
            kind='returned' if not row.present else 'content_changed' if content_changed else 'changed'
            change(row,kind).save()
        if row.track_id and role in ('pre-share','share','jellyfin'):
            Edition.objects.filter(track__pk=row.track_id).update(publication_dirty=True)
        row.generation += 1
        row.signature = sig
        row.stable_since = now
        row.asset = None
        row.track = None
        row.observed_tags = {}
        row.managed = False
    row.portable_signature = portable
    row.present = True
    row.last_scan = scan_id
    row.save()
    if info.st_size and (now - row.stable_since).total_seconds() >= stable_seconds and not (role!='raw' and row.asset_id and row.track_id):
        Job.objects.get_or_create(location=row, generation=row.generation,
            kind='raw' if role == 'raw' else 'adopt', defaults={'signature': row.signature,'identification_scope':identification_scope(role,root,relative),'blocking_adoption':blocking_adoption,'priority':0})

@transaction.atomic
def observe_batch(role,root,entries,scan_id,stable_seconds,blocking_adoption=True, *, visited=None):
    """Batch unchanged observations and fresh paths; retain per-path generation fencing."""
    now=timezone.now()
    keys={path_key(role,root,relative):(relative,info) for relative,info in entries}
    known=Location.objects.only('id','path_key','relative_path','signature','portable_signature','present',
        'generation','stable_since','asset_id','track_id').in_bulk(keys,field_name='path_key')
    unchanged=[];fresh=[];eligible=[];portable_updates=[]
    for key,(relative,info) in keys.items():
        sig=signature(info)
        row=known.get(key)
        if row is None:
            row=Location(role=role,root=str(root),relative_path=relative,path_key=key,signature=sig,portable_signature=portable_signature(info),stable_since=now,last_scan=scan_id)
            fresh.append(row)
            if info.st_size and stable_seconds==0:
                eligible.append(row)
        elif row.present and observation_matches(info,row.signature,row.portable_signature):
            unchanged.append(row.pk)
            if not row.portable_signature:
                row.portable_signature=portable_signature(info)
                portable_updates.append(row)
            if info.st_size and (now-row.stable_since).total_seconds()>=stable_seconds and (role=='raw' or not (row.asset_id and row.track_id)):
                eligible.append(row)
        else:
            observe(role,root,relative,info,scan_id,stable_seconds,blocking_adoption)
    if fresh:
        Location.objects.bulk_create(fresh,batch_size=500)
    if unchanged:
        if visited:
            # This batch and its scan-local membership commit together.
            with connection.cursor() as cursor:
                cursor.execute(f'INSERT INTO pg_temp.{visited} (id) '
                               'SELECT unnest(%s::uuid[]) ON CONFLICT DO NOTHING', [unchanged])
        else:
            Location.objects.filter(pk__in=unchanged).update(last_scan=scan_id)
    if portable_updates:
        Location.objects.bulk_update(portable_updates,['portable_signature'],batch_size=500)
    if eligible:
        kind='raw' if role=='raw' else 'adopt'
        existing=set(Job.objects.filter(location_id__in=[r.pk for r in eligible],kind=kind,generation=F('location__generation')).values_list('location_id',flat=True))
        Job.objects.bulk_create([Job(location=r,generation=r.generation,kind=kind,signature=r.signature,identification_scope=identification_scope(role,root,r.relative_path),blocking_adoption=blocking_adoption,priority=0) for r in eligible if r.pk not in existing],ignore_conflicts=True,batch_size=500)

@contextmanager
def scan_membership(scan_id):
    """Use the scanner's existing session without holding a walk-long transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT has_database_privilege(current_database(), 'TEMP')")
        permitted = cursor.fetchone()[0]
    if not permitted:
        # Restricted database roles can still use persistent last_scan markers.
        yield None
        return
    # Only internally generated UUID hex enters these SQL identifiers. A lost
    # session must fail the absence query, never silently use an empty table.
    table = 'mm_seen_' + scan_id.hex
    with connection.cursor() as cursor:
        cursor.execute(f'CREATE TEMP TABLE {table} (id uuid PRIMARY KEY) ON COMMIT PRESERVE ROWS')
    try:
        yield table
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TABLE pg_temp.{table}')


def scan(role, config, stop):
    scan_id = uuid.uuid4()
    with scan_membership(scan_id) as visited:
        return full_scan(role, config, stop, scan_id, visited)


def full_scan(role, config, stop, scan_id, visited):
    from .incremental import inspect_path, is_protected, protected, root_for

    examined=0
    next_update=0
    def report(phase,force=False):
        nonlocal next_update
        if role!='raw' and (force or time.monotonic()>=next_update):
            Statistics.objects.update_or_create(pk='permanent_inventory',defaults={
                'data':{'role':role,'phase':phase,'examined':examined}})
            next_update=time.monotonic()+5
    report('Reading directory',True)
    root = Path(config[ROLES[role]])
    if not root.is_dir() or root.resolve(strict=True) != root:
        raise ValueError(f'{role} directory is missing or unsafe: {root}')
    protection = protected(role, root) if role != 'raw' else (set(), set())
    exact, album_prefixes = protection
    patterns = exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    def fail(error):
        raise error
    batch=[]
    stable=config['DISCOVERY_STABLE_SECONDS'] if role=='raw' else 0
    for folder, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        if stop.is_set():
            return False
        dirs[:] = [d for d in dirs if not excluded(d, patterns) and not (Path(folder)/d).is_symlink() and str((Path(folder)/d).relative_to(root)) not in album_prefixes]
        for name in names:
            if stop.is_set():
                return False
            if excluded(name, patterns) or Path(name).suffix.casefold() not in AUDIO_SUFFIXES:
                continue
            path = Path(folder)/name
            if str(path.relative_to(root)) in exact:
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                batch.append((path.relative_to(root).as_posix(),info))
                if len(batch)>=500:
                    observe_batch(role,root,batch,scan_id,stable,visited=visited)
                    examined+=len(batch)
                    report('Reading directory')
                    batch.clear()
    if batch:
        observe_batch(role,root,batch,scan_id,stable,visited=visited)
        examined+=len(batch)
    if stop.is_set():return False
    root_for(config,role)
    report('Checking unavailable paths',True)
    # Mark old roots and absent paths only after a complete scan; retain all historical jobs.
    absent=Location.objects.filter(role=role,present=True).exclude(root=str(root),last_scan=scan_id)
    # Page the indexed role/UUID sequence even when nearly everything
    # was seen. Never materialize an entire role in the application.
    candidates=absent
    if visited:
        candidates=absent.annotate(seen=RawSQL(
            f'(SELECT TRUE FROM pg_temp.{visited} v WHERE v.id = native_location.id)', []))
    cursor=None
    while True:
        if stop.is_set():return False
        page=candidates.filter(pk__gt=cursor) if cursor is not None else candidates
        fields=('pk','seen') if visited else ('pk',)
        records=list(page.order_by('pk').values_list(*fields)[:1000])
        if not records:break
        cursor=records[-1][0]
        ids=[record[0] for record in records if not visited or not record[1]]
        report('Checking unavailable paths')
        if not ids:continue
        if stop.is_set():return False
        rows=absent.filter(pk__in=ids)
        if role=='raw':
            root_for(config,role)
            rows.update(present=False,managed=False)
            continue
        # A path may have returned after walking its parent. Do not mark
        # anything absent until this page and the root have been rechecked.
        reasons={};returned=[]
        for pk,folder,relative in rows.values_list('pk','root','relative_path'):
            if stop.is_set():return False
            if folder!=str(root):
                reasons[pk]='root_changed'
                continue
            if is_protected(relative,protection):continue
            info,reason=inspect_path(root,relative,patterns)
            if info is None:reasons[pk]=reason
            else:returned.append((relative,info))
        root_for(config,role)
        if stop.is_set():return False
        if returned:observe_batch(role,root,returned,scan_id,0,visited=visited)
        if reasons:mark_absent(rows,reasons)
        report('Checking unavailable paths')
    if stop.is_set():return False
    root_for(config,role)
    report('Checking older adoption jobs',True)
    for _ in retire_stale(Job.objects.filter(location__role=role),stop,'Source observation no longer current'):
        if stop.is_set():return False
    return not stop.is_set()
