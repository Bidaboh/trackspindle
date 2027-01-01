"""Bounded rotating application log files, separate from permanent DB history."""
import errno
import logging
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

DIRECTORY=Path('/config/logs')
ACTIVE='application.log'
NAMES=(ACTIVE,)+tuple(f'{ACTIVE}.{i}' for i in range(1,11))
handler=None

# stderr is untrusted: use an exact grammar for recognized decoder messages.
# Strip process addresses and component indices; never return arbitrary input
# filenames, command lines, metadata, tracebacks, HTTP data or unknown text.
_AUDIO_COMPONENT = r'(?:flac|alac|aac|mp3(?:float)?|opus|vorbis|ape|wavpack|wmalossless|wmav[12]|wmapro|wmavoice|pcm_s(?:16|24|32)(?:le|be))'
_AUDIO_PREFIX = re.compile(r'\[(?:(?:aist#\d{1,5}:\d{1,5}/|dec:)?(' + _AUDIO_COMPONENT + r'))(?: @ 0x[0-9a-fA-F]{1,16})?\]\s*')
_AUDIO_FIXED = {
    'invalid sync code', 'invalid frame header', 'decode_frame() failed',
    'invalid residual', 'invalid CRC', 'CRC mismatch', 'invalid block size',
    'Invalid data found when processing input', 'Error while decoding stream',
    'Decoding error: Invalid data found when processing input',
    'Error processing packet in decoder: Invalid data found when processing input',
}
_AUDIO_NUMBERED = (
    re.compile(r'qlevel -?\d{1,4} not supported, maybe buggy stream'),
    re.compile(r'Task finished with error code: -?\d{1,10} \(Invalid data found when processing input\)'),
    re.compile(r'Terminating thread with return code -?\d{1,10} \(Invalid data found when processing input\)'),
)


_AUDIO_FAILURE_PREFIXES = ('Audio tool failed:', 'PCM precision analysis failed:',
                           'Chromaprint failed:', 'FFprobe failed:')
_FLAC_STRUCTURAL = {'invalid sync code', 'invalid frame header', 'invalid residual',
                    'invalid CRC', 'CRC mismatch', 'invalid block size'}


def audio_tool_failure(text):
    prefix = next((item for item in _AUDIO_FAILURE_PREFIXES if text.startswith(item)), None)
    if prefix is None:
        return None
    lines = text[len(prefix):].splitlines()
    safe = []
    hidden = len(lines) > 32
    for line in lines[:32]:
        line = line.strip()
        if not line:
            continue
        if line == 'Additional unrecognized decoder details withheld.':
            hidden = True
            continue
        components = []
        for _ in range(2):
            match = _AUDIO_PREFIX.match(line)
            if not match:
                break
            components.append(match[1])
            line = line[match.end():]
        if line in _AUDIO_FIXED or any(pattern.fullmatch(line) for pattern in _AUDIO_NUMBERED):
            label = '[' + components[-1] + '] ' if components else ''
            safe.append(label + line)
        else:
            hidden = True
    if not safe:
        return prefix[:-1] + '. Unrecognized decoder details withheld.'
    if hidden:
        safe.append('Additional unrecognized decoder details withheld.')
    # Do not split/truncate an accepted diagnostic mid-line.
    while len('\n'.join(safe)) > 1800:
        safe.pop(-2 if hidden else -1)
        if not hidden:
            hidden = True
            safe.append('Additional unrecognized decoder details withheld.')
    return prefix + '\n' + '\n'.join(safe)


def flac_damage_likely(value):
    """Advisory display only; never infer corruption from a filename or generic failure.

    A failed tool with explicit, allowlisted FLAC structural errors is strong
    evidence. A generic decode failure, timeout, permission error or FLACCheck
    authenticity verdict alone is not. No untrusted text is returned.
    """
    if not isinstance(value, str):
        return False
    projected = audio_tool_failure(value)
    return bool(projected and any(
        line.startswith('[flac] ') and line[len('[flac] '):] in _FLAC_STRUCTURAL
        for line in projected.splitlines()[1:]
    ))


