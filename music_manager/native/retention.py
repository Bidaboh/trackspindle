"""No-overwrite durable hardlinks. Pending operations survive interrupted jobs."""
import hashlib
import os
import re
import stat
import threading
import uuid
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
import psycopg
from django.db import transaction
from django.utils import timezone
from . import queue, identity, space, naming, worker_runtime
from .configuration import ROLES
from .discovery import path_key, signature, portable_signature, observation_matches
from .models import AudioAsset, Attempt, FileOperation, Job, Location, Track

def digest(path):
    with worker_runtime.timing('Verify file contents'), path.open('rb') as stream:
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
           'native-screening':'Waiting for current audio screening',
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


@contextmanager
def screening_guard(*digests):
    """Serialize classification writes and first installs without holding a transaction over file I/O."""
    with ExitStack() as locks:
        for digest_value in sorted(set(digests)):
            locks.enter_context(resource_lock('native-screening:' + digest_value))
        yield


@contextmanager
def worker_claim(job):
    """Bind helpers shared with paused staff recovery to this worker's claim."""
    db = getattr(_session, 'db', None)
    if db is None or not job.token or hasattr(_session, 'claim'):
        raise RuntimeError('Expected a worker reconciliation barrier and a single claim')
    _session.claim = (db, job.pk, job.token, job.attempts)
    try:
        yield
    finally:
        del _session.claim


@contextmanager
def claim_guard(job=None, *, operation=None, completed=False):
    """Fence short journal mutations. Never perform media I/O under this lock."""
    claim = getattr(_session, 'claim', None)
    if claim is None:
        if job is not None:
            raise RuntimeError('Missing worker claim')
        # Explicit staff recovery has its own paused/drained admission and
        # destination locks. It never borrows a token from an interrupted job.
        yield
        return
    db, pk, token, number = claim
    if (db is not getattr(_session, 'db', None) or
            (job is not None and job.pk != pk) or
            (operation is not None and operation.job_id != pk)):
        raise RuntimeError('Worker claim or barrier changed')
    with transaction.atomic():
        owner = Job.objects.select_for_update().filter(pk=pk, attempts=number)
        if completed:
            # Only post-commit removal of a verified redundant stage uses this.
            valid = (owner.filter(state='succeeded', token=None).exists() and
                     Attempt.objects.filter(job_id=pk, token=token, number=number, outcome='succeeded').exists())
        else:
            valid = owner.filter(state='running', token=token).exists()
        if not valid:
            raise RuntimeError('Worker no longer owns this attempt')
        # The outer dedicated, non-reconnecting session holds the shared
        # barrier until claim exit. Detect its loss even if the ORM is healthy.
        db.execute('SELECT 1').fetchone()
        yield


@contextmanager
def recovery_guard(job):
    """Lock the reviewed job first and invalidate selections with the journal write."""
    # Both checkbox and durable retries compare this timestamp. Each staff
    # write must advance it even if a later move or cancellation fails.
    revision = max(timezone.now(), job.updated_at + timedelta(microseconds=1))
    with transaction.atomic():
        if not Job.objects.filter(pk=job.pk, state=job.state, updated_at=job.updated_at).exclude(
                state='running').update(updated_at=revision):
            raise ValueError('The job changed during recovery. Inspect the file operation again.')
        yield
    job.updated_at = revision


def move_guard(operation):
    # A running worker is already ineligible for retry. Keep its existing
    # claim fence and never substitute staff admission for a stale claim.
    if getattr(_session, 'claim', None) is not None:
        return claim_guard(operation=operation)
    return recovery_guard(operation.job)


def require_claim(job=None, *, operation=None, completed=False):
    """Check after expensive work and before an irreversible filesystem action."""
    with claim_guard(job, operation=operation, completed=completed):
        pass
    space.release_worker_connection()


