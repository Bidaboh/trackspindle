"""Version referenced roster identities once per affected edition and statement."""
from django.db import migrations, models
from django.db.models.fields.json import KeyTextTransform, KeyTransform


# All relations and expressions below are fixed migration text. Transition
# tables also capture QuerySet.update and bulk_create, including imports.
# Ignore unrelated metadata, publication work and discarded link evidence.
TRACK_CHANGES = """
    WITH changed AS (
        SELECT a.edition_id AS old_id, b.edition_id AS new_id
        FROM before_rows a FULL JOIN after_rows b USING (id)
        WHERE (a.edition_id, a.recording_id, a.disc, a.position, a.title, a.manual_fields,
               a.provenance->'track_artist_credit', a.provenance->'track_credit_members')
          IS DISTINCT FROM
              (b.edition_id, b.recording_id, b.disc, b.position, b.title, b.manual_fields,
               b.provenance->'track_artist_credit', b.provenance->'track_credit_members')
    )
    SELECT old_id FROM changed UNION SELECT new_id FROM changed
"""
RECORDING_CHANGES = """
    SELECT t.edition_id
    FROM before_rows a JOIN after_rows b USING (id)
    JOIN native_track t ON t.recording_id = b.id
    WHERE (a.title, a.artist_id, a.duration_ms, a.manual_fields,
           a.provenance->'local_link', a.provenance->'recording_credit_members')
      IS DISTINCT FROM
          (b.title, b.artist_id, b.duration_ms, b.manual_fields,
           b.provenance->'local_link', b.provenance->'recording_credit_members')
"""
ARTIST_CHANGES = """
    SELECT t.edition_id
    FROM before_rows a JOIN after_rows b USING (id)
    JOIN native_recording r ON r.artist_id = b.id
    JOIN native_track t ON t.recording_id = r.id
    WHERE (a.name, a.merged_into_id, a.manual_fields, a.provenance->'credit')
      IS DISTINCT FROM
          (b.name, b.merged_into_id, b.manual_fields, b.provenance->'credit')
"""
CHANGES = (
    ('track', 'INSERT', 'SELECT edition_id FROM after_rows'),
    ('track', 'DELETE', 'SELECT edition_id FROM before_rows'),
    ('track', 'UPDATE', TRACK_CHANGES),
    ('recording', 'UPDATE', RECORDING_CHANGES),
    ('artist', 'UPDATE', ARTIST_CHANGES),
)


def roster_trigger(table, action, affected):
    name = f'mm_roster_{table}_{action.lower()}'
    old = 'OLD TABLE AS before_rows' if action != 'INSERT' else ''
    new = 'NEW TABLE AS after_rows' if action != 'DELETE' else ''
    return migrations.RunSQL(f"""
        CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $roster$
        BEGIN
            WITH locked AS MATERIALIZED (
                SELECT id FROM native_edition
                WHERE id IN ({affected})
                ORDER BY id FOR UPDATE
            )
            UPDATE native_edition e
            SET roster_revision = e.roster_revision + 1
            FROM locked WHERE e.id = locked.id;
            RETURN NULL;
        END;
        $roster$;
        CREATE TRIGGER {name} AFTER {action} ON native_{table}
            REFERENCING {old} {new}
            FOR EACH STATEMENT EXECUTE FUNCTION {name}();
        """, reverse_sql=f"""
        DROP TRIGGER {name} ON native_{table};
        DROP FUNCTION {name}();
        """)


class Migration(migrations.Migration):
    dependencies = [('native', '0048_identity_retry_evidence')]
    operations = [
        migrations.AddField(
            model_name='edition', name='roster_revision',
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
        migrations.AddIndex(
            model_name='recording',
            index=models.Index(KeyTextTransform('recording', KeyTransform('local_link', 'provenance')),
                               name='native_record_local_mbid'),
        ),
        migrations.AddIndex(
            model_name='event',
            index=models.Index(KeyTransform('target_subject', 'data'), KeyTransform('field', 'data'),
                               models.F('id').desc(), condition=models.Q(kind='manual_metadata_merge'),
                               name='native_fact_merge_history'),
        ),
        migrations.AddIndex(
            model_name='reviewcandidate',
            index=models.Index(fields=['review', 'id'], name='native_review_candidate_id'),
        ),
        migrations.AddIndex(
            model_name='reviewdecision',
            index=models.Index(KeyTextTransform('edition_uuid', KeyTransform('candidate', 'decision')),
                               condition=models.Q(decision__action='approve'),
                               name='native_approved_edition'),
        ),
        *(roster_trigger(*change) for change in CHANGES),
    ]
