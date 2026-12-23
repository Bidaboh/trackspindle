"""Daily complete observations and independent composition invalidation."""
from django.db import migrations, models


# The existing trigger function uses one pending flag per writer and group.
INPUTS = {
    'edition': {
        'edition_mix': 'date country local_state', 'artist_mix': 'album_artist_id local_state',
        'genres': 'album_id local_state', 'types': 'album_id local_state',
        'calendar': 'added_at added_at_inferred', 'coverage': 'album_artist_id',
    },
    'track': {'edition_mix': 'edition_id disc', 'artist_mix': 'edition_id recording_id',
              'genres': 'edition_id recording_id'},
    'recording': {'artist_mix': 'artist_id', 'genres': 'artist_id'},
    'artist': {'artist_mix': 'merged_into_id'},
    'audioasset': {'calendar': 'created_at'},
}


def triggers():
    for table, groups in INPUTS.items():
        for source, names in groups.items():
            if source != 'coverage':  # 0026 already handles edition membership.
                yield table, source + '_rows', source, 'AFTER INSERT OR DELETE OR TRUNCATE', 'STATEMENT', ''
            fields = names.split()
            changed = ' OR '.join(f'OLD.{key} IS DISTINCT FROM NEW.{key}' for key in fields)
            yield (table, source + '_values', source, 'AFTER UPDATE OF ' + ', '.join(fields),
                   'ROW', f'WHEN ({changed})')
    for field, source in (('genre', 'genres'), ('releasetype', 'types')):
        old = f"OLD.selected AND OLD.field = '{field}'"
        new = f"NEW.selected AND NEW.field = '{field}'"
        for event, condition in (('INSERT', new), ('DELETE', old), ('UPDATE', f'{old} OR {new}')):
            yield 'metadatafact', source + '_' + event.lower(), source, 'AFTER ' + event, 'ROW', f'WHEN ({condition})'
        yield 'metadatafact', source + '_clear', source, 'AFTER TRUNCATE', 'STATEMENT', ''


class Migration(migrations.Migration):
    dependencies = [('native', '0027_audio_statistics')]
    operations = [
        migrations.CreateModel(
            name='StatisticsDay',
            fields=[
                ('day', models.DateField(primary_key=True, serialize=False)),
                ('recorded_at', models.DateTimeField()),
                ('data', models.JSONField(default=dict)),
            ],
        ),
        migrations.RunSQL(
            [f'CREATE TRIGGER stats_mix_{name} {event} ON native_{table} FOR EACH {level} '
             f"{condition} EXECUTE FUNCTION native_invalidate_statistics('{source}')"
             for table, name, source, event, level, condition in triggers()],
            [f'DROP TRIGGER stats_mix_{name} ON native_{table}' for table, name, *_ in triggers()],
        ),
    ]
