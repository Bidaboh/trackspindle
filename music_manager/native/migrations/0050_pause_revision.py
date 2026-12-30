"""Bind dashboard commands to a particular processing transition."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0049_review_revisions')]
    operations = [
        migrations.AddField(model_name='control', name='pause_revision',
                            field=models.PositiveBigIntegerField(default=0)),
    ]
