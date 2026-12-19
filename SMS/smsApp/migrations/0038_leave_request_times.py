from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("smsApp", "0037_staff_kra_pin")]

    operations = [
        migrations.AddField(
            model_name="leaverequest",
            name="start_time",
            field=models.TimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="leaverequest",
            name="end_time",
            field=models.TimeField(blank=True, null=True),
        ),
    ]