def known_failure(text):
    """Summarize recognized runtime errors without displaying their arguments."""
    audio = audio_tool_failure(text)
    if audio is not None:
        return audio
    # PostgreSQL's DETAIL can contain the entire rejected row, including
    # arbitrary provider text. Only use known schema identifiers from the
    # primary message; never render DETAIL, keys, row values or SQL.
    first=text.splitlines()[0] if text else ''
    null=re.fullmatch(r'null value in column "([a-z][a-z0-9_]{0,62})" of relation "(native_[a-z0-9_]{1,56})" violates not-null constraint',first)
    if null:
        return f'Database rejected a missing required value: {null[2]}.{null[1]} (not-null constraint).'
    constraint=re.fullmatch(r'duplicate key value violates unique constraint "(native_[a-z0-9_]{1,56})"',first)
    if constraint:
        return f'Database rejected a duplicate value (unique constraint {constraint[1]}).'
    # The file paths are already shown separately in the job and operation
    # records. Do not parse or display any filename or exception arguments.
    if first.startswith('[Errno 1] Operation not permitted:'):
        if ' -> ' in text and '/.review-hold/' in text:
            return 'Review hold could not be hardlinked (errno 1). Check source ownership and effective read/write permission, including the ACL mask, and destination directory access. Retry after correcting access.'
        return 'Filesystem operation not permitted (errno 1). Check source and destination access, including hardlink permissions if applicable.'
    if first.startswith('[Errno 13] Permission denied:'):
        return 'Filesystem permission denied (errno 13). Check effective file and directory permissions and mount access.'
    return None


# Header, form, saved-setting and environment names used by this application.
# Match only assigned values. Do not withhold a path for containing a key name.
_CREDENTIAL_NAME = r"""(?:
    (?:[a-z0-9]+[_-])*(?:token|api[_-]?key|password[12]?|passwd|secret|secret[_-]key) |
    acoustid[_-](?:app|client|user)[_-]key | user[_-]key | credential |
    credential\.v1\.(?:acoustid(?:_user)?|discogs|creditsfm) |
    database_url | pgpassword | backup_signing_key | mm_restore | mm_erase |
    (?:proxy-)?authorization | (?:set-)?cookie | sessionid | csrfmiddlewaretoken | (?:x-)?csrftoken
)"""
_CREDENTIAL = re.compile(
    r"""(\b""" + _CREDENTIAL_NAME + r"""["']?[ \t]*[:=][ \t]*)
        (?:"(?:\\[^\r\n]|[^"\\\r\n])*(?:"|(?=\r|\n|\Z)) |
           '(?:\\[^\r\n]|[^'\\\r\n])*(?:'|(?=\r|\n|\Z)) |
           [^\s&,;]+)""", re.I | re.X)


def diagnostic(value):
    """Operational text for escaped UI output. Keep metadata policy separate."""
    if not value:
        return ''
    # Credentials can occur inside provider, transport or database failures.
    # Redact the value locally so nearby paths and error messages survive.
    text = re.sub(r'(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@', r'\1[redacted]@', str(value))
    text = re.sub(r'(?im)^([ \t]*(?:authorization|proxy-authorization|cookie|set-cookie):)[^\r\n]*',
                  r'\1 [redacted]', text)
    text = re.sub(r'-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)',
                  '[redacted private key]', text, flags=re.S)
    text = re.sub(r'(?i)(\b(?:basic|bearer)[ \t]+)[^\s"\',;]+', r'\1[redacted]', text)
    return _CREDENTIAL.sub(r'\1[redacted]', text)


