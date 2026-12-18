from django.db import migrations, models

def backfill(apps,schema_editor):
    Edition=apps.get_model('native','Edition')
    # Existing native rows only. The original release-group credit is the
    # best available historical album-level credit until provider reconciliation.
    for row in Edition.objects.select_related('album__artist').filter(album_artist__isnull=True).iterator(chunk_size=1000):
        if row.album.artist_id:
            Edition.objects.filter(pk=row.pk).update(album_artist_id=row.album.artist_id,album_artist_credit=row.album.artist.name,provenance={**row.provenance,'album_artist_source':'historical_album_credit'})

class Migration(migrations.Migration):
    dependencies=[('native','0003_publication_queue')]
    operations=[
        migrations.AddField(model_name='edition',name='album_artist',field=models.ForeignKey('native.artist',on_delete=models.PROTECT,null=True,blank=True,related_name='credited_editions')),
        migrations.AddField(model_name='edition',name='album_artist_credit',field=models.TextField(default='',blank=True)),
        migrations.RunPython(backfill,migrations.RunPython.noop),
    ]
