"""Invalidate the multi-table coverage aggregate independently of simple counts."""
from django.db import migrations


def definitions():
    # Reuse 0021's per-writer dirty flag function. No dependent group may
    # consume another group's flag during a paced multi-step collection.
    for table in ('edition', 'track', 'location'):
        yield table, 'coverage_members', 'AFTER INSERT OR DELETE OR TRUNCATE', 'STATEMENT', '', 'coverage'
    for table, columns, source in (
        ('edition', ('local_state',), 'coverage'),
        ('track', ('edition_id',), 'coverage'),
        ('location', ('track_id', 'asset_id', 'role', 'root', 'present'), 'coverage'),
        ('audioasset', ('quality',), 'coverage'),
        ('audioasset', ('quality',), 'audioasset'),
        ('publication', ('edition_id',), 'publication'),
    ):
        condition = ' OR '.join(f'OLD.{c} IS DISTINCT FROM NEW.{c}' for c in columns)
        yield (table, f'{source}_inputs', 'AFTER UPDATE OF ' + ', '.join(columns),
               'ROW', f'WHEN ({condition})', source)


class Migration(migrations.Migration):
    dependencies = [('native', '0025_edition_added_at')]
    operations = [
        migrations.RunSQL(
            [f'CREATE TRIGGER stats_{name} {event} ON native_{table} FOR EACH {level} '
             f"{condition} EXECUTE FUNCTION native_invalidate_statistics('{source}')"
             for table, name, event, level, condition, source in definitions()],
            [f'DROP TRIGGER stats_{name} ON native_{table}' for table, name, *_ in definitions()],
        )
    ]
