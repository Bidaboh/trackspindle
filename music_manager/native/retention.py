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


def _pending_siblings(root, role, folder, track, operation, unknown):
    """Only registration of links already made may tolerate other proven pending links."""
    from .upgrades import _verified_file
    paths = {**unknown, Path(operation.destination): operation.resource_key}
    ops = list(FileOperation.objects.filter(resource_key__in=paths.values(),state__in=['pending','conflict']))
    pending = {op.resource_key:op for op in ops}
    if (len(ops)!=len(paths) or set(pending)!=set(paths.values())
            or pending[operation.resource_key].pk!=operation.pk
            or Location.objects.filter(path_key__in=unknown.values(),present=True).exists()):
        raise DestinationConflict('Unverified sibling audio. Inspect pending links and reconcile the folder.')
    tracks = {str(t.pk): t for t in Track.objects.filter(edition_id=track.edition_id,
              pk__in=[op.details.get('track') for op in ops])}
    assets = {str(a.pk):a.sha256 for a in AudioAsset.objects.filter(
              pk__in=[op.details.get('asset') for op in ops]).only('sha256')}
    positions = set()
    with open_directory(folder) as fd:
        observations = {}
        for path,key in paths.items():
            op = pending[key]
            d = op.details
            sibling = tracks.get(d.get('track'))
            if (op.state!='pending' or d.get('kind')!='hardlink' or d.get('manager_installed') is not True
                    or d.get('role')!=role or d.get('root')!=str(root) or op.destination!=str(path)
                    or d.get('relative')!=str(path.relative_to(root)) or path.parent!=folder
                    or not sibling or d.get('placement')!=placement(sibling)
                    or (sibling.disc,sibling.position) in positions
                    or assets.get(d.get('asset'))!=op.expected_sha256):
                raise DestinationConflict('Pending album links lack distinct verified placements. Inspect both operations.')
            positions.add((sibling.disc,sibling.position))
            info = _verified_file(fd, path.name, op.expected_sha256)
            if not observation_matches(info,d.get('installed_signature'),d.get('installed_portable_signature')):
                raise DestinationConflict('Pending sibling link identity changed. Inspect the original operation.')
            observations[path.name]=info
        if not os.path.samestat(os.fstat(fd), folder.lstat()):
            raise DestinationConflict('Album folder changed during registration.')
        return observations


def check_album_folder(root, role, folder, track, allowed, *, recovery=None, config=None, collision=None):
    """Inspect each entry once per decision. No directory decision survives a later hash."""
    from .discovery import AUDIO_SUFFIXES, excluded_path, exclusion_patterns
    from .configuration import effective
    prefix = str(folder.relative_to(root)) + '/'
    members = Location.objects.filter(role=role, root=str(root), present=True, **folder_prefix(prefix))
    known = {}
    for key, edition, asset, sig, portable in members.values_list(
            'relative_path','track__edition_id','asset_id','signature','portable_signature'):
        if edition != track.edition_id:
            raise DestinationConflict('Output folder contains another or unresolved edition')
        if asset:
            known[key] = (sig, portable)
    unknown = {}
    if folder.is_dir():
        directory = folder.lstat()
        if not stat.S_ISDIR(directory.st_mode):
            raise DestinationConflict('Album folder changed or is unsafe.')
        patterns = exclusion_patterns((config or effective())['DISCOVERY_EXCLUDE_GLOBS'])
        for entry in folder.iterdir():
            if entry in allowed:
                continue
            audio = entry.suffix.casefold() in AUDIO_SUFFIXES
            key = str(entry.relative_to(root))
            if audio and excluded_path(key,patterns):
                raise DestinationConflict('Excluded album audio. Review discovery exclusions or hidden names before rescanning.')
            if collision and collision(entry):
                raise DestinationConflict('Output filename or track number collides with an existing file')
            if not audio:
                continue
            observation = known.get(key)
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or not observation or not observation_matches(info, *observation):
                if not recovery or observation or not stat.S_ISREG(info.st_mode):
                    raise DestinationConflict('Unverified album audio. Reconcile the folder before adding tracks.')
                unknown[entry] = path_key(role,root,key)
        observations = _pending_siblings(root,role,folder,track,recovery,unknown) if unknown else {}
        current = folder.lstat()
        if signature(directory)!=signature(current) or directory.st_ctime_ns!=current.st_ctime_ns:
            raise DestinationConflict('Album folder changed during inspection.')
        if observations:
            observations[''] = current
        return observations
    return {}


