from django.contrib.postgres.indexes import GinIndex
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native','0038_catalog_search')]
    operations = [
        migrations.AddIndex(model_name='artwork',index=models.Index(fields=['sha256'],name='native_cover_digest')),
        migrations.CreateModel(name='IdentityProgress',fields=[
            ('job',models.OneToOneField('native.job',primary_key=True,on_delete=models.CASCADE)),
            ('review',models.ForeignKey('native.review',null=True,on_delete=models.PROTECT)),
            ('keys',models.JSONField(default=list)),
            ('status',models.CharField(max_length=48,default='')),
            ('reason',models.CharField(max_length=64,default='')),
            ('profile',models.CharField(max_length=16,default='')),
            ('family',models.CharField(max_length=32,default='')),
            ('category',models.CharField(max_length=24,default='')),
            ('stage',models.CharField(max_length=24,default='')),
            ('outcome',models.CharField(max_length=24,default='')),
            ('revision',models.CharField(max_length=64,default='')),
            ('automatic',models.PositiveIntegerField(default=0)),
            ('updated_at',models.DateTimeField(auto_now=True)),
        ]),
        migrations.AddIndex(model_name='identityprogress',index=GinIndex(fields=['keys'],name='native_identity_signals')),
        migrations.AddIndex(model_name='identityprogress',index=models.Index(fields=['status','job'],name='native_identity_changed')),
        migrations.CreateModel(name='IdentityNotice',fields=[
            ('id',models.BigAutoField(primary_key=True)),
            ('keys',models.JSONField(default=list)),
            ('reason',models.CharField(max_length=64)),
            ('cursor',models.UUIDField(null=True)),
            ('created_at',models.DateTimeField(auto_now_add=True)),
        ]),
    ]
