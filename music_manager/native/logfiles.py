"""Bounded rotating application log files, separate from permanent DB history."""
import logging
import re
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

DIRECTORY=Path('/config/logs')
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


def diagnostic(value):
    """Display projection only. Original stored evidence remains unchanged."""
    from .metadata_fields import safe_display
    if not value:return ''
    text=str(value)
    summary=known_failure(text)
    if summary:return summary
    if (len(text)>2000 or not text.isprintable() or
            re.search(r'(?i)(?:\b(?:basic|bearer)\s+\S+|\b(?:password|secret|token|api[_ -]?key)\b|'
                      r'\w+://|[?&]\w+=|-----BEGIN |(?:^|\s)--?\w+\s+)',text)):
        return 'Details withheld by display safety filter'
    return safe_display(text) or 'Details withheld by display safety filter'


# Persist reviewed event descriptions only. Never format arbitrary arguments,
# traceback text, exception messages, URLs or third-party log payloads.
EVENTS={
    'Discovery scan interrupted','Backup or statistics iteration failed',
    'Album metadata queue expansion failed','Metadata enrichment queue expansion failed',
    'Metadata request dispatch interrupted','Maintenance iteration failed',
    'Worker could not continue safely','Database restore failed',
    'Cannot update the backup directory index','Permanent path check did not complete',
}
DYNAMIC={
    'Job %s failed':'Job failed',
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


class PrivateRotatingHandler(RotatingFileHandler):
    def handleError(self, record):
        # Logging's default failure path dumps raw messages and arguments.
        if sys.stderr:
            sys.stderr.write('Application log write failed. Check log directory permissions and space.\n')


def configure(config):
    global handler
    DIRECTORY.mkdir(mode=0o700,parents=True,exist_ok=True)
    if DIRECTORY.resolve()!=DIRECTORY or not DIRECTORY.is_dir():
        raise ValueError('Unsafe log directory')
    if handler is None:
        handler=PrivateRotatingHandler(DIRECTORY/'application.log',maxBytes=config['LOG_MAX_BYTES'],backupCount=10,encoding='utf-8',delay=True)
        handler.setFormatter(EventFormatter())
        logging.getLogger().addHandler(handler)
    else:
        handler.acquire()
        try:handler.maxBytes=config['LOG_MAX_BYTES']
        finally:handler.release()
    cutoff=time.time()-config['LOG_RETENTION_DAYS']*86400
    for path in DIRECTORY.glob('application.log.*'):
        if path.name.removeprefix('application.log.').isdigit() and not path.is_symlink() and path.is_file() and path.stat().st_mtime<cutoff:
            path.unlink()