# Persist reviewed event descriptions only. Never format arbitrary arguments,
# traceback text, exception messages, URLs or third-party log payloads.
EVENTS={
    'Discovery scan interrupted','Backup or statistics iteration failed',
    'Review source sweep interrupted','Full permanent inventory interrupted',
    'Online permanent inventory interrupted','Publication scheduling interrupted',
    'Raw discovery interrupted','Provider cache expiry interrupted',
    'Discovery control iteration interrupted','Could not confirm the exact attempt outcome',
    'Worker pool checkout delayed','Bulk retry maintenance interrupted',
    'Album metadata queue expansion failed','Metadata enrichment queue expansion failed',
    'Metadata request dispatch interrupted','Maintenance iteration failed',
    'Worker could not continue safely','Database restore failed',
    'Cannot update the backup directory index','Permanent path check did not complete',
}
DYNAMIC={
    'Job %s failed':'Job failed',
    'Bulk retry dispatch failed for %s':'Bulk retry dispatch failed',
    'Post-commit cleanup deferred for %s':'Post commit cleanup deferred',
    'Attempt completed before worker cleanup failed for %s':'Worker cleanup deferred',
    'Could not record deferred cleanup for job %s':'Deferred cleanup recording failed',
    'Deferred %s stage cleanup after successful job %s':'Stage cleanup deferred',
    'Verified historical publication ownership from completed operation %s and matching final stage journal':'Historical publication ownership verified',
    'Cover unavailable for %s (%s)':'Cover unavailable',
    'Temporary upgraded archive remains: %s':'Temporary upgraded archive remains',
}
GENERIC='Other application event'
SAFE_EVENTS=EVENTS | set(DYNAMIC.values()) | {GENERIC}
LINE=re.compile(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (DEBUG|INFO|WARNING|ERROR|CRITICAL) MM1 ([A-Za-z ]+)(?: id=([0-9a-f-]{1,36}))?(?: exception=([A-Za-z_]\w{0,79}))?')


class EventFormatter(logging.Formatter):
    def format(self,record):
        template=record.msg if isinstance(record.msg,str) else ''
        message=template if template in EVENTS else DYNAMIC.get(template,GENERIC)
        if template in DYNAMIC and not template.startswith('Temporary') and isinstance(record.args,tuple) and record.args:
            identifier=str(record.args[0])
            if re.fullmatch('[0-9a-f-]{1,36}',identifier):
                message+=' id='+identifier
        if record.exc_info and record.exc_info[0]:
            kind=record.exc_info[0].__name__
            if re.fullmatch(r'[A-Za-z_]\w{0,79}',kind):
                message+=' exception='+kind
        level=record.levelname if record.levelname in ('DEBUG','INFO','WARNING','ERROR','CRITICAL') else 'INFO'
        return self.formatTime(record,'%Y-%m-%d %H:%M:%S')+' '+level+' MM1 '+message


def preview(data):
    rows=[]
    hidden=False
    for line in data.splitlines():
        match=LINE.fullmatch(line)
        if not match or match[3] not in SAFE_EVENTS:
            hidden=True
            continue
        rows.append(line.replace(' MM1 ',' ',1))
    if hidden:rows.insert(0,'Older or unrecognized log entries withheld.')
    return '\n'.join(rows)


@contextmanager
def _directory(*, create=False):
    # Pin /config before creating or opening its private logs child.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(DIRECTORY.parent, flags)
    try:
        if create:
            try:
                os.mkdir(DIRECTORY.name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        folder = os.open(DIRECTORY.name, flags, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(folder)
        if (info.st_uid != os.geteuid() or info.st_mode & 0o077
                or DIRECTORY.resolve(strict=True) != DIRECTORY
                or not os.path.samestat(info, DIRECTORY.lstat())):
            raise OSError('Unsafe application log directory')
        yield folder
    finally:
        os.close(folder)


def _inspect(folder, name, expected=None, *, legacy=False):
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    # Older handlers created ordinary 0666 & ~UMASK files inside 0700 logs.
    allowed = (0o600, 0o640, 0o644, 0o660, 0o664) if legacy else (0o600,)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) not in allowed
            or (expected is not None and not os.path.samestat(info, expected))):
        raise OSError('Unsafe application log entry')
    return info


@contextmanager
def _open_log(folder, name, *, append=False, legacy_info=None, exclusive=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= (os.O_WRONLY | os.O_APPEND) if append else os.O_RDONLY
    migrate = legacy_info is not None
    before = None
    if not exclusive:
        try:
            before = _inspect(folder, name, legacy_info, legacy=migrate)
        except FileNotFoundError:
            if not append:
                raise
    if before is None:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(name, flags, 0o600, dir_fd=folder)
    try:
        opened = os.fstat(fd)
        if before is not None and not os.path.samestat(before, opened):
            raise OSError('Application log changed while opening')
        current = _inspect(folder, name, opened, legacy=migrate)
        if migrate and stat.S_IMODE(current.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
            _inspect(folder, name, opened)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def private_log_reader():
    with _directory() as folder, _open_log(folder, ACTIVE) as fd:
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream


def _inventory(folder):
    # Preflight the entire rotation before changing any filenames.
    files = {}
    for name in NAMES:
        try:
            info = _inspect(folder, name, legacy=True)
        except FileNotFoundError:
            continue
        if stat.S_IMODE(info.st_mode) != 0o600:
            with _open_log(folder, name, legacy_info=info) as fd:
                info = os.fstat(fd)
        files[name] = info
    return files


def _rotate(folder, active):
    from .publication import _rename_exclusive
    files = _inventory(folder)
    _inspect(folder, ACTIVE, active)
    if NAMES[-1] in files:
        _inspect(folder, NAMES[-1], files[NAMES[-1]])
        os.unlink(NAMES[-1], dir_fd=folder)
    for index in range(len(NAMES)-2, -1, -1):
        source, target = NAMES[index:index+2]
        if source not in files:
            continue
        original = _inspect(folder, source, files[source])
        code = _rename_exclusive(folder, source, folder, target)
        if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            # Never overwrite a new occupant. An interrupted fallback leaves
            # two links, which further writes and expiry will refuse.
            os.link(source, target, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            for name in (source, target):
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                if info.st_nlink != 2 or not os.path.samestat(info, original):
                    raise OSError('Application log changed during rotation')
            os.unlink(source, dir_fd=folder)
        elif code:
            raise OSError(code, 'Application log rotation failed')
        _inspect(folder, target, original)


class PrivateRotatingHandler(logging.Handler):
    warning_at = 0

    def handleError(self, record):
        # Never dump the raw record or exception. Retry on the next event
        # or configuration pass without flooding the supervisor console.
        now = time.monotonic()
        if sys.stderr and now >= self.warning_at:
            self.warning_at = now + 60
            try:
                sys.stderr.write('Application log operation skipped. Check private directory and file ownership, links, permissions and space.\n')
            except (OSError, ValueError):
                pass

    def emit(self, record):
        try:
            data = (self.format(record) + '\n').encode('utf-8')
            with _directory() as folder:
                with _open_log(folder, ACTIVE, append=True) as fd:
                    current = os.fstat(fd)
                    if not current.st_size or current.st_size + len(data) < self.maxBytes:
                        self._append(folder, fd, data)
                        return
                    _rotate(folder, current)
                with _open_log(folder, ACTIVE, append=True, exclusive=True) as fd:
                    self._append(folder, fd, data)
        except Exception:
            self.handleError(record)

    @staticmethod
    def _append(folder, fd, data):
        _inspect(folder, ACTIVE, os.fstat(fd))
        if os.write(fd, data) != len(data):
            raise OSError('Incomplete application log write')

    def maintain(self, config):
        # logging.Handler.handle() holds this same lock throughout emit().
        self.acquire()
        try:
            self.maxBytes = config['LOG_MAX_BYTES']
            from .configuration import interval_maxima
            days = config['LOG_RETENTION_DAYS']
            if (config.get('invalid_log_retention') or type(days) is not int
                    or not 1 <= days <= interval_maxima()['LOG_RETENTION_DAYS']):
                return
            cutoff = time.time() - days * 86400
            with _directory(create=True) as folder:
                for name, info in _inventory(folder).items():
                    if name != ACTIVE and info.st_mtime < cutoff:
                        if _inspect(folder, name, info).st_mtime < cutoff:
                            os.unlink(name, dir_fd=folder)
        except (OSError, ValueError, RuntimeError, OverflowError):
            self.handleError(None)
        finally:
            self.release()


def configure(config):
    global handler
    if handler is None:
        handler=PrivateRotatingHandler()
        handler.setFormatter(EventFormatter())
        handler.maintain(config)
        logging.getLogger().addHandler(handler)
    else:
        handler.maintain(config)
