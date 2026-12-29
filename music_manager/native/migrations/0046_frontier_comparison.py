"""Current source-scoped deterministic comparison projection."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0045_identification_hypotheses')]
    operations = [
        migrations.AddField(model_name='identificationfrontieritem', name='comparison_scope',
                            field=models.CharField(max_length=64, blank=True, default='')),
        migrations.AddField(model_name='identificationfrontieritem', name='comparison',
                            field=models.JSONField(default=dict, blank=True)),
    ]
