import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('native', '0056_placement_return'),
    ]

    operations = [
        migrations.CreateModel(
            name='BestMatchPlacement',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('inferred', models.BooleanField(default=False)),
                ('explanation', models.JSONField(default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('asset', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.audioasset')),
                ('job', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.job')),
                ('track', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.track')),
            ],
            options={
                'indexes': [models.Index(condition=models.Q(('inferred', True)), fields=['track', 'asset'], name='native_best_match_inferred')],
                'constraints': [models.UniqueConstraint(fields=('asset', 'track'), name='native_best_match_asset_track')],
            },
        ),
    ]
