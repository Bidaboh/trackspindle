"""Record catalog entry time without inventing timestamps for older editions."""
import django.utils.timezone
from django.db import migrations, models

# Recorded creation events follow their edition insert in the same transaction.
# Only use evidence tied to the original creation path, not later activity.
BACKFILL = """
UPDATE native_edition AS edition
SET added_at = evidence.created_at, added_at_inferred = true
FROM (
    SELECT e.id, MIN(m.created_at) AS created_at
    FROM native_edition e
    JOIN native_externalidentity m ON m.entity_id = e.id
    WHERE e.local_state = '' AND m.kind = 'edition'
      AND m.provider = 'musicbrainz'
      AND m.external_id = e.provenance->>'release'
      AND m.evidence->>'source' = 'validated release manifest'
    GROUP BY e.id
) evidence
WHERE edition.id = evidence.id AND edition.added_at IS NULL;

UPDATE native_edition AS edition
SET added_at = evidence.created_at, added_at_inferred = true
FROM (
    SELECT e.id, MIN(ev.created_at) AS created_at
    FROM native_event ev
    JOIN native_edition e ON e.id::text = ev.data->>'edition'
    WHERE e.local_state <> '' AND (
        (ev.kind = 'local_tracklist' AND ev.data->>'action' = 'created'
         AND e.provenance->>'source' = 'local_catalog')
        OR
        (ev.kind = 'review_decision' AND ev.message = 'Approved manual placement'
         AND e.provenance->>'source' = 'manual'
         AND e.provenance->>'review' = ev.data->>'review')
    )
    GROUP BY e.id
) evidence
WHERE edition.id = evidence.id AND edition.added_at IS NULL;
"""


class Migration(migrations.Migration):
    dependencies = [('native', '0024_bulk_retry')]

    operations = [
        migrations.AddField(
            model_name='edition', name='added_at',
            field=models.DateTimeField(null=True, blank=True, editable=False),
        ),
        migrations.AddField(
            model_name='edition', name='added_at_inferred',
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunSQL(BACKFILL, reverse_sql=migrations.RunSQL.noop),
        migrations.AlterField(
            model_name='edition', name='added_at',
            field=models.DateTimeField(null=True, blank=True, default=django.utils.timezone.now, editable=False),
        ),
        migrations.AddIndex(
            model_name='edition',
            index=models.Index(models.F('added_at').desc(nulls_last=True), models.F('id').desc(),
                               name='native_edition_added_order'),
        ),
    ]
