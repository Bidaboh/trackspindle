from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0022_permanent_move_evidence')]
    operations = [
        migrations.AddField(
            model_name='edition', name='local_state',
            field=models.CharField(max_length=12, blank=True, default=''),
        ),
    ]
