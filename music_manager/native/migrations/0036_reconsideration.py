import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native','0035_identification_scope')]
    operations = [
        migrations.CreateModel(name='Reconsideration',fields=[
            ('id',models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)),
            ('actor',models.PositiveBigIntegerField(db_index=True)),
            ('scope',models.JSONField()),
            ('policy',models.JSONField()),
            ('state',models.CharField(max_length=20,default='previewing',db_index=True)),
            ('cursor',models.UUIDField(null=True)),
            ('total',models.PositiveBigIntegerField(default=0)),
            ('counts',models.JSONField(default=dict)),
            ('created_at',models.DateTimeField(auto_now_add=True)),
            ('updated_at',models.DateTimeField(auto_now=True)),
        ]),
        migrations.CreateModel(name='ReconsiderItem',fields=[
            ('id',models.BigAutoField(primary_key=True)),
            ('plan',models.ForeignKey('native.reconsideration',on_delete=models.CASCADE)),
            ('review',models.ForeignKey('native.review',on_delete=models.PROTECT)),
            ('version',models.JSONField()),
            ('prediction',models.CharField(max_length=64)),
            ('state',models.CharField(max_length=24,default='pending')),
        ]),
        migrations.AddIndex(model_name='reconsideritem',index=models.Index(fields=['plan','state','id'],name='native_reconsider_pending')),
    ]
