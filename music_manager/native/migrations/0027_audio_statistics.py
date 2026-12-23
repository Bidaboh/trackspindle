"""Keep catalog audio statistics independent of earlier collector groups."""
from django.db import migrations


def triggers():
    for table, fields in (
        ('audioasset', ('technical', 'quality', 'pcm_sha256')),
        ('location', ('present', 'track_id', 'asset_id', 'role', 'root')),
        ('edition', ('local_state',)),
        ('track', ('edition_id', 'provenance')),
        ('metadatacopy', ('track_id', 'source_id', 'output_id')),
    ):
        yield table, 'audio_members', 'AFTER INSERT OR DELETE OR TRUNCATE', 'STATEMENT', ''
        changed = ' OR '.join(f'OLD.{field} IS DISTINCT FROM NEW.{field}' for field in fields)
        yield table, 'audio_inputs', 'AFTER UPDATE OF ' + ', '.join(fields), 'ROW', f'WHEN ({changed})'


class Migration(migrations.Migration):
    dependencies = [('native', '0026_retention_statistics')]
    operations = [
        migrations.RunSQL(
            [f'CREATE TRIGGER stats_{name} {event} ON native_{table} FOR EACH {level} '
             f"{condition} EXECUTE FUNCTION native_invalidate_statistics('audio')"
             for table, name, event, level, condition in triggers()],
            [f'DROP TRIGGER stats_{name} ON native_{table}' for table, name, *_ in triggers()],
        )
    ]
