from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native','0036_reconsideration')]
    operations = [
        migrations.AddField(model_name='identificationoutcome',name='profile',
            field=models.CharField(max_length=16,default='unknown')),
        migrations.AddField(model_name='identificationoutcome',name='gates',
            field=models.JSONField(default=dict)),
        migrations.AddField(model_name='identificationoutcome',name='initial_track',
            field=models.UUIDField(null=True)),
        migrations.AddField(model_name='identificationoutcome',name='revised',
            field=models.BooleanField(default=False)),
        migrations.AddIndex(model_name='identificationoutcome',
            index=models.Index(fields=['-created_at','job'],name='native_recent_decisions')),
    ]
