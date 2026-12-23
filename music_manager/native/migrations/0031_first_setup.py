"""Existing control rows always remain established, regardless of account status."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0030_fact_decisions')]
    operations = [
        migrations.AddField(model_name='control', name='setup_phase',
                            field=models.CharField(max_length=16, default='ready')),
        migrations.AddField(model_name='control', name='setup_access',
                            field=models.JSONField(default=dict, blank=True)),
        migrations.AlterField(model_name='control', name='paused',
                              field=models.BooleanField(default=True)),
    ]
