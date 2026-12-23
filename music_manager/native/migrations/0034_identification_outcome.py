from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('native', '0033_approved_association')]
    operations = [
        migrations.CreateModel(name='IdentificationOutcome', fields=[
            ('job', models.OneToOneField(to='native.job', primary_key=True,
                                        serialize=False, on_delete=models.CASCADE)),
            ('route', models.CharField(max_length=48)),
            ('reason', models.CharField(max_length=96, blank=True)),
            ('second_pass', models.BooleanField(default=False)),
            ('family', models.CharField(max_length=32)),
            ('missing', models.PositiveSmallIntegerField(default=0)),
            ('acoustic', models.CharField(max_length=24)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
        ]),
    ]
