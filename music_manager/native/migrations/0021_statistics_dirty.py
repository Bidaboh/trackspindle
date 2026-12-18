from django.db import migrations, models


# Only changes to aggregate inputs matter. For example a job heartbeat
# doesn't change the state histogram, nor does attaching a track change
# the count of present locations.
SOURCES = {
    'artist': ('merged_into_id',),
    'edition': (),
    'track': (),
    'audioasset': ('size',),
    'location': ('present', 'role'),
    'publication': ('state', 'profile_id'),
    'review': ('state',),
    'providercache': ('provider', 'expires_at'),
    'job': ('state',),
}

FUNCTION = """
CREATE FUNCTION native_invalidate_statistics() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Different writers never have to lock the same flag. Lock an existing
    -- flag until commit even when no rewrite is needed. Otherwise a collector
    -- could consume it and count before the writer becomes visible.
    INSERT INTO public.native_statisticsdirty (key, source)
    VALUES (TG_ARGV[0] || ':' || pg_backend_pid()::text, TG_ARGV[0])
    ON CONFLICT (key) DO UPDATE SET source = EXCLUDED.source WHERE FALSE;
    RETURN NULL;
END;
$$;
"""


def triggers():
    for source, columns in SOURCES.items():
        table = 'native_' + source
        call = f"EXECUTE FUNCTION native_invalidate_statistics('{source}')"
        yield table, 'stats_membership', f'AFTER INSERT OR DELETE OR TRUNCATE ON {table} FOR EACH STATEMENT {call}'
        if columns:
            changed = ' OR '.join(f'OLD.{col} IS DISTINCT FROM NEW.{col}' for col in columns)
            yield table, 'stats_values', (
                f'AFTER UPDATE OF {", ".join(columns)} ON {table} '
                f'FOR EACH ROW WHEN ({changed}) {call}')


class Migration(migrations.Migration):
    dependencies = [('native', '0020_permanent_changes')]
    operations = [
        migrations.CreateModel(
            name='StatisticsDirty',
            fields=[
                ('key', models.CharField(max_length=48, primary_key=True, serialize=False)),
                ('source', models.CharField(max_length=24)),
            ],
        ),
        migrations.RunSQL(
            [FUNCTION] + [f'CREATE TRIGGER {name} {sql}' for table, name, sql in triggers()],
            [f'DROP TRIGGER {name} ON {table}' for table, name, sql in triggers()]
            + ['DROP FUNCTION native_invalidate_statistics()'],
        ),
    ]
