"""Refresh derived coverage and audio without rewriting daily history."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('native', '0052_live_dependencies')]
    operations = [
        migrations.RunSQL("""
            CREATE TRIGGER stats_coverage_technical AFTER UPDATE OF technical
                ON native_audioasset FOR EACH ROW
                WHEN (OLD.technical IS DISTINCT FROM NEW.technical)
                EXECUTE FUNCTION native_invalidate_statistics('coverage');
            INSERT INTO native_statisticsdirty (key, source)
                VALUES ('coverage:0053', 'coverage'), ('audio:0053', 'audio')
                ON CONFLICT (key) DO NOTHING;
        """, """
            DROP TRIGGER stats_coverage_technical ON native_audioasset;
            INSERT INTO native_statisticsdirty (key, source)
                VALUES ('coverage:0053', 'coverage'), ('audio:0053', 'audio')
                ON CONFLICT (key) DO NOTHING;
        """)
    ]
