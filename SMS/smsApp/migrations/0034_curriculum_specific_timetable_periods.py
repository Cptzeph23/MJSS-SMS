import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("smsApp", "0033_curriculum_and_class_link")]

    operations = [
        migrations.AddField(
            model_name="period",
            name="curriculum",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="timetable_periods",
                to="smsApp.curriculum",
            ),
        ),
        migrations.AddField(
            model_name="period",
            name="days_of_week",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.RemoveConstraint(
            model_name="period",
            name="uniq_period_name_per_school",
        ),
        migrations.AddConstraint(
            model_name="period",
            constraint=models.UniqueConstraint(
                condition=models.Q(curriculum__isnull=True),
                fields=("school", "name"),
                name="uniq_schoolwide_period_name",
            ),
        ),
        migrations.AddConstraint(
            model_name="period",
            constraint=models.UniqueConstraint(
                condition=models.Q(curriculum__isnull=False),
                fields=("school", "curriculum", "name"),
                name="uniq_period_name_per_curriculum",
            ),
        ),
        migrations.AlterModelOptions(
            name="period",
            options={"ordering": ["school", "curriculum__name", "order"]},
        ),
    ]
