from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('loraApi', '0060_pos_user_delete_action'),
    ]

    operations = [
        migrations.CreateModel(
            name='BranchSalesDay',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('branch', models.CharField(max_length=255)),
                ('sale_date', models.DateField()),
                ('receipts', models.PositiveIntegerField(default=0)),
                ('total_usd', models.DecimalField(decimal_places=6, default=0, max_digits=24)),
                ('cashiers', models.JSONField(blank=True, default=list)),
                ('cancelled', models.JSONField(blank=True, default=list)),
                ('updated_at', models.DateTimeField()),
            ],
            options={'ordering': ['-sale_date', 'branch']},
        ),
        migrations.AddConstraint(
            model_name='branchsalesday',
            constraint=models.UniqueConstraint(fields=('sale_date', 'branch'), name='uniq_branch_sales_day'),
        ),
        migrations.CreateModel(
            name='SalesReportPrint',
            fields=[
                ('job_id', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('print_branch', models.CharField(max_length=255)),
                ('report_branch', models.CharField(max_length=255)),
                ('report_date', models.DateField()),
                ('cashier', models.CharField(blank=True, default='', max_length=150)),
                ('title', models.CharField(blank=True, default='', max_length=255)),
                ('lines', models.JSONField(blank=True, default=list)),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('sent', 'Sent to printer'), ('printed', 'Printed'), ('failed', 'Failed'), ('cancelled', 'Cancelled')], default='pending', max_length=20)),
                ('error', models.TextField(blank=True, default='')),
                ('requested_by', models.CharField(blank=True, default='', max_length=255)),
                ('requested_at', models.DateTimeField(auto_now_add=True)),
                ('sent_at', models.DateTimeField(blank=True, null=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
            ],
            options={'ordering': ['-requested_at']},
        ),
    ]
