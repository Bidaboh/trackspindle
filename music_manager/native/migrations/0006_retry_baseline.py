from django.db import migrations,models

class Migration(migrations.Migration):
    dependencies=[('native','0005_catalog_merges')]
    operations=[migrations.AddField(model_name='job',name='retry_baseline',field=models.PositiveBigIntegerField(default=0))]
