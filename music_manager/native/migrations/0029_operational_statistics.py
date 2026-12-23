"""Invalidate aggregate inputs without touching job progress heartbeats."""
from django.db import migrations, models


def triggers():
    for table, source, columns in (
        ('audioasset', 'audio', 'size'),
        ('job', 'job', 'finished_at'),
        ('job', 'attempt', 'kind'),
        ('review', 'review', 'created_at'),
        ('reviewdecision', 'review', 'created_at review_id'),
        ('attempt', 'attempt', 'job_id outcome started_at finished_at failure_category'),
    ):
        if table in ('attempt', 'reviewdecision'):
            yield table, source + '_members', source, 'INSERT OR DELETE OR TRUNCATE', 'STATEMENT', ''
        fields = columns.split()
        changed = ' OR '.join(f'OLD.{key} IS DISTINCT FROM NEW.{key}' for key in fields)
        yield table, source + '_changed', source, 'UPDATE OF ' + ', '.join(fields), 'ROW', f'WHEN ({changed})'
    yield ('job', 'blockers', 'job', 'UPDATE OF step, error', 'ROW',
           "WHEN (NEW.state = 'blocked' AND (OLD.step IS DISTINCT FROM NEW.step OR OLD.error IS DISTINCT FROM NEW.error))")


class Migration(migrations.Migration):
    dependencies = [('native', '0028_collection_history')]
    operations = [
        migrations.AddField(model_name='attempt', name='failure_category',
                            field=models.CharField(blank=True, default='', max_length=24)),
        migrations.RunSQL(
            [f'CREATE TRIGGER stats_ops_{name} AFTER {event} ON native_{table} FOR EACH {level} '
             f"{condition} EXECUTE FUNCTION native_invalidate_statistics('{source}')"
             for table, name, source, event, level, condition in triggers()],
            [f'DROP TRIGGER stats_ops_{name} ON native_{table}' for table, name, *_ in triggers()],
        ),
    ]
