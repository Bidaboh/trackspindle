from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0034_identification_outcome')]
    operations = [
        migrations.AddField(model_name='job',name='identification_scope',
                            field=models.CharField(max_length=64, null=True, blank=True)),
        migrations.AddIndex(model_name='job', index=models.Index(fields=['identification_scope','state'],
            condition=models.Q(state__in=['queued','running'],identification_scope__isnull=False),
            name='native_id_wait_scope')),
    ]
