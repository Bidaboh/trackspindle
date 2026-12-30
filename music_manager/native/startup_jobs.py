"""Recover publications held by the startup media-write switch."""
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Edition, FileOperation, Job


def _disabled():
    return Job.objects.filter(kind='publish', state='blocked', step='publication_writes_disabled')


@transaction.atomic
def _resume_edition(edition_id):
    # Match the ordinary publication path's edition lock. No audio I/O here.
    Edition.objects.select_for_update().only('pk').get(pk=edition_id)
    candidates = _disabled().filter(edition_id=edition_id)
    active = Job.objects.filter(edition_id=edition_id, kind__in=['publish', 'metadata_update'],
                                state__in=['queued', 'running'])
    intents = FileOperation.objects.filter(job__edition_id=edition_id,
        job__kind__in=['publish', 'metadata_update'], state__in=['pending', 'conflict'])
    owner = None
    if not active.exists() and not intents.filter(state='conflict').exists():
        # A unique pending owner has priority over siblings without an intent.
        # An unrelated owner, multiple owners or multiple unowned requests
        # require a decision. Never select by age, priority or UUID.
        pending = list(intents.values_list('job_id', flat=True).distinct()[:2])
        if len(pending) == 1:
            owner = pending[0]
        elif not pending:
            ids = list(candidates.values_list('pk', flat=True)[:2])
            if len(ids) == 1:
                owner = ids[0]
    now = timezone.now()
    if owner is not None:
        try:
            with transaction.atomic():
                candidates.filter(pk=owner).update(state='queued', finished_at=None,
                                                   available_at=now, updated_at=now)
        except IntegrityError as exc:
            # A concurrent claim on this edition wins. Leave this edition
            # reviewable, without swallowing an unrelated integrity failure.
            diag = getattr(exc.__cause__, 'diag', None)
            if getattr(diag, 'constraint_name', None) != 'native_active_publication':
                raise
    candidates.update(step='publication_resume_review', updated_at=now)


def resume_publications():
    """A separate short transaction per edition, retaining every checkpoint and intent."""
    after = None
    while True:
        waiting = _disabled()
        if after is not None:
            waiting = waiting.filter(edition_id__gt=after)
        ids = list(waiting.order_by('edition_id').values_list('edition_id', flat=True).distinct()[:200])
        if not ids:
            return
        for edition_id in ids:
            _resume_edition(edition_id)
        after = ids[-1]
