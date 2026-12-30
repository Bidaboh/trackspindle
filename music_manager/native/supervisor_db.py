"""Keep the control loop and inventory session independent of worker demand."""
from functools import wraps

from django.db import DEFAULT_DB_ALIAS, connections
from psycopg_pool import PoolTimeout


def isolated(loop):
    """Run one synchronous supervisor thread with its own unpooled ORM session.

    Keep the default alias so transaction.atomic(), cursors, model managers and
    connection cleanup all use the same wrapper, including during scans that
    depend on a PostgreSQL temporary table. No global database options change.
    """
    @wraps(loop)
    def run(*args, **kwargs):
        ordinary = connections[DEFAULT_DB_ALIAS]
        if ordinary.in_atomic_block or (
                ordinary.connection is not None and not ordinary.get_autocommit()):
            raise RuntimeError('Cannot isolate a supervisor loop inside a transaction')
        ordinary.close()
        # Django's connection handler is thread-local. copy() gives this
        # thread a fresh, disconnected wrapper with a private settings copy.
        dedicated = ordinary.copy()
        dedicated.settings_dict['OPTIONS'].pop('pool', None)
        dedicated._mm_ordinary_wrapper = ordinary
        connections[DEFAULT_DB_ALIAS] = dedicated
        try:
            return loop(*args, **kwargs)
        finally:
            try:
                dedicated.close()
            finally:
                connections[DEFAULT_DB_ALIAS] = ordinary
    return run


def process_pool():
    """Report worker-pool pressure even from the dedicated control thread."""
    active = connections[DEFAULT_DB_ALIAS]
    ordinary = getattr(active, '_mm_ordinary_wrapper', active)
    return getattr(ordinary, 'pool', None)


def is_pool_timeout(exc):
    """Recognize an exhausted checkout, including Django's database wrapper."""
    return isinstance(exc, PoolTimeout) or isinstance(exc.__cause__, PoolTimeout)
