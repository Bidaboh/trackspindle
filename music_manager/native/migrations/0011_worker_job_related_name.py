from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0010_online_reconciliation')]
    operations = [
        migrations.AlterField(
            model_name='worker',
            name='job',
            field=models.ForeignKey(
                'native.job', on_delete=models.PROTECT, null=True,
                blank=True, related_name='active_workers',
            ),
        ),
    ]
