"""Wake affected pages without sending row data or growing a polling queue."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('native', '0051_review_inputs')]
    operations = [migrations.RunSQL("""
        CREATE TRIGGER mm_live_intent AFTER INSERT OR UPDATE OR DELETE ON native_fileoperation
            FOR EACH STATEMENT EXECUTE FUNCTION mm_live_topic('jobs');
        CREATE TRIGGER mm_live_location AFTER UPDATE OF present, generation, signature, asset_id,
            track_id, relative_path, root, role, managed OR DELETE ON native_location
            FOR EACH STATEMENT EXECUTE FUNCTION mm_live_topic('jobs');
        CREATE TRIGGER mm_live_maintenance AFTER INSERT OR UPDATE OF state OR DELETE ON native_maintenanceevent
            FOR EACH STATEMENT EXECUTE FUNCTION mm_live_topic('control');
        CREATE TRIGGER mm_live_discovery AFTER INSERT OR UPDATE ON native_statistics
            FOR EACH ROW WHEN (NEW.key = 'discovery_health') EXECUTE FUNCTION mm_live_topic('control');
    """, """
        DROP TRIGGER mm_live_discovery ON native_statistics;
        DROP TRIGGER mm_live_maintenance ON native_maintenanceevent;
        DROP TRIGGER mm_live_location ON native_location;
        DROP TRIGGER mm_live_intent ON native_fileoperation;
    """)]
