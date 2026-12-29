"""Nullable observations. Do not backfill a past decision from a later retry."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0042_live_notifications')]
    operations = [
        migrations.AddField(model_name=table, name=name, field=field())
        for table in ('review', 'identificationoutcome')
        for name, field in (
            ('diagnostic', lambda: models.JSONField(null=True, blank=True)),
            ('diagnostic_code', lambda: models.CharField(max_length=64, null=True, blank=True, db_index=True)),
            ('diagnostic_engine', lambda: models.PositiveIntegerField(null=True, blank=True, db_index=True)),
        )
    ]
