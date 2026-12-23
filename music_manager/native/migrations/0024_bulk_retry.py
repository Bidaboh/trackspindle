import uuid
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0023_local_editions')]

    operations = [
        migrations.CreateModel(
            name='BulkRetryRequest',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('actor', models.PositiveBigIntegerField()),
                ('state', models.CharField(default='preparing', max_length=24)),
                ('scope', models.JSONField(default=dict)),
                ('cutoff', models.DateTimeField(default=django.utils.timezone.now)),
                ('cursor', models.UUIDField(blank=True, null=True)),
                ('expected_count', models.PositiveBigIntegerField(default=0)),
                ('selected_count', models.PositiveBigIntegerField(default=0)),
                ('queued_count', models.PositiveBigIntegerField(default=0)),
                ('skipped_count', models.PositiveBigIntegerField(default=0)),
                ('failed_count', models.PositiveBigIntegerField(default=0)),
                ('back', models.TextField(blank=True, default='')),
                ('message', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
            ],
            options={'indexes': [models.Index(fields=['state','created_at','id'], name='native_retry_req_state'),
                                 models.Index(fields=['actor','-created_at','id'], name='native_retry_req_actor')]},
        ),
        migrations.CreateModel(
            name='BulkRetryItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('expected_state', models.CharField(max_length=24)),
                ('expected_updated_at', models.DateTimeField()),
                ('outcome', models.CharField(default='pending', max_length=24)),
                ('message', models.TextField(blank=True, default='')),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                ('job', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.job')),
                ('request', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='items', to='native.bulkretryrequest')),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('request','job'), name='native_retry_item_unique')],
                     'indexes': [models.Index(fields=['request','outcome','id'], name='native_retry_item_state')]},
        ),
    ]
