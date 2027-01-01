"""Startup authorization is independent of editable application settings."""
import os
from dataclasses import dataclass
from pathlib import Path

from django.core.exceptions import ValidationError
from .configuration import ROLES, resolve


@dataclass(frozen=True)
class Mode:
    key: str
    title: str
    description: str
    flag: str
    phrase: str
    keep_users: bool
    media: bool


MODES = {
    row.key: row for row in (
        Mode('reset', 'Reset database', 'Keep accounts, permissions and every media file.',
             'DATABASE_RESET_ENABLED', 'RESET DATABASE KEEP USERS', True, False),
        Mode('erase', 'Erase database', 'Remove accounts and return to first setup. Keep every media file.',
             'DATABASE_RESET_ENABLED', 'ERASE DATABASE AND USERS', False, False),
        Mode('development', 'Development reset', 'Keep accounts and raw inputs. Empty all output folders, including adopted files.',
             'DEVELOPMENT_RESET_ENABLED', 'RESET DEVELOPMENT LIBRARY', True, True),
        Mode('factory', 'Factory reset', 'Remove accounts and empty all output folders. Raw files and backups require separate approval.',
             'FACTORY_RESET_ENABLED', 'FACTORY RESET', False, True),
    )
}
FLAGS = tuple(dict.fromkeys([m.flag for m in MODES.values()] + ['RAW_ERASE_ENABLED']))
# Retain only the parsed state. Never display untrusted environment values.
def _switch(key):
    value = os.environ.get(key)
    if value is None:
        return 'Not set'
    return {'true':'Enabled', 'false':'Disabled'}.get(value.lower(), 'Invalid, use true or false')


SWITCHES = {key: _switch(key) for key in FLAGS}
ENABLED = {key: state == 'Enabled' for key,state in SWITCHES.items()}
PLAN_DIR = Path('/config/reset-plans')


def phrase(options):
    if options['raw']:
        return 'ERASE EVERYTHING INCLUDING RAW FILES'
    return MODES[options['mode']].phrase


def validate(options, config):
    if (not isinstance(options,dict) or set(options) != {'mode','keep_settings','backup','raw','backups'}
            or not isinstance(options['mode'],str) or options['mode'] not in MODES
            or any(type(value) is not bool for key,value in options.items() if key != 'mode')):
        raise ValueError('Invalid reset selection.')
    mode = MODES[options['mode']]
    if not ENABLED[mode.flag]:
        raise ValueError('This reset option is disabled at startup.')
    if options['keep_settings'] and mode.key == 'factory':
        raise ValueError('Factory reset always clears saved settings.')
    if (options['raw'] or options['backups']) and mode.key != 'factory':
        raise ValueError('Only factory reset can erase raw files or backups.')
    if options['raw'] and not ENABLED['RAW_ERASE_ENABLED']:
        raise ValueError('Raw erasure is disabled at startup.')
    if options['backups'] and options['backup']:
        raise ValueError('Keep backups to create a safety backup, or explicitly skip it.')
    try:
        startup = resolve({})
    except ValidationError as exc:
        raise ValueError('Correct invalid environment settings before resetting.') from exc
    def overlaps(a,b):
        return a.is_relative_to(b) or b.is_relative_to(a)
    if options['backup']:
        backup = Path(config['BACKUP_DIRECTORY_PATH'])
        if overlaps(backup,PLAN_DIR) or any(overlaps(backup,Path(startup[key])) for key in ROLES.values()):
            raise ValueError('Keep safety backups separate from reset records and startup music directories.')
    selected = []
    if mode.media:
        if not config['MEDIA_WRITE_ENABLED']:
            raise ValueError('Media writes must be enabled for an output reset.')
        selected = ['pre-share','share','jellyfin','logs','scratch']
        if options['raw']:
            selected.append('raw')
        if options['backups']:
            selected.append('backups')
        from .erase_paths import scratch_path
        protected = (Path('/config'), scratch_path(), Path.cwd())
        for role, key in ROLES.items():
            target = Path(config[key])
            if role in selected and config[key] != startup[key]:
                raise ValueError('Every erased media root must match its startup directory. Check path overrides.')
            for root in (target,Path(startup[key])):
                if (root.anchor!='/' or len(root.parts)<3
                        or root.parts[1] in ('proc','sys','dev','etc','bin','sbin','lib','lib64','usr','boot','run')
                        or any(overlaps(root,path) for path in protected)):
                    raise ValueError('Use separate dedicated media directories outside system and application storage.')
            for name in (*ROLES.values(),'BACKUP_DIRECTORY_PATH'):
                if name != key and overlaps(target,Path(startup[name])):
                    raise ValueError('A media root overlaps another startup role. Check both sets of paths.')
        backup = Path(config['BACKUP_DIRECTORY_PATH'])
        if options['backups'] and str(backup) != startup['BACKUP_DIRECTORY_PATH']:
            raise ValueError('Erasing backups requires the startup backup path.')
        for path in (backup,Path(startup['BACKUP_DIRECTORY_PATH'])):
            if any(overlaps(path,p) for p in (PLAN_DIR,Path('/config/logs'),scratch_path())):
                raise ValueError('Backup storage must be separate from logs, scratch and reset records.')
    return tuple(selected), config if options['keep_settings'] else startup
