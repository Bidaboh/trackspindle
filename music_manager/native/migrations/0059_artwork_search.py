from django.db import migrations, models
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone


def revisit(apps, schema_editor):
    db = schema_editor.connection.alias
    editions = apps.get_model('native','Edition').objects.using(db)
    covers = apps.get_model('native','Artwork').objects.filter(edition_id=OuterRef('pk'))
    audio = apps.get_model('native','Location').objects.filter(track__edition_id=OuterRef('pk'),
        role='jellyfin',present=True,managed=True,asset__isnull=False)
    editions.filter(Exists(audio),~Exists(covers),local_state='').filter(
        Q(provenance__artwork_review__isnull=True)|Q(provenance__artwork_review__choice='automatic')
    ).update(artwork_retry_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [('native','0058_identification_route')]
    operations = [
        migrations.AddField(model_name='edition',name='artwork_search',
                            field=models.JSONField(default=dict,blank=True)),
        migrations.RunPython(revisit,migrations.RunPython.noop),
    ]
