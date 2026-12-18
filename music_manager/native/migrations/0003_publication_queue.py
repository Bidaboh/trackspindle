from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies=[('native','0002_review_sweep')]
    operations=[
        migrations.AddField(model_name='edition',name='publication_dirty',field=models.BooleanField(default=True,db_index=True)),
        migrations.AlterField(model_name='job',name='location',field=models.ForeignKey('native.location',on_delete=models.PROTECT,null=True,blank=True)),
        migrations.AddField(model_name='job',name='edition',field=models.ForeignKey('native.edition',on_delete=models.PROTECT,null=True,blank=True)),
        migrations.AddConstraint(model_name='job',constraint=models.UniqueConstraint(fields=['edition'],condition=models.Q(kind='publish',state__in=['queued','running']),name='native_active_publication')),
        migrations.AddConstraint(model_name='job',constraint=models.CheckConstraint(condition=models.Q(kind='publish',edition__isnull=False,location__isnull=True)|(~models.Q(kind='publish') & models.Q(location__isnull=False)),name='native_job_source_or_edition')),
    ]

