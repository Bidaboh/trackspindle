import uuid
from django.db import migrations, models
import django.db.models.deletion
from django.db.models.fields.json import KeyTransform

PROTECT = django.db.models.deletion.PROTECT

def fk(to, **kwargs):
    return models.ForeignKey(to='native.'+to,on_delete=PROTECT,**kwargs)

def pk():
    return models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')

def timestamps():
    return [('created_at',models.DateTimeField(auto_now_add=True)),
            ('updated_at',models.DateTimeField(auto_now=True)),
            ('finished_at',models.DateTimeField(null=True,blank=True))]

SOURCE = models.Q(kind='publish',edition__isnull=False,location__isnull=True,enrichment_track__isnull=True,enrichment_artist__isnull=True)|models.Q(kind='enrich',edition__isnull=False,location__isnull=True,enrichment_track__isnull=False,enrichment_artist__isnull=True)|models.Q(kind='enrich_artist',edition__isnull=True,location__isnull=True,enrichment_track__isnull=True,enrichment_artist__isnull=False)|(~models.Q(kind__in=['publish','enrich','enrich_artist']) & models.Q(location__isnull=False,enrichment_track__isnull=True,enrichment_artist__isnull=True))

class Migration(migrations.Migration):
    dependencies = [('native','0016_metadata_enrichment')]
    operations = [
        migrations.AddField(model_name='job',name='enrichment_artist',field=fk('artist',null=True,blank=True)),
        migrations.RemoveConstraint(model_name='job',name='native_job_source_or_edition'),
        migrations.AddConstraint(model_name='job',constraint=models.CheckConstraint(condition=SOURCE,name='native_job_source_or_edition')),
        migrations.AddConstraint(model_name='job',constraint=models.UniqueConstraint(fields=['enrichment_artist'],condition=models.Q(kind='enrich_artist',state__in=['queued','running']),name='native_active_artist_enrich')),
        migrations.AddIndex(model_name='job',index=models.Index(KeyTransform('track_id','result'),KeyTransform('asset_id','result'),condition=models.Q(kind='metadata_update',state__in=['queued','running','failed','blocked']),name='native_meta_active_group')),
        migrations.AddIndex(model_name='track',index=models.Index(fields=['edition','id'],name='native_track_edition_cursor')),
        migrations.CreateModel(name='MetadataRequest',fields=[
            ('id',models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False,serialize=False)),
            ('scope',models.CharField(max_length=16)),
            ('track',fk('track',null=True,blank=True)),('edition',fk('edition',null=True,blank=True)),('artist',fk('artist',null=True,blank=True)),
            ('mode',models.CharField(max_length=16)),('refresh_share',models.BooleanField(default=False)),
            ('restart_failed',models.BooleanField(default=False)),('actor',models.PositiveBigIntegerField()),
            ('state',models.CharField(max_length=24,default='queued')),
            ('cursor_edition',models.UUIDField(null=True,blank=True)),('cursor_track',models.UUIDField(null=True,blank=True)),
            ('expanded',models.BooleanField(default=False)),('details',models.JSONField(default=dict)),('counts',models.JSONField(default=dict)),
            *timestamps(),
        ],options={'indexes':[models.Index(fields=['state','created_at','id'],name='native_meta_req_state'),
                             models.Index(fields=['-created_at','id'],name='native_meta_req_order')],
                  'constraints':[
                      models.UniqueConstraint(fields=['state'],condition=models.Q(state='running'),name='native_one_meta_request'),
                      models.CheckConstraint(condition=models.Q(scope='track',track__isnull=False,edition__isnull=True,artist__isnull=True)|models.Q(scope='edition',track__isnull=True,edition__isnull=False,artist__isnull=True)|models.Q(scope='artist',track__isnull=True,edition__isnull=True,artist__isnull=False)|models.Q(scope='library',track__isnull=True,edition__isnull=True,artist__isnull=True),name='native_meta_req_scope'),
                      models.CheckConstraint(condition=models.Q(mode__in=['enrich','apply','enrich_apply']),name='native_meta_req_mode'),
                  ]}),
        migrations.CreateModel(name='MetadataRequestItem',fields=[
            ('id',pk()),('request',fk('metadatarequest',related_name='items')),('kind',models.CharField(max_length=16)),
            ('edition',fk('edition',null=True,blank=True)),('track',fk('track',null=True,blank=True)),
            ('phase',models.CharField(max_length=24,default='ready')),('outcome',models.CharField(max_length=24,default='pending')),
            ('details',models.JSONField(default=dict)),*timestamps(),
        ],options={'indexes':[models.Index(fields=['request','outcome','kind','id'],name='native_meta_item_active'),
                             models.Index(fields=['request','edition','kind','outcome'],name='native_meta_item_edition'),
                             models.Index(fields=['request','id'],name='native_meta_item_order')],
                  'constraints':[
                      models.UniqueConstraint(fields=['request','track'],condition=models.Q(kind='track'),name='native_meta_item_track'),
                      models.UniqueConstraint(fields=['request','edition'],condition=models.Q(kind='edition'),name='native_meta_item_album'),
                      models.UniqueConstraint(fields=['request'],condition=models.Q(kind='artist'),name='native_meta_item_artist'),
                      models.CheckConstraint(condition=models.Q(kind='track',track__isnull=False,edition__isnull=False)|models.Q(kind='edition',track__isnull=True,edition__isnull=False)|models.Q(kind='artist',track__isnull=True,edition__isnull=True),name='native_meta_item_kind'),
                  ]}),
        migrations.CreateModel(name='MetadataRequestTask',fields=[
            ('id',pk()),('item',fk('metadatarequestitem',related_name='tasks')),
            ('kind',models.CharField(max_length=16)),('asset',fk('audioasset',null=True,blank=True)),
            ('anchor',fk('location',null=True,blank=True)),('generation',models.PositiveBigIntegerField(default=0)),
            ('job',fk('job',null=True,blank=True,related_name='metadata_request_tasks')),
            ('outcome',models.CharField(max_length=24,default='planned')),('message',models.TextField(blank=True,default='')),
            ('created_at',models.DateTimeField(auto_now_add=True)),('finished_at',models.DateTimeField(null=True,blank=True)),
        ],options={'indexes':[models.Index(fields=['item','outcome','id'],name='native_meta_task_state'),
                             models.Index(fields=['job','outcome'],name='native_meta_task_job'),
                             models.Index(fields=['item','id'],name='native_meta_task_order')],
                  'constraints':[
                      models.UniqueConstraint(fields=['item','kind','asset'],nulls_distinct=False,name='native_meta_task_member'),
                      models.CheckConstraint(condition=models.Q(kind='apply',asset__isnull=False,anchor__isnull=False)|models.Q(kind__in=['enrich','artist','share'],asset__isnull=True,anchor__isnull=True),name='native_meta_task_kind'),
                  ]}),
    ]
