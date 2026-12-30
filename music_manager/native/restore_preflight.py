"""Validate candidate rows through the restoring psql session before commit."""
import json
import os
import select
import time
import uuid

from .configuration import DEFAULTS, resolve


def validate_candidate(consumer, guard):
    # psql normally discards all query output. Ask for just the settings
    # consumed at startup, in the same uncommitted transaction. No second
    # database connection, credentials in logs, or temporary catalog.
    keys = json.dumps(list(DEFAULTS)).encode().hex()
    marker = uuid.uuid4().hex
    sql = f"""
SET LOCAL search_path TO public, pg_catalog;
{guard}
\\o
SELECT '{marker}' || encode(convert_to(jsonb_build_object(
    'staff', EXISTS (SELECT 1 FROM auth_user WHERE is_active AND is_staff
                     AND password <> '' AND left(password,1) <> '!'),
    'settings', COALESCE((SELECT jsonb_object_agg(name,value) FROM native_setting
        WHERE name IN (SELECT jsonb_array_elements_text(
            convert_from(decode('{keys}','hex'),'UTF8')::jsonb))), '{{}}'::jsonb)
    )::text,'UTF8'),'hex');
\\o /dev/null
"""
    consumer.stdin.write(sql.encode())
    consumer.stdin.flush()
    result = bytearray()
    descriptor = consumer.stdout.fileno()
    deadline = time.monotonic() + 120
    while not result.endswith(b'\n'):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
            raise ValueError('Timed out checking restored settings. Replacement cancelled.')
        part = os.read(descriptor, 65536)
        if not part:
            raise ValueError('Restore control, migration or settings checks failed. Replacement cancelled.')
        result.extend(part)
    if not result.startswith(marker.encode()):
        raise ValueError('Unexpected restore validation response. Replacement cancelled.')
    try:
        payload = json.loads(bytes.fromhex(result[len(marker):].decode('ascii')))
        resolve(payload['settings'])
    except Exception:
        # Some validation errors include supplied values. Retain no payload.
        raise ValueError('Restored settings are incompatible with the destination. Check directory overlap, limits and environment defaults.') from None
    if payload.get('staff') is not True:
        raise ValueError('Backup must include an active administrator with password sign-in enabled.')
