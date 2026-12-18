from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0019_scheduling_indexes')]
    operations = [
        migrations.CreateModel(
            name='PermanentChange',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(max_length=24)),
                ('generation', models.PositiveBigIntegerField()),
                ('signature', models.CharField(max_length=64)),
                ('previous_asset', models.UUIDField(null=True)),
                ('previous_track', models.UUIDField(null=True)),
                ('was_managed', models.BooleanField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('location', models.ForeignKey(on_delete=models.PROTECT, to='native.location')),
            ],
            options={'indexes': [
                models.Index(fields=['location','-id'], name='native_change_history'),
                models.Index(fields=['kind','-id'], name='native_change_kind'),
            ]},
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['id'], condition=models.Q(kind='adopt',state='review'),
                               name='native_adopt_review_cursor'),
        ),
        migrations.AddIndex(
            model_name='location',
            index=models.Index(fields=['role','id'], condition=models.Q(present=True,track__isnull=True),
                               name='native_unplaced_path'),
        ),
    ]
