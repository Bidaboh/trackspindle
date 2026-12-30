"""Serialize a final exact-audio decision with permanent association commits."""
from django.db import connection


def fence(*, decision=False):
    """Take before the first association/asset row lock, after any media I/O.

    Writers share a transaction fence, so independent workers can still commit
    observations together. The deciding transaction alone needs a stable view
    across both queries, including an empty result. Its own adoption write is
    covered by that same exclusive fence until registration commits.
    """
    if not connection.in_atomic_block:
        raise RuntimeError('Association fence requires a transaction')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(714203503)' if decision
                       else 'SELECT pg_advisory_xact_lock_shared(714203503)')
