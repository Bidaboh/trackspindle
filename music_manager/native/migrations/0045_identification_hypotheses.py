"""Scoped hypotheses and validated frontier exclusion certificates."""
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('native', '0044_identification_frontier')]
    operations = [
        migrations.AddField(model_name='identificationfrontieritem', name='exclusion_scope',
                            field=models.CharField(max_length=64, blank=True, default='')),
        migrations.CreateModel(
            name='IdentificationHypothesis',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('source_sha256', models.CharField(max_length=64)),
                ('axis', models.CharField(max_length=16)),
                ('namespace', models.CharField(max_length=16)),
                ('key', models.CharField(max_length=64)),
                ('identity', models.JSONField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('job', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.job')),
            ],
            options={'constraints': [models.UniqueConstraint(
                fields=('job','source_sha256','axis','namespace','key'), name='native_hypothesis_key')]},
        ),
        migrations.CreateModel(
            name='IdentificationEvidenceLink',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('evidence', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.evidence')),
                ('hypothesis', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.identificationhypothesis')),
                ('relation', models.CharField(max_length=24)),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('hypothesis','evidence','relation'),
                                                               name='native_hypothesis_observation')]},
        ),
    ]
