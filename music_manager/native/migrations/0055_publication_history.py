"""Page unresolved destinations globally and within a single edition."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0054_decision_paging')]
    operations = [
        migrations.AddIndex(
            model_name='job',
            index=models.Index(
                fields=['edition', 'id'], name='native_pub_history_edition',
                condition=models.Q(kind='publish') & (
                    models.Q(state='blocked') | models.Q(result__has_key='open_publication_history') | models.Q(result__unresolved_destinations__0__isnull=False)),
            ),
        ),
        migrations.AddIndex(
            model_name='job',
            index=models.Index(
                fields=['id'], name='native_pub_history_cursor',
                condition=models.Q(kind='publish') & (
                    models.Q(state='blocked') | models.Q(result__has_key='open_publication_history') | models.Q(result__unresolved_destinations__0__isnull=False)),
            ),
        ),
    ]
