from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies=[('native','0001_initial')]
    operations=[migrations.AddField(model_name='control',name='review_sweeping',field=models.BooleanField(default=False))]

