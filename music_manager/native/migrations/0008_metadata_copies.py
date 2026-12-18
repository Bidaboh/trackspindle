from django.db import migrations,models

class Migration(migrations.Migration):
    dependencies=[('native','0007_operational_indexes')]
    operations=[
        migrations.CreateModel(name='MetadataCopy',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('tag_signature',models.CharField(max_length=64)),
            ('proof',models.JSONField(default=dict)),
            ('created_at',models.DateTimeField(auto_now_add=True)),
            ('source',models.ForeignKey(on_delete=models.PROTECT,related_name='metadata_outputs',to='native.audioasset')),
            ('output',models.ForeignKey(on_delete=models.PROTECT,related_name='metadata_inputs',to='native.audioasset')),
            ('track',models.ForeignKey(on_delete=models.PROTECT,to='native.track')),
        ],options={'constraints':[models.UniqueConstraint(fields=['source','output','track','tag_signature'],name='native_metadata_copy_unique')],
          'indexes':[models.Index(fields=['source','track'],name='native_metadata_source_track'),models.Index(fields=['output','track'],name='native_metadata_output_track')]}),
    ]
