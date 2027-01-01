import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('native', '0055_publication_history'),
    ]

    operations = [
        migrations.CreateModel(
            name='PlacementReturn',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('generation', models.PositiveBigIntegerField()),
                ('restored_at', models.DateTimeField(blank=True, null=True)),
                ('asset', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.audioasset')),
                ('location', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.location')),
                ('review', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.review')),
                ('track', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='native.track')),
            ],
            options={
                'indexes': [models.Index(condition=models.Q(('restored_at', None)), fields=['asset', 'track'], name='native_disputed_placement')],
                'constraints': [models.UniqueConstraint(condition=models.Q(('restored_at', None)), fields=('location', 'generation'), name='native_detached_generation')],
            },
        ),
    ]
