from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('native', '0014_job_finished_at')]

    operations = [
        migrations.CreateModel(
            name='MetadataFact',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('artist', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='metadata_facts', to='native.artist')),
                ('album', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='metadata_facts', to='native.album')),
                ('edition', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='metadata_facts', to='native.edition')),
                ('recording', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='metadata_facts', to='native.recording')),
                ('track', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='metadata_facts', to='native.track')),
                ('asset', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='metadata_facts', to='native.audioasset')),
                ('field', models.CharField(max_length=64)),
                ('values', models.JSONField(default=list)),
                ('source', models.CharField(max_length=32)),
                ('source_entity', models.CharField(blank=True, default='', max_length=255)),
                ('rights', models.CharField(default='unreviewed', max_length=16)),
                ('confidence', models.FloatField(blank=True, null=True)),
                ('precision', models.CharField(blank=True, default='', max_length=32)),
                ('digest', models.CharField(max_length=64)),
                ('selected', models.BooleanField(default=False)),
                ('manual', models.BooleanField(default=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'constraints': [
                    models.CheckConstraint(condition=models.Q(artist__isnull=False,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True) | models.Q(artist__isnull=True,album__isnull=False,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=False,recording__isnull=True,track__isnull=True,asset__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=False,track__isnull=True,asset__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=False,asset__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=False), name='native_metadata_one_subject'),
                    models.UniqueConstraint(fields=['artist','album','edition','recording','track','asset','field','source','source_entity','digest'],
                        nulls_distinct=False, name='native_metadata_fact_unique'),
                    models.UniqueConstraint(fields=['artist','album','edition','recording','track','asset','field'], condition=models.Q(selected=True),
                        nulls_distinct=False, name='native_metadata_fact_selected'),
                    models.CheckConstraint(condition=models.Q(rights__in=['unreviewed','allowed','withheld']),
                        name='native_metadata_fact_rights'),
                    models.CheckConstraint(condition=models.Q(confidence__isnull=True) | models.Q(confidence__gte=0,confidence__lte=1),
                        name='native_metadata_confidence'),
                ],
                'indexes': [models.Index(fields=['field','selected'],name='native_metadata_field')],
            },
        ),
    ]
