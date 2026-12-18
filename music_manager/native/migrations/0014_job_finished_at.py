from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0013_location_portable_signature')]

    operations = [
        migrations.AddField(
            model_name='job', name='finished_at',
            field=models.DateTimeField(null=True, blank=True),
        ),
        # Recover known finish times from the existing authoritative history.
        # Do not invent timestamps for missing evidence or use mutable updated_at.
        migrations.RunSQL(
            sql="""
                UPDATE native_job AS j
                SET finished_at = CASE
                    WHEN j.state IN ('cancelled', 'superseded') THEN (
                        SELECT e.created_at FROM native_event AS e
                        WHERE e.job_id = j.id
                          AND e.kind IN ('job_cancelled', 'superseded', 'metadata_superseded')
                        ORDER BY e.created_at DESC, e.id DESC LIMIT 1
                    )
                    ELSE (
                        SELECT a.finished_at FROM native_attempt AS a
                        WHERE a.job_id = j.id AND a.number = j.attempts
                    )
                END
                WHERE j.state NOT IN ('queued', 'running')
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['-finished_at', '-created_at', 'id'], name='native_job_finished_order'),
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['state', '-finished_at', '-created_at', 'id'], name='native_job_state_finished'),
        ),
    ]
