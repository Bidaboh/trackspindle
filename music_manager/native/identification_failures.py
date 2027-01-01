"""Safe attempt-local diagnostics. No exception text, locals or source paths."""
from importlib import import_module
from types import FunctionType

MODULES = ('identity','processing','best_match','album_discovery','album_consensus',
           'recording_competition','provider_frontier','sparse_discovery','track_assignment',
           'release_pages','identification_policy','album_context','album_support',
           'identification_wait','catalog_search','providers','search_proof')
BUGS = (NameError, AssertionError, AttributeError, TypeError, IndexError, KeyError, ZeroDivisionError)
CLASSES = {c.__name__ for c in (*BUGS, UnboundLocalError, ValueError, RuntimeError,
           OSError, FileNotFoundError, TimeoutError, ConnectionError, PermissionError)} | {'ProviderWait','DiscoveryError','ReleaseEvidenceError','InvalidResponse','SelectedPlacementError'}
NESTED = {'discovery_order','remember_memberships','probe_competition','discovery_page'}


def origin(error):
    tb = error.__traceback__
    frame = None
    while tb:
        code = tb.tb_frame.f_code
        module = tb.tb_frame.f_globals.get('__name__','')
        if module.startswith(__package__+'.') and module.split('.')[-1] in MODULES:
            frame = dict(module=module.split('.')[-1], function=code.co_name, line=tb.tb_lineno)
        tb = tb.tb_next
    return frame or {}


def project(data):
    if not isinstance(data,dict):
        return {}
    result = {k:data[k] for k in ('line','attempt','options','editions','stages','engine')
              if type(data.get(k)) is int and data[k]>=0}
    name = data.get('module')
    if name in MODULES:
        result['module'] = name
        fn = data.get('function')
        module = import_module('.'+name, __package__)
        if isinstance(fn,str) and (fn in NESTED or isinstance(vars(module).get(fn) if module else None,FunctionType)):
            result['function'] = fn
    if isinstance(data.get('exception'),str) and data['exception'] in CLASSES:
        result['exception'] = data['exception']
    if data.get('phase') in ('discovery','processing'):
        result['phase'] = data['phase']
    return result


def capture(row,error):
    from .models import Event
    from .identification_evidence import ENGINE
    data = origin(error)
    search = getattr(error,'identification_snapshot',None)
    deterministic = (isinstance(error,BUGS) and data.get('module') not in (None,'providers')
                     and (search is not None or isinstance(error,(NameError,AssertionError,ZeroDivisionError))))
    detail = project(dict(**data,exception=type(error).__name__,attempt=row.attempts,
                          phase='discovery' if search is not None else 'processing',engine=ENGINE,
                          **(search or {})))
    Event.objects.create(job=row,kind='identification_exception',message='Identification attempt stopped',data=detail)
    return deterministic
