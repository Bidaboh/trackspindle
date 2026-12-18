from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0018_archive_index')]
    operations = [
        migrations.AddIndex(
            model_name='edition',
            index=models.Index(fields=['id'],condition=models.Q(publication_dirty=True),name='native_dirty_edition_order'),
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['available_at','id'],condition=models.Q(state='queued'),name='native_queued_wait'),
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['id'],condition=models.Q(state__in=['queued','failed']),name='native_stale_cursor'),
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(fields=['edition'],condition=models.Q(kind__in=['publish','metadata_update'],state__in=['queued','running']),name='native_edition_work'),
        ),
        migrations.AddIndex(
            model_name='maintenanceevent',
            index=models.Index(fields=['kind','-id'],name='native_recent_maintenance'),
        ),
    ]
