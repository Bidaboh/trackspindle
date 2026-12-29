"""Only constant topics cross LISTEN. Source rows and user IDs stay private."""
from django.db import migrations


TOPICS = {
    'native_job': ('jobs', 'state, step, progress, attempts, priority, available_at, error, result'),
    'native_worker': ('workers', 'state, job_id'),
    'native_control': ('control', 'setup_phase, paused, adoption_scanned, adoption_error, review_sweeping'),
    'native_setting': ('control', ''),
    'native_review': ('reviews', ''),
    'native_reviewcandidate': ('reviews', ''),
    'native_metadatarequest': ('metadata', ''),
    'native_metadatarequestitem': ('metadata', ''),
    'native_metadatarequesttask': ('metadata', ''),
    'native_bulkretryrequest': ('retry', ''),
    'auth_user': ('auth', 'password, is_active, is_staff, is_superuser'),
    'django_session': ('auth', None),
}


def install(table, topic, columns):
    action = 'DELETE' if columns is None else 'INSERT OR DELETE OR UPDATE'
    if columns:
        action += ' OF ' + columns
    return f"""
        CREATE TRIGGER mm_live_signal AFTER {action} ON {table}
        FOR EACH ROW EXECUTE FUNCTION mm_live_topic('{topic}');
    """


class Migration(migrations.Migration):
    dependencies = [('native','0041_live_counts'), ('sessions','0001_initial')]
    operations = [migrations.RunSQL(
        """
        CREATE FUNCTION mm_live_topic() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_TABLE_NAME = 'native_worker' AND TG_OP = 'UPDATE' THEN
                IF (NEW.state, NEW.job_id) IS NOT DISTINCT FROM (OLD.state, OLD.job_id) THEN
                    RETURN NULL;
                END IF;
            END IF;
            PERFORM pg_notify('trackspindle_live', TG_ARGV[0]);
            RETURN NULL;
        END;
        $fn$;
        CREATE FUNCTION mm_live_stats() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NEW.key = 'live_counts' THEN
                IF TG_OP = 'INSERT' OR OLD.data IS DISTINCT FROM NEW.data THEN
                    PERFORM pg_notify('trackspindle_live', 'counts');
                END IF;
            ELSIF NEW.key IN ('operations','library','permanent_inventory','worker_storage') THEN
                PERFORM pg_notify('trackspindle_live', NEW.key);
            END IF;
            RETURN NULL;
        END;
        $fn$;
        CREATE TRIGGER mm_live_stats AFTER INSERT OR UPDATE ON native_statistics
        FOR EACH ROW EXECUTE FUNCTION mm_live_stats();
        """ + ''.join(install(table, *spec) for table, spec in TOPICS.items()),
        ''.join(f'DROP TRIGGER mm_live_signal ON {table};' for table in TOPICS) +
        """
        DROP TRIGGER mm_live_stats ON native_statistics;
        DROP FUNCTION mm_live_stats();
        DROP FUNCTION mm_live_topic();
        """
    )]
