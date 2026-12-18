from django.db import migrations,models

class Migration(migrations.Migration):
    dependencies=[('native','0009_managed_locations')]
    operations=[
        migrations.AddField(model_name='job',name='blocking_adoption',field=models.BooleanField(default=True)),
        migrations.AddIndex(model_name='job',index=models.Index(fields=['state','id'],condition=models.Q(kind='adopt',blocking_adoption=True),name='native_initial_adopt')),
        migrations.AddIndex(model_name='location',index=models.Index(fields=['track','asset','id'],condition=models.Q(managed=True,present=True),name='native_managed_track_asset')),
    ]
