"""Minimal Docker diagnostics for Django request failures."""
from collections import deque
from datetime import datetime, timezone
import logging
import re
import sys


def _route(request):
    # Only the URLconf pattern. Never fall back to path, args or kwargs.
    pattern = getattr(getattr(request, 'resolver_match', None), 'route', None)
    if isinstance(pattern, str) and re.fullmatch(r'[a-zA-Z0-9_:/<>-]{0,160}', pattern):
        return '/' + pattern
    return 'unresolved'


def _locations(trace):
    # Keep application call sites even when the exception ends deep in Django.
    # Module names avoid filesystem paths, generated filenames and source lines.
    application = deque(maxlen=8)
    framework = deque(maxlen=3)
    while trace is not None:
        module = trace.tb_frame.f_globals.get('__name__')
        if isinstance(module, str) and re.fullmatch(r'(music_manager|django)(\.[A-Za-z_]\w*)+', module, re.ASCII):
            locations = application if module.startswith('music_manager.') else framework
            locations.append(f'{module}:{trace.tb_lineno}')
        trace = trace.tb_next
    return ','.join(application or framework) or 'unavailable'


class RequestErrorHandler(logging.Handler):
    def emit(self, record):
        # Do not format the original message, exception, stack or logging arguments.
        # Even logging.handleError can print the original record to stderr.
        try:
            status = getattr(record, 'status_code', None)
            if type(status) is not int or not 500 <= status < 600:
                return
            timestamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec='milliseconds')
            route = _route(getattr(record, 'request', None))
            kind, _, trace = record.exc_info or (None, None, None)
            name = kind.__name__ if kind else 'unavailable'
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name):
                name = 'unknown'
            line = (f'{timestamp} ERROR http_response status={status} route={route} '
                    f'exception={name} frames={_locations(trace)}\n')
        except Exception:
            line = 'ERROR http_response diagnostics unavailable\n'
        try:
            sys.stderr.write(line)
        except Exception:
            # An unavailable diagnostic stream must never change the response.
            pass
