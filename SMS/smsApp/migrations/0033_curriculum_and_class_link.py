import re

import django.db.models.deletion
from django.db import migrations, models


CURRICULA = (("CBE", "CBE"), ("IGCSE", "IGCSE"), ("844", "8-4-4"))


def normalized(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def create_curricula_and_link_known_classes(apps, schema_editor):
    School = apps.get_model("smsApp", "School")
    Curriculum = apps.get_model("smsApp", "Curriculum")
    Class = apps.get_model("smsApp", "Class")

    aliases = {
        "CBE": {normalized(f"Grade {grade}") for grade in range(7, 12)},
        "IGCSE": {normalized(f"Year {year}") for year in range(8, 12)},
        "844": {normalized("Form 4"), normalized("Form Four")},
    }

    for school in School.objects.all().iterator():
        curriculum_by_code = {}
        for code, name in CURRICULA:
            curriculum, _ = Curriculum.objects.get_or_create(
                school_id=school.pk, code=code,
                defaults={"name": name, "is_active": True},
            )
            curriculum_by_code[code] = curriculum

        known_classes = list(Class.objects.filter(school_id=school.pk, curriculum__isnull=True))
        name_counts = {}
        for class_group in known_classes:
            key = normalized(class_group.name)
            name_counts[key] = name_counts.get(key, 0) + 1

        for class_group in known_classes:
            key = normalized(class_group.name)
            if name_counts[key] != 1:
                continue
            for code, class_names in aliases.items():
                if key in class_names:
                    class_group.curriculum_id = curriculum_by_code[code].pk
                    class_group.save(update_fields=["curriculum"])
                    break


class Migration(migrations.Migration):
    dependencies = [("smsApp", "0032_user_must_change_password")]

    operations = [
        migrations.CreateModel(
            name="Curriculum",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=20)),
                ("name", models.CharField(max_length=100)),
                ("description", models.TextField(blank=True)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("school", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="curricula", to="smsApp.school")),
            ],
            options={"db_table": "curricula", "ordering": ["school", "name"]},
        ),
        migrations.AddField(
            model_name="class",
            name="curriculum",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="classes", to="smsApp.curriculum"),
        ),
        migrations.AddConstraint(
            model_name="curriculum",
            constraint=models.UniqueConstraint(fields=("school", "code"), name="uniq_curriculum_code_per_school"),
        ),
        migrations.AddConstraint(
            model_name="curriculum",
            constraint=models.UniqueConstraint(fields=("school", "name"), name="uniq_curriculum_name_per_school"),
        ),
        migrations.RunPython(create_curricula_and_link_known_classes, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="class",
            constraint=models.UniqueConstraint(condition=models.Q(curriculum__isnull=False), fields=("curriculum", "name"), name="uniq_class_name_per_curriculum"),
        ),
    ]
