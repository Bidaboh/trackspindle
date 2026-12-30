"""Support the timestamp and ID ordering used for historical decisions."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0053_retention_criteria')]
    operations = [
        migrations.AddIndex(
            model_name='reviewdecision',
            index=models.Index(fields=['-created_at', 'id'], name='native_decision_recent'),
        ),
    ]
