import django.db.models.deletion
from django.db import migrations, models


def attach_existing_class_subjects(apps, schema_editor):
    TimetableSlot = apps.get_model("smsApp", "TimetableSlot")
    for slot in TimetableSlot.objects.select_related("teaching_assignment").all().iterator():
        slot.class_subject_id = slot.teaching_assignment.class_subject_id
        slot.save(update_fields=["class_subject"])


class Migration(migrations.Migration):
    dependencies = [("smsApp", "0034_curriculum_specific_timetable_periods")]

    operations = [
        migrations.AddField(
            model_name="classsubject",
            name="weekly_lessons",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="classsubject",
            name="double_lessons_per_week",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="classsubject",
            name="is_compulsory",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="classsubject",
            name="elective_group",
            field=models.CharField(blank=True, max_length=40),
        ),
        migrations.AddField(
            model_name="timetableslot",
            name="class_subject",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="timetable_slots",
                to="smsApp.classsubject",
            ),
        ),
        migrations.AlterField(
            model_name="timetableslot",
            name="teaching_assignment",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="timetable_slots",
                to="smsApp.teachingassignment",
            ),
        ),
        migrations.AlterField(
            model_name="timetableslot",
            name="teacher",
            field=models.ForeignKey(
                blank=True,
                null=True,
                editable=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="timetable_slots",
                to="smsApp.staff",
            ),
        ),
        migrations.RunPython(attach_existing_class_subjects, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="timetableslot",
            name="class_subject",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="timetable_slots",
                to="smsApp.classsubject",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="timetableslot",
            name="uniq_class_timetable_slot",
        ),
        migrations.AddConstraint(
            model_name="timetableslot",
            constraint=models.UniqueConstraint(
                fields=("class_subject", "term", "day_of_week", "period"),
                name="uniq_class_subject_timetable_slot",
            ),
        ),
    ]
