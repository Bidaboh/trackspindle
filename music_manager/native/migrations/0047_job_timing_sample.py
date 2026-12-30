"""Support the bounded per-kind sample of completed jobs."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0046_frontier_comparison')]
    # Startup holds the exclusive reconciliation barrier before any workers
    # start. A transactional build rolls back both the index and migration
    # record on interruption, avoiding an invalid concurrent index.
    operations = [
        migrations.AddIndex(
            model_name='job',
            index=models.Index(
                fields=['kind', '-finished_at', 'id'],
                name='native_job_timing_sample',
                condition=models.Q(finished_at__isnull=False,
                                   state__in=['succeeded', 'review', 'blocked', 'failed']),
            ),
        ),
    ]
