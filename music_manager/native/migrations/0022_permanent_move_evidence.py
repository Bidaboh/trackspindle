from django.db import migrations, models


PERMANENT = models.Q(role__in=['pre-share', 'share', 'jellyfin'])


class Migration(migrations.Migration):
    dependencies = [('native', '0021_statistics_dirty')]
    operations = [
        migrations.AddField(
            model_name='permanentchange',
            name='portable_signature',
            field=models.CharField(max_length=64, blank=True, default=''),
        ),
        migrations.AddIndex(
            model_name='location',
            index=models.Index(fields=['asset', 'id'], condition=PERMANENT,
                               name='native_move_asset_order'),
        ),
        migrations.AddIndex(
            model_name='location',
            index=models.Index(fields=['track', 'id'], condition=PERMANENT,
                               name='native_move_track_order'),
        ),
        migrations.AddIndex(
            model_name='location',
            index=models.Index(fields=['signature', 'id'], condition=PERMANENT,
                               name='native_move_signature_order'),
        ),
        migrations.AddIndex(
            model_name='location',
            index=models.Index(fields=['portable_signature', 'id'], condition=PERMANENT,
                               name='native_move_portable_order'),
        ),
    ]
