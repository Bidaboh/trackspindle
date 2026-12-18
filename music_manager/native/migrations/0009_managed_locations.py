from django.db import migrations,models

class Migration(migrations.Migration):
    dependencies=[('native','0008_metadata_copies')]
    operations=[migrations.AddField(model_name='location',name='managed',field=models.BooleanField(default=False))]
