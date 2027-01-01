from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0057_best_match_placement')]
    operations = [
        migrations.AlterField(model_name='identificationoutcome', name='route', field=models.TextField()),
    ]
