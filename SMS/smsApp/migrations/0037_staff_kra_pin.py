from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("smsApp", "0036_unified_finance_manager_role")]

    operations = [
        migrations.AddField(
            model_name="staff",
            name="kra_pin",
            field=models.CharField(blank=True, max_length=50, verbose_name="KRA PIN"),
        ),
    ]
