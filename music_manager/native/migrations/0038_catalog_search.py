from django.contrib.postgres.indexes import GinIndex
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native','0037_profile_outcomes')]
    operations = [
        migrations.AddIndex(model_name='metadatafact',index=GinIndex(fields=['values'],
            condition=models.Q(selected=True),name='native_selected_values')),
    ]
