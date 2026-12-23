"""Align Django's primary-key serialization state with the existing columns."""
import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0039_identity_progress')]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name='identitynotice',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='identityprogress',
                    name='job',
                    field=models.OneToOneField(
                        to='native.job', on_delete=models.CASCADE,
                        primary_key=True, serialize=False,
                    ),
                ),
                migrations.AlterField(
                    model_name='reconsideration',
                    name='id',
                    field=models.UUIDField(
                        default=uuid.uuid4, editable=False,
                        primary_key=True, serialize=False,
                    ),
                ),
                migrations.AlterField(
                    model_name='reconsideritem',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
            ],
        ),
    ]
