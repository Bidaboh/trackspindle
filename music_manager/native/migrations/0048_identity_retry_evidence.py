"""Preserve the triggering facts and the exact request behind a retry."""
from django.db import migrations, models
from django.db.models.fields.json import KeyTextTransform


def refresh_identification(apps, schema_editor):
    # Refresh the derived statistics on the ordinary schedule. Historical
    # events are immutable. Never invent links or queue work during upgrade.
    dirty = apps.get_model('native', 'StatisticsDirty')
    dirty.objects.using(schema_editor.connection.alias).update_or_create(
        key='identification', defaults={'source':'identification'})


class Migration(migrations.Migration):
    dependencies = [('native', '0047_job_timing_sample')]
    operations = [
        migrations.AddField(
            model_name='identityprogress', name='retry_event',
            field=models.ForeignKey(to='native.reviewdecision', null=True, blank=True,
                                    db_index=False, related_name='+', on_delete=models.PROTECT),
        ),
        migrations.AddField(
            model_name='identityprogress', name='pending_trigger',
            field=models.JSONField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name='identitynotice', name='evidence',
            field=models.JSONField(null=True, blank=True),
        ),
        # Earlier outcomes were not tied to a reliably identified request.
        # Preserve every historical row and enforce uniqueness on v2 only.
        migrations.AddConstraint(
            model_name='reviewdecision',
            constraint=models.UniqueConstraint(
                KeyTextTransform('retry_event', 'decision'),
                condition=models.Q(actor__isnull=True, decision__action='retry_outcome', decision__version=2),
                name='native_retry_outcome_once',
            ),
        ),
        migrations.RunPython(refresh_identification, migrations.RunPython.noop),
    ]
