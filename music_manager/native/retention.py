"""No-overwrite durable hardlinks. Pending operations survive interrupted jobs."""
import hashlib
import os
import re
import stat
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
import psycopg
from django.db import transaction
from django.utils import timezone
from . import queue, identity, space
from .configuration import ROLES
from .discovery import path_key, signature, portable_signature, observation_matches
from .models import AudioAsset, FileOperation, Location, Track

def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()

_session = threading.local()


@contextmanager
def _advisory(value, shared=False):
    """One dedicated autocommit session per nested lock stack, never pooled."""
    key=int.from_bytes(hashlib.sha256(value.encode()).digest()[:8],'big',signed=True)
    acquire='SELECT pg_advisory_lock_shared(%s)' if shared else 'SELECT pg_advisory_lock(%s)'
    release='SELECT pg_advisory_unlock_shared(%s)' if shared else 'SELECT pg_advisory_unlock(%s)'
    label={'native-edition':'Waiting for another album operation',
           'native-track':'Waiting for another track operation',
           'native-destination':'Waiting for a file destination'}.get(value.partition(':')[0],
           'Waiting for a library lock')
    space.release_worker_connection()
    db=getattr(_session,'db',None)
    if db is None:
        with psycopg.connect(os.environ['DATABASE_URL'],autocommit=True,connect_timeout=10) as db:
            with space.activity(label):
                db.execute(acquire,(key,))
            _session.db=db
            try:
                yield
            finally:
                # Closing the dedicated session releases the outermost lock.
                del _session.db
        return
    with space.activity(label):
        db.execute(acquire,(key,))
    try:
        yield
    finally:
        if not db.execute(release,(key,)).fetchone()[0]:
            raise RuntimeError('PostgreSQL advisory lock ownership lost')


def resource_lock(value):
    return _advisory(value)


def safe_path(root,relative,create=False):
    root=Path(root)
    rel=Path(relative)
    if rel.is_absolute() or not rel.parts or '..' in rel.parts or root.resolve(strict=True)!=root:
        raise ValueError('Unsafe role-relative path')
    path=root/rel
    if create:
        folder=root
        for piece in rel.parts[:-1]:
            folder=folder/piece
            folder.mkdir(exist_ok=True)
            if folder.is_symlink() or not folder.is_dir():
                raise ValueError('Unsafe destination directory')
    if path.resolve(strict=False)!=path:
        raise ValueError('Unsafe path or symbolic link')
    return path

def component(value):
    s=re.sub(r'\s+',' ',re.sub(r'[\\/:*?"<>|\x00-\x1f]','_',str(value or '').strip())).strip(' .')
    if not s or s in ('.','..'):
        raise ValueError('Missing destination name')
    return s

def album_artist_name(edition):
    # One edition-level credit; never fall back to a recording/track artist.
    credit=edition.album_artist_credit.strip()
    if not credit:
        raise ValueError('Album artist is missing; resolve the edition before creating paths')
    return credit

def local_folder(edition):
    # Never change a local path when a sparse list gains another disc or a date.
    return component(edition.title) + ' [Local ' + str(edition.pk) + ']'


def target(track,ext,config=None,role=None):
    if config is not None:
        from . import naming
        rule=naming.policy(config,role)
        if rule['preset']=='custom':return naming.relative(track,ext,rule)
    edition=track.edition
    if edition.local_state:
        number = f'{track.disc}-{track.position:02d}'
        return str(Path(component(album_artist_name(edition))) / local_folder(edition) /
                   (number + ' - ' + component(track.title) + ext.lower()))
    if not re.match(r'^\d{4}(?:-|$)',edition.date):
        raise ValueError('Missing release year')
    artist=component(album_artist_name(edition))
    album=component(edition.title)+' ('+edition.date[:4]+')'
    number=str(track.position).zfill(2)
    if Track.objects.filter(edition=edition,disc__gt=1).exists():
        number=f'{track.disc}-{number}'
    return str(Path(artist)/album/(number+' - '+component(track.title)+ext.lower()))

def role_root(config,role):
    return Path(config[ROLES['pre-share' if role=='hold' else role]])


def workspace_root(config, *, create=False):
    """Private durable media workspace on the configured music volume.

    Unlike disposable /tmp scratch, these files are journaled, may be the
    only recoverable install bytes, and must support ordinary hardlinks and
    no-replace renames into permanent roles. Never put them in Jellyfin.
    """
    root=role_root(config,'pre-share')
    work=safe_path(root,'.mm-work')
    if create:
        try:
            work.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
    if os.path.lexists(work) and (work.is_symlink() or not work.is_dir()):
        raise ValueError('Private media workspace is not a safe directory')
    return work


def workspace_file(config, recorded, name, *, create=False):
    work=workspace_root(config)
    if str(work)!=recorded or Path(name).name!=name or not name.startswith('.mm-'):
        raise ValueError('Private media workspace or filename differs from recorded intent')
    if create:workspace_root(config,create=True)
    # Resolve against the configured pre-share root; absent workspace
    # bytes can be recovered only from another recorded verified path.
    # Never fall back to the old Jellyfin staging location.
    return safe_path(role_root(config,'pre-share'),str(Path(work.name)/name))