def check_target(root,role,path,track,layout,*,previous=None,config=None):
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
        for parent in folder.parents:
            if parent==root:break
            if parent.is_dir() and any(p.is_file() for p in parent.iterdir()):
                raise DestinationConflict('Parent folder contains existing files. Choose a non-overlapping layout.')
    stem=path.stem.casefold()
    check_album_folder(root, role, folder, track, allowed, config=config,
        collision=lambda sibling: sibling.stem.casefold()==stem or sibling.name.startswith(prefixes))


def role_root(config,role):
    return Path(config[ROLES['pre-share' if role=='hold' else role]])


def authorize_install(root,role,relative,*,previous=None):
    """A long metadata or digest pass may outlive a settings change."""
    from .configuration import effective
    current=effective()
    if not current['MEDIA_WRITE_ENABLED'] or role_root(current,role)!=root:
        raise ValueError('Retention settings changed before installation')
    naming.require_discoverable(relative,current)
    if previous is not None and previous != relative:
        naming.require_discoverable(previous,current)
    return current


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
    if track:
        from .placement_proof import require_uncontested
        require_uncontested(track.pk, asset.pk, row.result.get('asset_id'))
    root=role_root(config,role)
    key=path_key(role,root,relative)
    existing=FileOperation.objects.filter(job=row,resource_key=key).order_by('-created_at').first()
    if existing and existing.expected_sha256==asset.sha256 and existing.state=='pending':
        if (existing.details.get('kind','hardlink') != 'hardlink'
                or existing.details.get('asset') != str(asset.pk)
                or existing.details.get('track') != (str(track.pk) if track else None)):
            raise ValueError('Pending hardlink belongs to a different placement or operation')
        return existing
    if FileOperation.objects.filter(resource_key=key,state__in=['pending','conflict']).exists():
        raise ValueError('Another job has a pending operation for this destination')
    loc=Location.objects.filter(path_key=key).first()
    if loc and loc.track_id and track and loc.track_id!=track.pk:
        raise ValueError('Destination belongs to another track')
    details={'kind':'hardlink','role':role,'relative':relative,'root':str(root),'asset':str(asset.pk),'track':str(track.pk) if track else None}
    if (existing and existing.state == 'done' and existing.expected_sha256 == asset.sha256
            and all(existing.details.get(k) == details[k] for k in ('role','root','relative','asset','track'))):
        details['supersedes'] = str(existing.pk)
    if track:
        naming.require_discoverable(relative,config)
        details.update(layout=naming.policy(config,role)['preset'],placement=placement(track))
    return FileOperation.objects.create(job=row,resource_key=key,source=str(source),destination=str(root/relative),expected_sha256=asset.sha256,
        details=details)

