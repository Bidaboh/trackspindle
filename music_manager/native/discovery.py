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
from django.db.models import F, Q
from django.utils import timezone
from .configuration import ROLES
from .models import Event, Location, PlacementReturn, Job, Edition, PermanentChange, Publication, Statistics
from .queue import blocked_scratch_adoption, retire_stale

AUDIO_SUFFIXES = frozenset('.flac .mp3 .aif .aiff .aifc .wav .wave .m4a .m4b .aac .alac .ogg .oga .opus .ape .wv .wma .mpc .dsf .dff .ac3 .mka .amr .au'.split())

def signature(info):
    return hashlib.sha256(f'{info.st_size}:{info.st_mtime_ns}:{info.st_ino}:{info.st_dev}'.encode()).hexdigest()

def portable_signature(info):
    # Device numbers can be assigned differently after a remount/reboot.
    # Keep size, nanosecond mtime and inode as ordinary observation evidence.
    return hashlib.sha256(f'{info.st_size}:{info.st_mtime_ns}:{info.st_ino}'.encode()).hexdigest()

def observation_matches(info, recorded, portable=''):
    return signature(info)==recorded or bool(portable and portable_signature(info)==portable)


class UnrepresentablePath(ValueError):
    """An inventory cannot prove completeness until a name is corrected."""


def path_key(role, root, relative):
    try:
        key = '\0'.join((role, str(root), relative)).encode('utf-8')
    except UnicodeEncodeError:
        # Non-walk callers must never alias two distinct byte names by
        # dropping invalid bytes or substituting a replacement character.
        raise UnrepresentablePath(
            f'Cannot index {role} path {ascii(str(root))} / {ascii(relative)} as UTF-8.'
        ) from None
    return hashlib.sha256(key).hexdigest()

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


class InventoryNames:
    """Skip unreadable components, saving valid siblings before reporting failure."""
    def __init__(self, role, root):
        self.role = role
        self.root = root
        self.count = 0
        self.first = ''

    def readable(self, folder, name):
        if name.isascii():
            return True
        try:
            name.encode('utf-8')
            return True
        except UnicodeEncodeError:
            self.count += 1
            if not self.first:
                # POSIX surrogateescape round-trips the exact bytes. Only
                # ASCII diagnostics may cross into PostgreSQL or the logs.
                parent = Path(folder).relative_to(self.root).as_posix()
                raw = os.fsencode(name)
                self.first = f'{raw!r} in {ascii(parent)} (name bytes in hex {raw.hex()})'
            return False

    def directories(self, folder, dirs, patterns, protected=()):
        for name in dirs:
            path = Path(folder) / name
            if excluded(name, patterns) or path.is_symlink():
                continue
            if protected and str(path.relative_to(self.root)) in protected:
                continue
            if self.readable(folder, name):
                yield name

    def require_complete(self):
        if self.count:
            detail = 'The invalid name' if self.count == 1 else f'The first of {self.count} invalid names'
            raise UnrepresentablePath(
                f'{self.role} scan incomplete. Rename the affected files or directories '
                f'using UTF-8 and rescan. {detail} is {self.first}.'
            )


def excluded_path(relative,patterns):
    rel=Path(relative)
    if rel.is_absolute() or '..' in rel.parts or not rel.parts:
        raise ValueError('Unsafe recorded path')
    return (rel.suffix.casefold() not in AUDIO_SUFFIXES
            or any(excluded(part,patterns) for part in rel.parts))


def change(row,kind):
    return PermanentChange(location=row,kind=kind,generation=row.generation,signature=row.signature,
        portable_signature=row.portable_signature,previous_asset=row.asset_id,
        previous_track=row.track_id,was_managed=row.managed)


def invalidate_external(edition_ids):
    """Expire satisfaction immediately, even while automatic work or a profile is off.

    Keep the recorded destination, comparison proofs and installation history
    intact. Only another full comparison can confirm satisfaction again.
    """
    Publication.objects.filter(edition_id__in=edition_ids, state='external').update(
        state='incomplete', updated_at=timezone.now())


def _changed_locations(rows):
    tracks = {row.track_id for row in rows if row.track_id}
    if tracks:
        Edition.objects.filter(track__pk__in=tracks).update(publication_dirty=True)
    affected = {row.track_id for row in rows if row.track_id and row.role in ('pre-share', 'share')}
    if affected:
        invalidate_external(Edition.objects.filter(track__pk__in=affected).values('pk'))


@transaction.atomic
def mark_absent(rows,reasons):
    """Only scanner observations belong here, never deliberate manager moves."""
    from .association_guard import fence
    fence()
    locked=list(rows.filter(pk__in=reasons,present=True).select_for_update().order_by('pk')
                .only('id','role','generation','signature','portable_signature','track_id','asset_id','managed'))
    # Active exclusions prevent a file observation. They cannot establish
    # that a manager-owned file disappeared or that its ownership changed.
    skipped=[row for row in locked if row.managed and reasons[row.pk]=='excluded']
    if skipped:
        seen=set(PermanentChange.objects.filter(kind='managed_excluded',
            location_id__in=[row.pk for row in skipped],generation=F('location__generation'),
            signature=F('location__signature')).values_list('location_id',flat=True))
        PermanentChange.objects.bulk_create(
            [change(row,'managed_excluded') for row in skipped if row.pk not in seen],batch_size=500)
        _changed_locations([row for row in skipped if row.pk not in seen and row.role in ('pre-share','share')])
        locked=[row for row in locked if not (row.managed and reasons[row.pk]=='excluded')]
    if not locked:return 0
    PermanentChange.objects.bulk_create([change(row,reasons[row.pk]) for row in locked],batch_size=500)
    _changed_locations(locked)
    return Location.objects.filter(pk__in=[row.pk for row in locked]).update(
        present=False,managed=False,updated_at=timezone.now())