@contextmanager
def open_directory(path):
    """Pin the directory and refuse symlinks at every component."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Expected an absolute, canonical directory')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def entry_info(parent, name):
    """Only a genuinely absent leaf counts as free."""
    if not name or name in ('.', '..') or Path(name).name != name:
        raise ValueError('Invalid directory entry')
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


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
        rule=naming.policy(config,role)
        if rule['preset']=='custom':return naming.relative(track,ext,rule)
    edition=track.edition
    if edition.local_state:
        number = f'{track.disc}-{track.position:02d}'
        return str(Path(component(album_artist_name(edition))) / local_folder(edition) /
                   (number + ' - ' + component(track.title) + ext.lower()))
    artist=component(album_artist_name(edition))
    album=component(edition.title)+' ('+naming.folder_year(edition)+')'
    number=str(track.position).zfill(2)
    if Track.objects.filter(edition=edition,disc__gt=1).exists():
        number=f'{track.disc}-{number}'
    return str(Path(artist)/album/(number+' - '+component(track.title)+ext.lower()))


def placement(track):
    return {'edition':str(track.edition_id),'disc':track.disc,'position':track.position}


def recorded_layout(track,relative,details):
    # A later change to the role policy cannot reinterpret a reserved or
    # managed path. Older operations had no layout marker. Only recognize an
    # exact historical Legacy rendering, never arbitrary text before " - ".
    if details.get('layout') in ('legacy','custom'):
        return details['layout']
    try:
        if relative==target(track,Path(relative).suffix):
            return 'legacy'
    except ValueError:
        pass
    return 'custom'


class DestinationConflict(ValueError):
    """A known collision needs a placement decision, not another I/O attempt."""


def check_position(root,role,track,allowed):
    # A custom template can place the disc and track anywhere in a name.
    # Compare the catalog position across the entire role, including split albums.
    occupied=Location.objects.filter(role=role,root=str(root),present=True,
        track__edition_id=track.edition_id,track__disc=track.disc,track__position=track.position)
    if occupied.exclude(relative_path__in=[str(p.relative_to(root)) for p in allowed]).exists():
        raise DestinationConflict('Another file occupies this disc and track position')


def folder_prefix(prefix, *, relation=''):
    """Narrow descendants using the existing upper(path) trigram index.

    The second condition remains the exact case-sensitive boundary. Both
    lookups escape LIKE metacharacters and run under the database collation.
    """
    if prefix and not prefix.endswith('/'):
        raise ValueError('Expected a directory prefix')
    field = relation + 'relative_path'
    return {field+'__istartswith':prefix, field+'__startswith':prefix}


def check_target(root,role,path,track,layout,*,previous=None):
    """Check an actual destination while holding its album-folder lock."""
    folder=path.parent
    allowed={path}
    if previous is not None:
        allowed.add(previous)
    check_position(root,role,track,allowed)
    prefixes=()
    if layout=='legacy':
        prefixes=(f'{track.disc}-{track.position:02d} - ',)
        if track.disc==1:prefixes+=(f'{track.position:02d} - ',)
        if not path.name.startswith(prefixes):
            raise DestinationConflict('Numbered destination differs from the recorded track position')
    else:
        # A longer replacement extension can exceed the custom component limit.
        naming.part(path.name)
        prefix=str(folder.relative_to(root))+'/'
        if Location.objects.filter(role=role,root=str(root),present=True,
                **folder_prefix(prefix)).exclude(track__edition_id=track.edition_id).exists():
            raise DestinationConflict('Output folder contains another or unresolved edition')
        for parent in folder.parents:
            if parent==root:break
            if parent.is_dir() and any(p.is_file() for p in parent.iterdir()):
                raise DestinationConflict('Parent folder contains existing files. Choose a non-overlapping layout.')
    if folder.is_dir():
        stem=path.stem.casefold()
        for sibling in folder.iterdir():
            if sibling not in allowed and (sibling.stem.casefold()==stem or sibling.name.startswith(prefixes)):
                raise DestinationConflict('Output filename or track number collides with an existing file')


def role_root(config,role):
    return Path(config[ROLES['pre-share' if role=='hold' else role]])


def authorize_install(root,role,relative):
    """A long metadata or digest pass may outlive a settings change."""
    from .configuration import effective
    current=effective()
    if not current['MEDIA_WRITE_ENABLED'] or role_root(current,role)!=root:
        raise ValueError('Retention settings changed before installation')
    naming.require_discoverable(relative,current)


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
    details={'kind':'hardlink','role':role,'relative':relative,'root':str(root),'asset':str(asset.pk),'track':str(track.pk) if track else None}
    if track:
        naming.require_discoverable(relative,config)
        details.update(layout=naming.policy(config,role)['preset'],placement=placement(track))
    return FileOperation.objects.create(job=row,resource_key=key,source=str(source),destination=str(root/relative),expected_sha256=asset.sha256,
        details=details)

def execute(job,op,config,source_override=None):
    if op.job_id != job.pk or op.state not in ('pending','done'):
        raise ValueError('Hardlink does not belong to this job')
    details=op.details
    root=role_root(config,details['role'])
    if str(root)!=details['root']:
        raise ValueError('Destination settings changed; reconcile pending operation')
    path=safe_path(root,details['relative'])
    if str(path)!=op.destination or op.resource_key!=path_key(details['role'],root,details['relative']):
        raise ValueError('Destination record mismatch')
    present=path.exists()
    if details['track']:
        track=Track.objects.get(pk=details['track'])
        if 'placement' in details and details['placement']!=placement(track):
            raise ValueError('Recorded track position changed before retention')
        if Location.objects.filter(path_key=op.resource_key,track__isnull=False).exclude(track=track).exists():
            raise ValueError('Destination belongs to another track')
        if present:
            # Registration after an interrupted link must respect the original
            # placement without applying a new naming policy or exclusions.
            check_position(root,details['role'],track,{path})
        else:
            naming.require_discoverable(details['relative'],config)
            layout=recorded_layout(track,details['relative'],details)
            check_target(root,details['role'],path,track,layout)
    if not present:
        source=Path(source_override) if source_override is not None else Path(op.source)
        allowed=[Path(config[k]) for k in ROLES.values()]
        parent=next((r for r in allowed if source.is_relative_to(r)),None)
        if parent is None or safe_path(parent,str(source.relative_to(parent)))!=source:
            raise ValueError('Invalid operation source')
        if not stat.S_ISREG(source.lstat().st_mode) or digest(source)!=op.expected_sha256:
            raise ValueError('Source missing or changed before retention')
        if details['track']:
            authorize_install(root,details['role'],details['relative'])
        require_claim(job, operation=op)
        safe_path(root,details['relative'],create=True)
        try:
            os.link(source,path,follow_symlinks=False)
            # Ownership requires a successful no-replace installation by this
            # manager. A crash before recording this flag errs toward read-only.
            info=path.stat()
            details={**details,'manager_installed':True,'installed_signature':signature(info),'installed_portable_signature':portable_signature(info)}
            with claim_guard(job, operation=op):
                if op.state=='pending' and not FileOperation.objects.filter(
                        pk=op.pk,job=job,state='pending').update(details=details,updated_at=timezone.now()):
                    raise ValueError('Hardlink intent changed during installation')
        except FileExistsError:
            pass
    if not stat.S_ISREG(path.lstat().st_mode) or digest(path)!=op.expected_sha256:
        # Release the reservation for known incompatible destinations, not ambiguous IO failures.
        with claim_guard(job, operation=op):
            FileOperation.objects.filter(pk=op.pk,job=job,state='pending').update(state='conflict',updated_at=timezone.now())
        raise ValueError('Destination occupied by different audio; no overwrite performed')
    # Recovery may follow a successful link and interrupted parent sync.
    with open_directory(path.parent) as parent_fd:
        os.fsync(parent_fd)
    with claim_guard(job, operation=op):
        from .association_guard import fence
        fence()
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
        if not FileOperation.objects.filter(pk=op.pk,job=job,state=op.state).update(state='done',updated_at=now):
            raise ValueError('Hardlink intent changed before registration')
        if details['track']:
            from .identity_progress import permanent_audio
            permanent_audio(job,loc)
        return loc

def retain(job,source,role,relative,asset,config,track=None):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media retention is disabled by startup configuration')
    root=role_root(config,role)
    if track:
        destination=safe_path(root,relative)
        with resource_lock('native-album-folder:'+str(destination.parent)),resource_lock('native-destination:'+str(destination)):
            naming.require_discoverable(relative,config)
            check_target(root,role,destination,track,naming.policy(config,role)['preset'])
            return execute(job,plan(job,source,role,relative,asset,config,track),config,source_override=source)
    with resource_lock('native-destination:'+str(root/relative)):
        return execute(job,plan(job,source,role,relative,asset,config,track),config,source_override=source)

def reconciliation_barrier(shared=False):
    """Keep the shared worker lock through processing, exclusive for reconciliation."""
    return _advisory('native-reconcile-apply',shared)
