from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0031_first_setup')]
    operations = [
        migrations.CreateModel(name='AlbumObservation', fields=[
            ('job', models.OneToOneField(to='native.job', primary_key=True,
                                        serialize=False, on_delete=models.CASCADE)),
            *[(field, models.CharField(max_length=64, blank=True, db_index=True))
              for field in ('folder', 'album', 'release', 'barcode')],
            ('evidence', models.JSONField(default=dict)),
        ]),
    ]
