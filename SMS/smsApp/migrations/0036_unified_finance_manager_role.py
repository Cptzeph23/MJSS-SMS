import django.db.models.deletion
from django.db import migrations, models


ROLE_CHOICES = [
    ("SUPER_ADMIN", "Super Admin"),
    ("MANAGER", "Manager"),
    ("FINANCE_MANAGER", "Finance Manager"),
    ("PRINCIPAL", "Principal"),
    ("DEPUTY_PRINCIPAL", "Deputy Principal"),
    ("TEACHER", "Teacher/Lecturer"),
    ("PARENT", "Parent/Guardian"),
    ("STUDENT", "Student"),
]


def migrate_legacy_roles(apps, schema_editor):
    User = apps.get_model("smsApp", "User")
    role_map = {
        "STAFF_ADMIN": "MANAGER",
        "ACADEMIC_ADMIN": "PRINCIPAL",
        "FINANCE_ADMIN": "FINANCE_MANAGER",
        "ACCOUNTANT": "FINANCE_MANAGER",
        "EXAM_OFFICER": "TEACHER",
        "DEPARTMENT_HEAD": "TEACHER",
        "CLASS_TEACHER": "TEACHER",
    }
    for old_role, new_role in role_map.items():
        User.objects.filter(role=old_role).update(role=new_role)
    # Librarian accounts cannot retain an inactive role in the new eight-role
    # schema. Preserve their records, disable login, and require an admin to
    # assign an appropriate active role before reactivation.
    User.objects.filter(role="LIBRARIAN").update(role="STUDENT", is_active=False)


class Migration(migrations.Migration):
    dependencies = [("smsApp", "0035_subject_requirements_and_teacherless_timetable_slots")]

    operations = [
        migrations.AlterField(
            model_name="department",
            name="head",
            field=models.ForeignKey(
                blank=True,
                limit_choices_to={"role__in": ["MANAGER", "PRINCIPAL", "DEPUTY_PRINCIPAL", "TEACHER"]},
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="departments_headed",
                to="smsApp.user",
            ),
        ),
        migrations.AlterField(
            model_name="class",
            name="class_teacher",
            field=models.ForeignKey(
                blank=True,
                limit_choices_to={"role": "TEACHER"},
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="classes_led",
                to="smsApp.user",
            ),
        ),
        migrations.AlterField(
            model_name="staff",
            name="user",
            field=models.OneToOneField(
                limit_choices_to={"role__in": ["MANAGER", "FINANCE_MANAGER", "PRINCIPAL", "DEPUTY_PRINCIPAL", "TEACHER"]},
                on_delete=django.db.models.deletion.CASCADE,
                related_name="staff_profile",
                to="smsApp.user",
            ),
        ),
        migrations.AlterField(
            model_name="user",
            name="role",
            field=models.CharField(
                choices=ROLE_CHOICES,
                db_index=True,
                default="STUDENT",
                help_text="Coarse role for UI/dashboard routing. Authorization decisions must still check Django permissions.",
                max_length=20,
            ),
        ),
        migrations.RunPython(migrate_legacy_roles, migrations.RunPython.noop),
    ]
