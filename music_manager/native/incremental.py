"""Online permanent reconciliation. Inventory is read-only; apply only changes
in bounded, rechecked batches under the worker reconciliation barrier.
No directory-mtime shortcut: in-place file changes need not change parent mtime.
"""
import os
import stat
import time
import uuid
from pathlib import Path
from django.db import connections
from django.db.models import Q
from . import discovery,retention,queue
from .configuration import ROLES
from .models import Control,Location,FileOperation,MaintenanceEvent,Job

ROLES_TO_SCAN=('pre-share','share','jellyfin')
BATCH=500

def protected(role,root):
    """Read path evidence only. Publication manifests can contain an entire album."""
    exact, prefixes = set(), set()
    local = Q(details__role=role, details__root=str(root))
    scope = local
    if role == 'share':
        scope |= Q(details__has_key='manifest')
    rows = (FileOperation.objects.filter(scope, state__in=['pending', 'conflict'])
            .annotate(local_path=local, has_manifest=Q(details__has_key='manifest'))
            .values_list('local_path', 'details__relative', 'details__old_relative',
                         'has_manifest', 'destination', 'details__old_directory'))
    for here, relative, previous, manifest, destination, old in rows.iterator(chunk_size=200):
        if here:
            exact.update(value for value in (relative, previous) if value)
        if manifest and role == 'share' and Path(destination).is_relative_to(root):
            # Keep the directory protected even for an incomplete manifest.
            for directory in (Path(destination), Path(old or destination)):
                if directory.is_relative_to(root):
                    prefixes.add(str(directory.relative_to(root)))
    return exact, prefixes


def is_protected(relative, protection):
    exact, prefixes = protection
    if relative in exact or relative in prefixes:
        return True
    if prefixes:
        # Check directory boundaries only, independent of the conflict count.
        parent = relative.rpartition('/')[0]
        while parent:
            if parent in prefixes:
                return True
            parent = parent.rpartition('/')[0]
    return False


def blocked_directory(root,folder):
    """Confirm ENOTDIR inside a readable, canonical library root.
    Never convert a root failure or an unconfirmed traversal error to absence.
    """
    if not folder.is_relative_to(root) or '..' in folder.parts or folder==root:
        return False
    with retention.open_directory(root) as opened:
        parent=root
        for component in folder.relative_to(root).parts:
            parent=parent/component
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return os.path.samestat(os.fstat(opened),root.lstat()) and root.resolve(strict=True)==root
    return False


def walk_error(root,error):
    # A directory can turn into a file after os.walk listed its parent.
    if isinstance(error,NotADirectoryError) and error.filename and blocked_directory(root,Path(error.filename)):
        return
    raise error


def inspect_path(root,relative,patterns):
    if discovery.excluded_path(relative,patterns):
        return None,'excluded'
    path=root/relative
    try:
        if path.resolve(strict=True)!=path:return None,'unsafe'
        info=path.lstat()
        return (info,'') if stat.S_ISREG(info.st_mode) else (None,'unsafe')
    except FileNotFoundError:
        return None,'missing'
    except NotADirectoryError:
        if blocked_directory(root,path.parent):return None,'unsafe'
        raise
    # Permission, IO and mount errors abort the scan, never imply absence.


def info_for(root,relative,patterns):
    return inspect_path(root,relative,patterns)[0]


def root_for(config,role):
    root=Path(config[ROLES[role]])
    if not root.is_dir() or root.resolve(strict=True)!=root:
        raise ValueError(f'Missing or unsafe {role} root: {root}')
    return root

def apply(role,root,relatives,config,patterns,scan_id,stop,allow_missing=False):
    """Re-stat after workers drain, not using a stale inventory snapshot."""
    if not relatives or stop.is_set():return 0
    connections.close_all()
    with retention.reconciliation_barrier():
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():return 0
        if stop.is_set() or not Control.objects.get(pk=1).adoption_scanned:return 0
        if root_for(config,role)!=root:raise ValueError('Permanent root changed')
        protection=protected(role,root)
        changed=0
        entries=[];missing={}
        keys={discovery.path_key(role,root,r):r for r in relatives}
        known=Location.objects.only('id','path_key','present','signature','portable_signature').in_bulk(keys,field_name='path_key')
        for key,relative in keys.items():
            if is_protected(relative,protection):continue
            current=known.get(key)
            info,reason=inspect_path(root,relative,patterns)
            if info is not None:
                if current is None or not current.present or not current.portable_signature or not discovery.observation_matches(info,current.signature,current.portable_signature):
                    entries.append((relative,info))
            elif allow_missing and current and current.present:
                missing[current.pk]=reason
        root_for(config,role)
        if entries:
            discovery.observe_batch(role,root,entries,scan_id,0,blocking_adoption=False)
            changed+=len(entries)
        if missing:
            changed+=discovery.mark_absent(Location.objects.filter(root=str(root),role=role),missing)
        if changed and known:
            previous=Job.objects.filter(kind='adopt',location_id__in=[row.pk for row in known.values()])
            for _ in queue.retire_stale(previous,stop,'Permanent observation no longer current'):
                pass
        return changed

