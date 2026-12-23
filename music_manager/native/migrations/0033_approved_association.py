from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0032_album_observation')]
    operations = [
        migrations.CreateModel(name='ApprovedAssociation', fields=[
            ('decision', models.OneToOneField(to='native.reviewdecision', primary_key=True,
                                              serialize=False, on_delete=models.PROTECT)),
            ('scope', models.CharField(max_length=16)),
            ('lookup', models.CharField(max_length=64, db_index=True)),
            ('target', models.CharField(max_length=96)),
            ('revision', models.PositiveBigIntegerField(default=1)),
            ('updated_at', models.DateTimeField(auto_now=True)),
        ]),
    ]
