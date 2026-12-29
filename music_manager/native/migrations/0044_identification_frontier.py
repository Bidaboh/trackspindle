"""Native scheduling evidence. Historical outcomes and observations stay intact."""
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('native', '0043_identification_diagnostics')]
    operations = [
        migrations.CreateModel(
            name='IdentificationFrontierItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('job', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.job')),
                ('scope', models.CharField(max_length=64)),
                ('release_id', models.UUIDField()),
                ('state', models.CharField(default='unexamined', max_length=24)),
                ('cache_key', models.CharField(blank=True, default='', max_length=64)),
                ('manifest_digest', models.CharField(blank=True, default='', max_length=64)),
                ('reason', models.CharField(blank=True, default='', max_length=48)),
                ('expires_at', models.DateTimeField(blank=True, null=True)),
                ('last_attempt', models.PositiveBigIntegerField(default=0)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('job','scope','release_id'), name='native_frontier_unique')],
                'indexes': [models.Index(fields=['job','scope','state','expires_at'], name='native_frontier_state')],
            },
        ),
    ]
