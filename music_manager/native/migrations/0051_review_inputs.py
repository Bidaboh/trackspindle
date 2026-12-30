"""An independent revision for expensive raw review preflight scans."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('native', '0050_pause_revision')]
    operations = [migrations.RunSQL("""
        CREATE TABLE native_review_inputs (
            singleton boolean PRIMARY KEY CHECK(singleton), revision bigint NOT NULL
        );
        INSERT INTO native_review_inputs VALUES (true, 0);
        CREATE FUNCTION mm_review_input_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE native_review_inputs SET revision = revision + 1 WHERE singleton;
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER review_inputs AFTER INSERT OR UPDATE OF state, job_id, held_location_id OR DELETE
            ON native_review FOR EACH ROW EXECUTE FUNCTION mm_review_input_change();
        CREATE TRIGGER review_source_change AFTER UPDATE OF role, root, relative_path, present, generation, asset_id
            ON native_location FOR EACH ROW
            WHEN ((OLD.role IN ('raw','hold') OR NEW.role IN ('raw','hold'))
              AND (OLD.role, OLD.root, OLD.relative_path, OLD.present, OLD.generation, OLD.asset_id)
              IS DISTINCT FROM (NEW.role, NEW.root, NEW.relative_path, NEW.present, NEW.generation, NEW.asset_id))
            EXECUTE FUNCTION mm_review_input_change();
    """, """
        DROP TRIGGER review_source_change ON native_location;
        DROP TRIGGER review_inputs ON native_review;
        DROP FUNCTION mm_review_input_change();
        DROP TABLE native_review_inputs;
    """)]