def inventory(root,patterns,stop,*,role='permanent'):
    """Yield batches including directory-only traversal work for responsiveness."""
    def fail(exc):walk_error(root,exc)
    inventory_names = discovery.InventoryNames(role, root)
    batch=[];visited=0
    for folder,dirs,names in os.walk(root,followlinks=False,onerror=fail):
        if stop.is_set():return
        dirs[:] = inventory_names.directories(folder, dirs, patterns)
        visited+=1
        for name in names:
            if stop.is_set():return
            visited+=1
            if not discovery.excluded(name,patterns) and Path(name).suffix.casefold() in discovery.AUDIO_SUFFIXES:
                relative=(Path(folder)/name).relative_to(root).as_posix()
                info=info_for(root,relative,patterns)
                if info is not None and inventory_names.readable(folder, name):
                    batch.append((relative,info))
            if len(batch)>=BATCH or visited>=BATCH:
                yield batch;batch=[];visited=0
        if visited>=BATCH:
            yield batch;batch=[];visited=0
    if batch or visited:yield batch
    if not stop.is_set():
        inventory_names.require_complete()

def run(config,stop,event):
    """Report logical observations and actual elapsed time including waits."""
    started = time.monotonic()
    phases = {}
    previous = changed = 0
    work = _run(config, stop)
    while True:
        before = time.monotonic()
        try:
            row = next(work)
        except StopIteration:
            return
        now = time.monotonic()
        label = row['role'] + ' · ' + row['phase']
        phase = phases.setdefault(label, {'checks': 0, 'changes': 0, 'seconds': 0.0})
        phase['checks'] += row['examined'] - previous
        phase['changes'] += row['changed'] - changed
        phase['seconds'] += now - before
        previous, changed = row['examined'], row['changed']
        elapsed = now - started
        yield {**row, 'phases': phases, 'elapsed': round(elapsed, 1),
               'per_second': round(previous / elapsed, 1) if elapsed else 0}


def _run(config,stop):
    patterns=discovery.exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])
    scan_id=uuid.uuid4()
    examined=changed=0
    for role in ROLES_TO_SCAN:
        root=root_for(config,role)
        for entries in inventory(root,patterns,stop,role=role):
            if stop.is_set():return
            keys={discovery.path_key(role,root,r):(r,info) for r,info in entries}
            known=Location.objects.only('id','path_key','present','signature','portable_signature').in_bulk(keys,field_name='path_key')
            differences=[relative for key,(relative,info) in keys.items() if key not in known or not known[key].present or not known[key].portable_signature or not discovery.observation_matches(info,known[key].signature,known[key].portable_signature)]
            examined+=len(entries)
            changed+=apply(role,root,differences,config,patterns,scan_id,stop)
            yield {'role':role,'phase':'inventory','examined':examined,'changed':changed}
        # A complete inventory walk is required before checking missing paths.
        # Independently re-stat known present paths; do not infer absence from
        # inventory membership, since workers can install during the walk.
        cursor=None
        while not stop.is_set():
            rows=Location.objects.filter(role=role,root=str(root),present=True).order_by('pk')
            if cursor:rows=rows.filter(pk__gt=cursor)
            page=list(rows.values_list('pk','relative_path','signature','portable_signature')[:BATCH])
            if not page:break
            cursor=page[-1][0]
            differences=[]
            for _,relative,old_signature,portable in page:
                info=info_for(root,relative,patterns)
                if info is None or not portable or not discovery.observation_matches(info,old_signature,portable):differences.append(relative)
            examined+=len(page)
            changed+=apply(role,root,differences,config,patterns,scan_id,stop,allow_missing=True)
            yield {'role':role,'phase':'checking known paths','examined':examined,'changed':changed}
    if not stop.is_set():
        # Historical jobs remain; obsolete observations cannot be claimed.
        for _ in queue.retire_stale(Job.objects.filter(kind='adopt'),stop,'Permanent observation no longer current'):
            yield {'role':'all','phase':'retiring stale jobs','examined':examined,'changed':changed}
        if stop.is_set():return
        yield {'role':'all','phase':'complete','examined':examined,'changed':changed}

def config_key(config):
    return tuple(config[ROLES[r]] for r in ROLES_TO_SCAN)+(config['DISCOVERY_EXCLUDE_GLOBS'],)
