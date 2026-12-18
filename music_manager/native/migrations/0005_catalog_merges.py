from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies=[('native','0004_edition_album_artist')]
    operations=[
        migrations.AddField(model_name='artist',name='merged_into',field=models.ForeignKey('self',on_delete=models.PROTECT,null=True,blank=True,related_name='merged_artists')),
        migrations.AddField(model_name='album',name='merged_into',field=models.ForeignKey('self',on_delete=models.PROTECT,null=True,blank=True,related_name='merged_albums')),
    ]
