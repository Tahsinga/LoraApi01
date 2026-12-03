from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('loraApi', '0053_stocktransfer_repair_amount'),
    ]

    operations = [
        migrations.AddField(
            model_name='stocktransfer',
            name='reference',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='stockmovement',
            name='reference',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
    ]