@transaction.atomic
def plan(job,source,role,relative,asset,config,track=None):
    row=queue.owned(job)
    root=role_root(config,role)
    key=path_key(role,root,relative)
    existing=FileOperation.objects.filter(job=row,resource_key=key).order_by('-created_at').first()
    if existing and existing.expected_sha256==asset.sha256 and existing.state in ('pending','done'):
        return existing
    if FileOperation.objects.filter(resource_key=key,state__in=['pending','conflict']).exists():
        raise ValueError('Another job has a pending operation for this destination')
    loc=Location.objects.filter(path_key=key).first()
    if loc and loc.track_id and track and loc.track_id!=track.pk:
        raise ValueError('Destination belongs to another track')
    return FileOperation.objects.create(job=row,resource_key=key,source=str(source),destination=str(root/relative),expected_sha256=asset.sha256,
        details={'role':role,'relative':relative,'root':str(root),'asset':str(asset.pk),'track':str(track.pk) if track else None})

def execute(job,op,config,source_override=None):
    details=op.details
    root=role_root(config,details['role'])
    if str(root)!=details['root']:
        raise ValueError('Destination settings changed; reconcile pending operation')
    path=safe_path(root,details['relative'],create=True)
    if str(path)!=op.destination:
        raise ValueError('Destination record mismatch')
    if not path.exists():
        if details['track']:
            # Refuse a conflicting numbered file in the album folder even if
            # its extension/metadata has not been resolved by adoption.
            prefix=path.name.split(' - ',1)[0]+' - '
            if any(p.name.startswith(prefix) and p!=path for p in path.parent.iterdir()):
                FileOperation.objects.filter(pk=op.pk,state='pending').update(state='conflict')
                raise ValueError('Another file occupies this track number; no overwrite performed')
        source=Path(source_override) if source_override is not None else Path(op.source)
        allowed=[Path(config[k]) for k in ROLES.values()]
        parent=next((r for r in allowed if source.is_relative_to(r)),None)
        if parent is None or safe_path(parent,str(source.relative_to(parent)))!=source:
            raise ValueError('Invalid operation source')
        if not stat.S_ISREG(source.lstat().st_mode) or digest(source)!=op.expected_sha256:
            raise ValueError('Source missing or changed before retention')
        try:
            os.link(source,path,follow_symlinks=False)
            # Ownership requires a successful no-replace installation by this
            # manager. A crash before recording this flag errs toward read-only.
            info=path.stat()
            details={**details,'manager_installed':True,'installed_signature':signature(info),'installed_portable_signature':portable_signature(info)}
            FileOperation.objects.filter(pk=op.pk,state='pending').update(details=details)
            fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
        except FileExistsError:
            pass
    if not stat.S_ISREG(path.lstat().st_mode) or digest(path)!=op.expected_sha256:
        # Release the reservation for known incompatible destinations, not ambiguous IO failures.
        FileOperation.objects.filter(pk=op.pk,state='pending').update(state='conflict')
        raise ValueError('Destination occupied by different audio; no overwrite performed')
    with transaction.atomic():
        queue.owned(job)
        asset=AudioAsset.objects.get(pk=details['asset'])
        now=timezone.now()
        info=path.stat()
        sig=signature(info)
        portable=portable_signature(info)
        loc,created=Location.objects.select_for_update().get_or_create(path_key=op.resource_key,defaults={'role':details['role'],'root':str(root),
            'relative_path':details['relative'],'signature':sig,'portable_signature':portable,'stable_since':now,'last_scan':uuid.uuid4()})
        if loc.track_id and details['track'] and str(loc.track_id)!=details['track']:
            raise ValueError('Existing destination belongs to another track')
        if not created and (not loc.present or not observation_matches(info,loc.signature,loc.portable_signature)):
            loc.generation+=1
            loc.managed=False
            loc.signature=sig
        loc.portable_signature=portable
        loc.asset=asset
        normalized=job.result.get('metadata_copies',{}).get(details['role'],{}) if 'metadata_copies' in job.result else job.result.get('metadata_copy',{})
        if normalized.get('asset')==str(asset.pk):loc.observed_tags=normalized.get('observed_tags',{})
        elif job.result.get('asset_id')==str(asset.pk):loc.observed_tags=(job.result.get('analysis') or {}).get('tags',{})
        loc.track_id=details['track']
        loc.present=True
        if op.state=='pending' and details.get('manager_installed') and observation_matches(info,details.get('installed_signature'),details.get('installed_portable_signature','')) and details['role'] in ('pre-share','jellyfin'):
            loc.managed=True
        loc.save()
        FileOperation.objects.filter(pk=op.pk).update(state='done')
        return loc

def retain(job,source,role,relative,asset,config,track=None):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media retention is disabled by startup configuration')
    root=role_root(config,role)
    from . import naming
    if track and role in naming.KEYS and naming.policy(config,role)['preset']=='custom':
        destination=safe_path(root,relative)
        folder=destination.parent
        prefix=str(folder.relative_to(root))+'/'
        with resource_lock('native-album-folder:'+str(folder)),resource_lock('native-destination:'+str(destination)):
            if Location.objects.filter(role=role,root=str(root),relative_path__startswith=prefix,present=True).exclude(track__edition_id=track.edition_id).exists():
                raise ValueError('Output folder contains another or unresolved edition')
            for parent in folder.parents:
                if parent==root:break
                if parent.is_dir() and any(p.is_file() for p in parent.iterdir()):
                    raise ValueError('Parent folder contains existing files; choose a non-overlapping layout')
            if folder.is_dir() and any(p.stem.casefold()==destination.stem.casefold() and p!=destination for p in folder.iterdir()):
                raise ValueError('Output filename collides with an existing file')
            return execute(job,plan(job,source,role,relative,asset,config,track),config,source_override=source)
    with resource_lock('native-destination:'+str(root/relative)):
        return execute(job,plan(job,source,role,relative,asset,config,track),config,source_override=source)

def reconciliation_barrier(shared=False):
    """Keep the shared worker lock through processing, exclusive for reconciliation."""
    return _advisory('native-reconcile-apply',shared)
