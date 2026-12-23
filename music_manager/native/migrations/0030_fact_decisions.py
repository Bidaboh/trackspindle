"""Index the existing per-field staff decision log without rewriting evidence."""
from django.db import migrations, models
from django.db.models.fields.json import KeyTransform


class Migration(migrations.Migration):
    dependencies = [('native', '0029_operational_statistics')]
    operations = [
        migrations.AddIndex(
            model_name='event',
            index=models.Index(KeyTransform('subject', 'data'), KeyTransform('scope', 'data'),
                         KeyTransform('field', 'data'), models.F('id').desc(),
                         condition=models.Q(kind='manual_metadata_fact'), name='native_fact_decision_history'),
        ),
    ]
