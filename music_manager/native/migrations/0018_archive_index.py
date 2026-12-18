from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0017_metadata_requests')]
    operations = [
        migrations.CreateModel(
            name='ArchiveEntry',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('generation', models.UUIDField()),
                ('name', models.CharField(max_length=255)),
                ('available', models.BooleanField()),
                ('created', models.CharField(default='', max_length=64)),
                ('details', models.JSONField(default=dict)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=['generation', 'name'], name='native_archive_name')],
                'indexes': [models.Index(fields=['generation', 'available', '-created', 'name'], name='native_archive_page')],
            },
        ),
    ]
