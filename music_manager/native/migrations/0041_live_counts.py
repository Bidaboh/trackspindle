"""Transactional changes for disposable, independently repairable display counters."""
from django.db import migrations


# Only append here. A bulk change must never lock a shared total or read
# another worker's in-flight catalog rows. Rollback removes the events too.
TABLES = {
    'native_job': ('state, kind, location_id, generation, edition_id, enrichment_artist_id, result', """
        IF TG_OP <> 'INSERT' AND (TG_OP = 'DELETE' OR OLD.state IS DISTINCT FROM NEW.state) THEN
            INSERT INTO native_count_event(metric, delta) VALUES ('job:' || OLD.state, -1);
        END IF;
        IF TG_OP <> 'DELETE' AND (TG_OP = 'INSERT' OR OLD.state IS DISTINCT FROM NEW.state) THEN
            INSERT INTO native_count_event(metric, delta) VALUES ('job:' || NEW.state, 1);
        END IF;
        IF OLD.state IN ('queued','running') OR NEW.state IN ('queued','running') THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('active', COALESCE(NEW.id, OLD.id));
        END IF;
    """),
    'native_location': ('asset_id, track_id, role, root, present, generation', """
        IF TG_OP <> 'UPDATE' OR (OLD.present, OLD.generation) IS DISTINCT FROM (NEW.present, NEW.generation) THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('location', COALESCE(NEW.id, OLD.id));
        END IF;
        IF OLD.track_id IS NOT NULL AND OLD.role = 'pre-share' THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('track', OLD.track_id);
        END IF;
        IF NEW.track_id IS NOT NULL AND NEW.role = 'pre-share' THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('track', NEW.track_id);
        END IF;
    """),
    'native_audioasset': ('quality', """
        IF TG_OP = 'UPDATE' AND OLD.quality IS DISTINCT FROM NEW.quality THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('asset', NEW.id);
        END IF;
    """),
    'native_artist': ('merged_into_id', ''),
    'native_review': ('job_id, held_location_id, state', ''),
    'native_fileoperation': ('job_id, state', ''),
    'native_metadatarequest': ('state', ''),
    'native_profile': ('', ''),
    'native_edition': ('', ''),
    'auth_user': ('', ''),
}

METRICS = {
    'native_review': ('reviews', "r.state = 'pending'"),
    'native_metadatarequest': ('requests', "r.state IN ('queued','running')"),
    'native_location': ('catalog', 'r.asset_id IS NOT NULL'),
    'native_artist': ('artists', 'r.merged_into_id IS NULL'),
    'native_edition': ('albums', 'TRUE'),
    'native_profile': ('profiles', 'TRUE'),
    'auth_user': ('accounts', 'TRUE'),
}


def install(table, columns, body):
    if table in METRICS:
        key, predicate = METRICS[table]
        body += f"""
        change := (TG_OP <> 'DELETE' AND ({predicate.replace('r.', 'NEW.')}))::int
                - (TG_OP <> 'INSERT' AND ({predicate.replace('r.', 'OLD.')}))::int;
        IF change <> 0 THEN
            INSERT INTO native_count_event(metric, delta) VALUES ('{key}', change);
        END IF;
        """
    if table in ('native_review', 'native_fileoperation'):
        body += """
        IF OLD.job_id IS NOT NULL AND OLD.job_id IS DISTINCT FROM NEW.job_id THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('active', OLD.job_id);
        END IF;
        IF NEW.job_id IS NOT NULL THEN
            INSERT INTO native_count_event(metric, entity) VALUES ('active', NEW.job_id);
        END IF;
        """
    actions = 'INSERT OR DELETE' + (' OR UPDATE OF ' + columns if columns else '')
    return f"""
    CREATE FUNCTION mm_count_{table}() RETURNS trigger LANGUAGE plpgsql AS $counter$
    DECLARE change integer;
    BEGIN
        {body}
        RETURN NULL;
    END;
    $counter$;
    CREATE TRIGGER mm_count_change AFTER {actions} ON {table}
        FOR EACH ROW EXECUTE FUNCTION mm_count_{table}();
    """


class Migration(migrations.Migration):
    dependencies = [('native', '0040_primary_key_serialization'), ('auth', '0012_alter_user_first_name_max_length')]
    operations = [migrations.RunSQL(
        """
        CREATE TABLE native_count_event (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            metric text NOT NULL, delta smallint, entity uuid
        ) WITH (autovacuum_vacuum_threshold=1000);
        CREATE TABLE native_count_active (id uuid PRIMARY KEY, kind text NOT NULL, state text NOT NULL);
        CREATE TABLE native_count_duplicate (id uuid PRIMARY KEY);
        """ + ''.join(install(table, *spec) for table, spec in TABLES.items()),
        ''.join(f'DROP TRIGGER mm_count_change ON {table}; DROP FUNCTION mm_count_{table}();'
                for table in TABLES) + """
        DROP TABLE native_count_duplicate, native_count_active, native_count_event;
        DELETE FROM native_statistics WHERE key='live_counts';
        """
    )]
