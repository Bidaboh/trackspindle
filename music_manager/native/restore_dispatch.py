"""Disposition of staff dispatch plans at the database restore boundary."""
from .models import MaintenanceEvent


# Executed inside the restore transaction, never on a normal restart. Even
# identical path strings cannot confirm the same files or scope at a new
# destination. Keep the previous phase for staff and leave items, task links,
# child jobs and their independently recorded outcomes intact.
RESTORE_DISPATCH_SQL = """
UPDATE native_maintenanceevent SET state='interrupted', updated_at=now(),
       details='{"phase":"Reset approval invalidated by restore"}'::jsonb
 WHERE kind='erase' AND state IN ('planning','building','ready','queued','running','held','interrupted');
UPDATE native_reconsideration
   SET state='held', updated_at=now(),
       scope=scope || jsonb_build_object('restored_from',state)
 WHERE state IN ('previewing','ready','queuing');
UPDATE native_metadatarequest
   SET state='held', updated_at=now(), finished_at=now(),
       details=details || jsonb_build_object('restored_from',state)
 WHERE state IN ('queued','running');
"""


def blocked():
    """Require a reconciled destination for a new selection after restore."""
    from .backups import latest_restore, reconciliation_pending
    return (MaintenanceEvent.objects.filter(kind='restore', state__in=('queued', 'running')).exists()
            or reconciliation_pending(latest_restore()))


def staff_allowed(actor_id, config=None, *, reconciled=False):
    """Caller holds Control. Serialize revocation with the final staff decision.

    Recovery, inventory and database management must remain usable during
    reconciliation. Catalog decisions can require the completed inventory.
    """
    from django.contrib.auth import get_user_model
    from .configuration import effective
    if not actor_id or not get_user_model().objects.select_for_update().filter(
            pk=actor_id, is_active=True, is_staff=True).exists():
        return False
    if reconciled:
        if blocked():
            return False
    elif MaintenanceEvent.objects.filter(kind='restore', state__in=('queued','running')).exists():
        return False
    return config is None or config == effective()
