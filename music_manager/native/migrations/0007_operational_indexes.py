from django.db import migrations,models
from django.contrib.postgres.operations import TrigramExtension
from django.contrib.postgres.indexes import GinIndex,OpClass
from django.db.models.functions import Upper
from django.db.models.fields.json import KeyTransform

class Migration(migrations.Migration):
    dependencies=[('native','0006_retry_baseline')]
    operations=[
        TrigramExtension(),
        migrations.AddField(model_name='edition',name='artwork_retry_at',field=models.DateTimeField(null=True,blank=True,db_index=True)),
        migrations.AddIndex(model_name='artist',index=GinIndex(OpClass(Upper('name'),name='gin_trgm_ops'),name='native_artist_name_trgm')),
        migrations.AddIndex(model_name='artist',index=models.Index(fields=['normalized_name','id'],name='native_artist_order')),
        migrations.AddIndex(model_name='album',index=GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_album_title_trgm')),
        migrations.AddIndex(model_name='edition',index=GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_edition_title_trgm')),
        migrations.AddIndex(model_name='edition',index=GinIndex(OpClass(Upper('album_artist_credit'),name='gin_trgm_ops'),name='native_edition_credit_trgm')),
        migrations.AddIndex(model_name='recording',index=GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_record_title_trgm')),
        migrations.AddIndex(model_name='track',index=GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_track_title_trgm')),
        migrations.AddIndex(model_name='location',index=GinIndex(OpClass(Upper('relative_path'),name='gin_trgm_ops'),name='native_location_path_trgm')),
        migrations.AddIndex(model_name='location',index=models.Index(fields=['role','id'],name='native_location_order')),
        migrations.AddIndex(model_name='location',index=models.Index(fields=['track','asset'],condition=models.Q(role='pre-share',present=True),name='native_pre_share_present')),
        migrations.AddIndex(model_name='location',index=models.Index(fields=['asset','track'],condition=models.Q(role__in=['pre-share','jellyfin'],present=True),name='native_permanent_asset')),
        migrations.AddIndex(model_name='job',index=models.Index(fields=['-created_at','id'],name='native_job_order')),
        migrations.AddIndex(model_name='job',index=models.Index(fields=['state','-created_at','id'],name='native_job_state_order')),
        migrations.AddIndex(model_name='job',index=models.Index(fields=['-priority','created_at','id'],condition=models.Q(state='queued'),name='native_job_ready_order')),
        migrations.AddIndex(model_name='review',index=models.Index(fields=['state','-created_at','id'],name='native_review_order')),
        migrations.AddIndex(model_name='reviewcandidate',index=models.Index(KeyTransform('release_id','evidence'),name='native_candidate_release')),
        migrations.AddIndex(model_name='fileoperation',index=models.Index(fields=['state','-created_at','id'],name='native_operation_state')),
        migrations.AddIndex(model_name='maintenanceevent',index=models.Index(fields=['kind','state','-id'],name='native_maintenance_state')),
        migrations.AddIndex(model_name='publication',index=models.Index(fields=['state','profile'],name='native_publication_state')),
        migrations.CreateModel(name='Statistics',fields=[
            ('key',models.CharField(max_length=32,primary_key=True,serialize=False)),
            ('data',models.JSONField(default=dict)),
            ('refreshed_at',models.DateTimeField(auto_now=True)),
        ]),
    ]
