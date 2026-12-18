from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0012_alter_album_merged_into_alter_artist_merged_into')]

    operations = [
        migrations.AddField(
            model_name='location',
            name='portable_signature',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
    ]