def execute(job,op,config,source_override=None):
    if op.job_id != job.pk or op.state != 'pending' or op.details.get('kind','hardlink') != 'hardlink':
        raise ValueError('Hardlink does not belong to this job')
    details=op.details
    root=role_root(config,details['role'])
    if str(root)!=details['root']:
        raise ValueError('Destination settings changed; reconcile pending operation')
    path=safe_path(root,details['relative'])
    if str(path)!=op.destination or op.resource_key!=path_key(details['role'],root,details['relative']):
        raise ValueError('Destination record mismatch')
    try:
        path.lstat()
        present=True
    except FileNotFoundError:
        present=False
    siblings={}
    if details['track']:
        from .placement_proof import require_uncontested
        require_uncontested(details['track'], details['asset'], job.result.get('asset_id'))
        track=Track.objects.get(pk=details['track'])
        if 'placement' in details and details['placement']!=placement(track):
            raise ValueError('Recorded track position changed before retention')
        if Location.objects.filter(path_key=op.resource_key,track__isnull=False).exclude(track=track).exists():
            raise ValueError('Destination belongs to another track')
        if present:
            # Registration after an interrupted link must respect the original
            # placement without applying a new naming policy or exclusions.
            check_position(root,details['role'],track,{path})
            siblings=check_album_folder(root,details['role'],path.parent,track,{path},recovery=op,config=config)
        else:
            naming.require_discoverable(details['relative'],config)
            layout=recorded_layout(track,details['relative'],details)
    if not present:
        source=Path(source_override) if source_override is not None else Path(op.source)
        allowed=[Path(config[k]) for k in ROLES.values()]
        parent=next((r for r in allowed if source.is_relative_to(r)),None)
        if parent is None or safe_path(parent,str(source.relative_to(parent)))!=source:
            raise ValueError('Invalid operation source')
        if details['track']:
            authorize_install(root,details['role'],details['relative'])
        require_claim(job, operation=op)
        safe_path(root,details['relative'],create=True)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with open_directory(source.parent) as src, open_directory(path.parent) as dst, os.fdopen(
                os.open(source.name, flags, dir_fd=src), 'rb') as stream:
            original = os.fstat(stream.fileno())
            if (not stat.S_ISREG(original.st_mode)
                    or hashlib.file_digest(stream, 'sha256').hexdigest() != op.expected_sha256
                    or signature(os.fstat(stream.fileno())) != signature(original)):
                raise ValueError('Source missing or changed before retention')
            if details['track']:
                current=authorize_install(root,details['role'],details['relative'])
                check_target(root,details['role'],path,track,layout,config=current)
            require_claim(job, operation=op)
            from .metadata import require_stage_source
            require_stage_source(job, op, config, source, original)
            if (os.fstat(stream.fileno()).st_ctime_ns != original.st_ctime_ns
                    or not os.path.samestat(os.fstat(dst), path.parent.lstat())
                    or not os.path.samestat(os.fstat(src), source.parent.lstat())
                    or signature(source.lstat()) != signature(original)):
                raise ValueError('Source or destination changed before link')
            try:
                os.link(source.name, path.name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
            except FileExistsError:
                pass  # Compare as an existing file. No new installation receipt.
            else:
                info = entry_info(dst, path.name)
                if (info is None or not os.path.samestat(original, info)
                        or signature(info) != signature(original)
                        or not os.path.samestat(info, path.lstat())):
                    raise ValueError('Cannot establish hardlink identity. Preserve the operation.')
                details = {**details, 'manager_installed': True, 'installed_signature': signature(info),
                           'installed_portable_signature': portable_signature(info)}
                with claim_guard(job, operation=op):
                    if not FileOperation.objects.filter(pk=op.pk, job=job, state='pending',
                            details=op.details).update(details=details, updated_at=timezone.now()):
                        raise ValueError('Hardlink intent changed during installation')
                op.details = details
    observed = path.lstat()
    if not stat.S_ISREG(observed.st_mode) or digest(path)!=op.expected_sha256:
        # Release the reservation for known incompatible destinations, not ambiguous IO failures.
        with claim_guard(job, operation=op):
            FileOperation.objects.filter(pk=op.pk,job=job,state='pending').update(state='conflict',updated_at=timezone.now())
        raise ValueError('Destination occupied by different audio; no overwrite performed')
    # Recovery may follow a successful link and interrupted parent sync.
    with open_directory(path.parent) as parent_fd:
        for name, before in siblings.items():
            after=entry_info(parent_fd,name) if name else os.fstat(parent_fd)
            if not after or signature(after)!=signature(before) or after.st_ctime_ns!=before.st_ctime_ns:
                raise DestinationConflict('Pending album links changed before registration.')
        os.fsync(parent_fd)
    with claim_guard(job, operation=op):
        from .association_guard import fence
        fence()
        asset=AudioAsset.objects.get(pk=details['asset'], sha256=op.expected_sha256)
        now=timezone.now()
        info=path.lstat()
        if signature(info) != signature(observed) or info.st_ctime_ns != observed.st_ctime_ns:
            raise ValueError('Destination changed during hardlink registration')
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
        if details.get('manager_installed') is True and observation_matches(info,details.get('installed_signature'),details.get('installed_portable_signature','')) and details['role'] in ('pre-share','jellyfin'):
            loc.managed=True
        loc.save()
        if not FileOperation.objects.filter(pk=op.pk,job=job,state='pending',details=details).update(state='done',updated_at=now):
            raise ValueError('Hardlink intent changed before registration')
        if details['track']:
            from .placement_proof import inherit
            inherit([(details['track'], job.result.get('asset_id'), asset.pk)])
            from .identity_progress import permanent_audio
            permanent_audio(job,loc)
        return loc

def edition_sibling(folder,edition_id):
    suffix=' [Edition '+str(edition_id)+']'
    stem=folder.name.encode()[:240-len(suffix)].decode('utf-8','ignore').rstrip(' .')
    if not stem:
        raise DestinationConflict('No safe album name for a separate edition.')
    return folder.with_name(naming.part(stem+suffix))


def _fresh_folder(root,role,base,track,config):
    """Choose only for a new installation, under the original folder lock."""
    if track.edition.local_state or role not in ('pre-share','jellyfin'):
        return base
    rule=naming.policy(config,role)
    if rule['preset']=='custom' and '{edition_id}' in rule['folder']:
        return base
    sibling=edition_sibling(base,track.edition_id)
    locations=Location.objects.filter(root=str(root),role=role,present=True)
    def members(folder):
        return locations.filter(**folder_prefix(str(folder.relative_to(root))+'/'))
    original=members(base)
    owners=set(original.values_list('track__edition_id',flat=True).distinct()[:2])
    detached = False
    if None in owners or len(owners)>1:
        from .edition_reconciliation import protected_singleton
        detached = owners=={None} and protected_singleton(original,root,base,track)
        if not detached:
            raise DestinationConflict('Album folder has unresolved or mixed placements. Reconcile it before retrying.')
    separated=members(sibling).filter(track__edition_id=track.edition_id,managed=True).exists()
    active=FileOperation.objects.filter(state__in=['pending','conflict'],details__role=role,
                                         details__root=str(root))
    if active.filter(destination__startswith=str(sibling)+'/').exists():
        raise DestinationConflict('A separate edition folder has an unfinished operation. Resolve that operation first.')
    if track.edition_id in owners:
        if separated:
            raise DestinationConflict('This edition already occupies both album folders. Reconcile before retrying.')
        return base
    if not owners and not separated:
        return base
    # Never bypass a protected operation, including a sibling track whose
    # interrupted link has no registered location yet.
    if active.filter(destination__startswith=str(base)+'/').exists():
        raise DestinationConflict('Album folder has a pending or conflicted operation.')
    if owners and not detached:
        # An adopted, missing, mixed or stale album is not a safe trigger
        # for automatic disambiguation. Verify every registered observation.
        representative=None
        for item in original.select_related('track'):
            path=safe_path(root,item.relative_path)
            try:
                info=path.lstat()
            except FileNotFoundError:
                info=None
            if (not item.managed or not item.asset_id or path.parent!=base or info is None
                    or not stat.S_ISREG(info.st_mode)
                    or not observation_matches(info,item.signature,item.portable_signature)):
                raise DestinationConflict('Another edition has unverified files. Reconcile the album folder.')
            representative=item.track
        if not representative:
            raise DestinationConflict('Album folder changed during placement.')
        check_album_folder(root,role,base,representative,set(),config=config)
    return sibling


@contextmanager
def fresh_destination(root,role,relative,track,config):
    """Preflight and install both repeat the same locked, no-overwrite check."""
    base=safe_path(root,relative).parent
    with ExitStack() as locks:
        locks.enter_context(resource_lock('native-album-folder:'+str(base)))
        folder=_fresh_folder(root,role,base,track,config)
        if folder!=base:
            locks.enter_context(resource_lock('native-album-folder:'+str(folder)))
            target_folder=safe_path(root,str(folder.relative_to(root)))
            if target_folder.exists() and (not target_folder.is_dir() or (
                    any(target_folder.iterdir()) and not Location.objects.filter(
                        role=role,root=str(root),present=True,managed=True,track__edition_id=track.edition_id,
                        **folder_prefix(str(folder.relative_to(root))+'/')).exists())):
                raise DestinationConflict('Separate edition folder contains unverified files.')
        relative=str((folder/Path(relative).name).relative_to(root))
        destination=safe_path(root,relative)
        locks.enter_context(resource_lock('native-destination:'+str(destination)))
        naming.require_discoverable(relative,config)
        check_target(root,role,destination,track,naming.policy(config,role)['preset'],config=config)
        key=path_key(role,root,relative)
        if FileOperation.objects.filter(resource_key=key,state__in=['pending','conflict']).exists():
            raise DestinationConflict('Another operation has reserved this destination.')
        if os.path.lexists(destination):
            raise DestinationConflict('Destination already exists. Reconcile this file before installing.')
        yield relative


def retain(job,source,role,relative,asset,config,track=None):
    if not config['MEDIA_WRITE_ENABLED']:
        raise ValueError('Media retention is disabled by startup configuration')
    root=role_root(config,role)
    if track:
        with fresh_destination(root,role,relative,track,config) as chosen:
            return execute(job,plan(job,source,role,chosen,asset,config,track),config,source_override=source)
    with resource_lock('native-destination:'+str(root/relative)):
        return execute(job,plan(job,source,role,relative,asset,config,track),config,source_override=source)

def reconciliation_barrier(shared=False):
    """Keep the shared worker lock through processing, exclusive for reconciliation."""
    return _advisory('native-reconcile-apply',shared)
