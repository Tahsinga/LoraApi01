from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('loraApi', '0055_productidcounter'),
    ]

    operations = [
        migrations.CreateModel(
            name='BranchVisibility',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('branch', models.CharField(max_length=255, unique=True)),
                ('show_in_main_stock', models.BooleanField(default=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={'ordering': ['branch']},
        ),
    ]
