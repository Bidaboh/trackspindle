import uuid
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('native','0015_metadata_facts')]
    operations = [
        migrations.CreateModel(name='Work',fields=[
            ('id',models.UUIDField(default=uuid.uuid4,editable=False,primary_key=True,serialize=False)),
            ('title',models.TextField(blank=True,default='')),
        ]),
        migrations.CreateModel(name='Medium',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('edition',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,to='native.edition')),
            ('position',models.PositiveIntegerField()),
        ],options={'constraints':[models.UniqueConstraint(fields=['edition','position'],name='native_medium_position')]}),
        migrations.AddField(model_name='metadatafact',name='work',field=models.ForeignKey(blank=True,null=True,on_delete=django.db.models.deletion.PROTECT,related_name='metadata_facts',to='native.work')),
        migrations.AddField(model_name='metadatafact',name='medium',field=models.ForeignKey(blank=True,null=True,on_delete=django.db.models.deletion.PROTECT,related_name='metadata_facts',to='native.medium')),
        migrations.RemoveConstraint(model_name='metadatafact',name='native_metadata_one_subject'),
        migrations.RemoveConstraint(model_name='metadatafact',name='native_metadata_fact_unique'),
        migrations.RemoveConstraint(model_name='metadatafact',name='native_metadata_fact_selected'),
        migrations.AddConstraint(model_name='metadatafact',constraint=models.CheckConstraint(condition=models.Q(artist__isnull=False,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=False,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=False,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=False,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=False,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=False,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=False,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=False),name='native_metadata_one_subject')),
        migrations.AddConstraint(model_name='metadatafact',constraint=models.UniqueConstraint(fields=['artist','album','edition','recording','track','asset','work','medium','field','source','source_entity','digest'],nulls_distinct=False,name='native_metadata_fact_unique')),
        migrations.AddConstraint(model_name='metadatafact',constraint=models.UniqueConstraint(fields=['artist','album','edition','recording','track','asset','work','medium','field'],condition=models.Q(selected=True),nulls_distinct=False,name='native_metadata_fact_selected')),
        migrations.CreateModel(name='MetadataLink',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('edition',models.ForeignKey(to='native.edition',on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='metadata_links')),
            ('track',models.ForeignKey(to='native.track',on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='metadata_links')),
            ('recording',models.ForeignKey(to='native.recording',on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='metadata_links')),
            ('work',models.ForeignKey(to='native.work',on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='metadata_links')),
            ('target_artist',models.ForeignKey(to='native.artist',on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='metadata_incoming')),
            ('target_work',models.ForeignKey(to='native.work',on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='metadata_incoming')),
            ('role',models.CharField(max_length=128)),
            ('source_entity',models.CharField(max_length=36)),
            ('target_external',models.CharField(max_length=36)),
            ('details',models.JSONField(default=dict)),
            ('digest',models.CharField(max_length=64, unique=True)),
            ('created_at',models.DateTimeField(auto_now_add=True)),
        ],options={'constraints':[
            models.CheckConstraint(condition=models.Q(edition__isnull=False,track__isnull=True,recording__isnull=True,work__isnull=True) | models.Q(edition__isnull=True,track__isnull=False,recording__isnull=True,work__isnull=True) | models.Q(edition__isnull=True,track__isnull=True,recording__isnull=False,work__isnull=True) | models.Q(edition__isnull=True,track__isnull=True,recording__isnull=True,work__isnull=False),name='native_meta_link_subject'),
            models.CheckConstraint(condition=models.Q(target_artist__isnull=False,target_work__isnull=True) | models.Q(target_artist__isnull=True,target_work__isnull=False),name='native_meta_link_target'),
        ]}),
        migrations.AddField(model_name='job',name='enrichment_track',field=models.ForeignKey(blank=True,null=True,on_delete=django.db.models.deletion.PROTECT,to='native.track')),
        migrations.RemoveConstraint(model_name='job',name='native_job_source_or_edition'),
        migrations.AddConstraint(model_name='job',constraint=models.CheckConstraint(condition=models.Q(kind='publish',edition__isnull=False,location__isnull=True,enrichment_track__isnull=True)|models.Q(kind='enrich',edition__isnull=False,location__isnull=True,enrichment_track__isnull=False)|(~models.Q(kind__in=['publish','enrich']) & models.Q(location__isnull=False,enrichment_track__isnull=True)),name='native_job_source_or_edition')),
        migrations.AddConstraint(model_name='job',constraint=models.UniqueConstraint(fields=['enrichment_track'], condition=models.Q(kind='enrich',state__in=['queued','running']),name='native_active_enrichment')),
    ]