def _promote_adoptions(ids):
    # Only unresolved observations encountered by a full inventory become
    # prerequisites. Keep their job IDs, history, retry budget and deadlines.
    if not ids:
        return
    jobs = Job.objects.filter(pk__in=ids, kind='adopt')
    # Match the job lock order used by bulk retries. Keep historical
    # attempts blocked and record why the current job now needs a decision.
    unresolved = Q(blocking_adoption=False, state__in=['queued', 'failed']) | blocked_scratch_adoption()
    rows = list(jobs.filter(unresolved).select_for_update().order_by('pk').values_list('pk', 'state'))
    blocked = [pk for pk, state in rows if state == 'blocked']
    ordinary = [pk for pk, state in rows if state != 'blocked']
    if blocked:
        jobs.filter(pk__in=blocked).update(state='failed', blocking_adoption=True, updated_at=timezone.now())
        Event.objects.bulk_create([Event(job_id=pk, kind='adoption_required',
            message='Full inventory found the same file after a scratch space block. Retry or explicitly defer adoption.')
            for pk in blocked])
    if ordinary:
        jobs.filter(pk__in=ordinary).update(blocking_adoption=True, updated_at=timezone.now())


@transaction.atomic
def observe(role, root, relative, info, scan_id, stable_seconds, blocking_adoption=True, *, content_changed=False):
    if role!='raw':
        from .association_guard import fence
        fence()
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
            _changed_locations([row])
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
        if PlacementReturn.objects.filter(location=row,generation=row.generation,restored_at=None).exists():
            return
        job, inserted = Job.objects.get_or_create(location=row, generation=row.generation,
            kind='raw' if role == 'raw' else 'adopt', defaults={'signature': row.signature,'identification_scope':identification_scope(role,root,relative),'blocking_adoption':blocking_adoption,'priority':0})
        if (not inserted and blocking_adoption and job.kind == 'adopt'
                and (not job.blocking_adoption or job.state == 'blocked')):
            _promote_adoptions([job.pk])

@transaction.atomic
def observe_batch(role,root,entries,scan_id,stable_seconds,blocking_adoption=True, *, visited=None):
    """Batch unchanged observations and fresh paths; retain per-path generation fencing."""
    if role!='raw':
        from .association_guard import fence
        fence()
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
        held = set(PlacementReturn.objects.filter(location_id__in=[r.pk for r in eligible],
                   generation=F('location__generation'),restored_at=None).values_list('location_id',flat=True))
        eligible = [r for r in eligible if r.pk not in held]
        jobs = Job.objects.filter(location_id__in=[r.pk for r in eligible], kind=kind,
                                  generation=F('location__generation'))
        if kind == 'adopt' and blocking_adoption:
            records = list(jobs.values_list('location_id', 'pk', 'blocking_adoption', 'state'))
            existing = {item[0] for item in records}
            _promote_adoptions([pk for _, pk, blocking, state in records
                                if state == 'blocked' or (not blocking and state in ('queued', 'failed'))])
        else:
            existing = set(jobs.values_list('location_id', flat=True))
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


def recheck_raw_page(rows, root, config, patterns, stop, scan_id, stable, visited):
    """Inspect one unseen page outside locks. Commit only observations still current."""
    from .incremental import inspect_path, root_for

    fields = ('pk', 'root', 'relative_path', 'generation', 'signature')
    snapshot = {}
    returned = {}
    for pk, folder, relative, generation, sig in rows.values_list(*fields):
        if stop.is_set():
            return
        snapshot[pk] = (folder, relative, generation, sig)
        if folder == str(root):
            info, _ = inspect_path(root, relative, patterns)
            if info is not None:
                returned[pk] = (relative, info)
    # Permission or I/O failures above leave the entire page untouched.
    # Never inspect historical roots or use one for a new observation.
    if root_for(config, 'raw') != root:
        raise ValueError('Raw root changed during discovery.')
    if stop.is_set():
        return
    with transaction.atomic():
        locked = rows.order_by('pk').select_for_update().values_list(*fields)
        current = {pk for pk, folder, relative, generation, sig in locked
                   if snapshot.get(pk) == (folder, relative, generation, sig)}
        entries = [entry for pk, entry in returned.items() if pk in current]
        if entries:
            observe_batch('raw', root, entries, scan_id, stable, visited=visited)
        missing = current.difference(returned)
        if missing:
            rows.filter(pk__in=missing).update(present=False, managed=False, updated_at=timezone.now())


def full_scan(role, config, stop, scan_id, visited):
    from .incremental import blocked_directory, inspect_path, is_protected, protected, root_for, walk_error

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
    inventory_names = InventoryNames(role, root)
    patterns = exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    def fail(error):
        if role=='raw':raise error
        walk_error(root,error)
    batch=[]
    stable=config['DISCOVERY_STABLE_SECONDS'] if role=='raw' else 0
    for folder, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        if stop.is_set():
            return False
        dirs[:] = inventory_names.directories(folder, dirs, patterns, album_prefixes)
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
            except NotADirectoryError:
                if role=='raw' or not blocked_directory(root,path.parent):raise
                continue
            if stat.S_ISREG(info.st_mode) and inventory_names.readable(folder, name):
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
    inventory_names.require_complete()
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
            recheck_raw_page(rows, root, config, patterns, stop, scan_id, stable, visited)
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
