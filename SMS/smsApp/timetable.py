"""Curriculum-specific school timetable rules and period generation."""

from __future__ import annotations

from collections import defaultdict
from datetime import time
import re

from django.db import transaction
from django.db.models import Q

from .models import ClassSubject, Curriculum, Period, Subject, TeachingAssignment, TimetableSlot


SCHOOL_DAYS = ("MON", "TUE", "WED", "THU", "FRI")
ASSEMBLY_DAYS = frozenset(("MON", "WED", "FRI"))

# Durations and activity lengths come from the school information request.
# The named events keep their listed durations when lessons push them later.
CURRICULUM_TIMETABLES = {
    "CBE": {
        "lesson_minutes": 40,
        "school_end": 16 * 60,
        "fixed_events": (
            ("Break 1", 8 * 60 + 20, 8 * 60 + 30),
            ("Break 2", 10 * 60 + 30, 10 * 60 + 55),
            ("Lunch", 12 * 60 + 55, 13 * 60 + 40),
        ),
        "clubs_minutes": 5 * 60 + 5,
        "games_minutes": 2 * 60 + 20,
        "form_four_only": False,
    },
    "IGCSE": {
        "lesson_minutes": 60,
        "school_end": 16 * 60 + 30,
        "lunch": (12 * 60 + 30, 13 * 60 + 30),
        "break_minutes": 30,
        "clubs_minutes": 5 * 60 + 5,
        "games_minutes": 2 * 60 + 20,
        "form_four_only": False,
    },
    "844": {
        "lesson_minutes": 40,
        "school_end": 16 * 60,
        "fixed_events": (
            ("Break 1", 8 * 60 + 20, 8 * 60 + 30),
            ("Break 2", 10 * 60 + 30, 10 * 60 + 55),
            ("Lunch", 12 * 60 + 55, 13 * 60 + 40),
        ),
        "clubs_minutes": 5 * 60 + 5,
        "games_minutes": 2 * 60 + 20,
        "form_four_only": True,
    },
}


def _subject_rule(name, code, target_classes, weekly, compulsory=True, doubles=0, elective_group=""):
    return {
        "name": name,
        "code": code,
        "classes": set(target_classes.split()),
        "weekly": weekly,
        "compulsory": compulsory,
        "doubles": doubles,
        "elective_group": elective_group,
    }


SUBJECT_RULES = [
    _subject_rule("English", "ENG", "ALL", 5),
    _subject_rule("Mathematics", "MATH", "ALL", 5),
    _subject_rule("Kiswahili", "KISW", "G7 G8 G9 G10 F4", 5),
    _subject_rule("Pre tech", "PRETECH", "G7 G8 G9", 5),
    _subject_rule("I Science", "ISCI", "G7 G8 G9", 5),
    _subject_rule("Agriculture", "AGRI", "G7 G8 G9", 5),
    _subject_rule("CAS", "CAS", "G7 G8 G9", 5),
    _subject_rule("IRE", "IRE", "G7 G8 G9 G10", 5),
    _subject_rule("SST", "SST", "G7 G8 G9", 5),
    _subject_rule("Physics", "PHYS", "G10 G11 F4 Y9 Y10 Y11", 5, False, elective_group="SCIENCE OPTIONS"),
    _subject_rule("Chemistry", "CHEM", "G10 G11 F4 Y9 Y10 Y11", 5, False, 1, "SCIENCE OPTIONS"),
    _subject_rule("Biology", "BIO", "G10 G11 F4 Y9 Y10 Y11", 5, False, 1, "SCIENCE OPTIONS"),
    _subject_rule("Business Studies", "BUS", "G10 G11 F4 Y9 Y10 Y11", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("Geography", "GEO", "G10 G11 F4 Y9 Y10 Y11", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("Islamyaat", "ISLAM", "Y9", 4, True),
    _subject_rule("Islamyaat", "ISLAM", "Y10 Y11", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("Computer Studies", "COMP", "G10 G11 F4", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("Computer Studies", "COMP", "Y9", 4, True),
    _subject_rule("Computer Studies", "COMP", "Y10 Y11", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("History", "HIST", "G10 G11 F4", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("History", "HIST", "Y9", 4, True),
    _subject_rule("History", "HIST", "Y10 Y11", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("History and Citizenship", "HISTCIT", "G10 G11", 5, False, elective_group="OTHER OPTIONS"),
    _subject_rule("CSL", "CSL", "G10 G11", 5),
    _subject_rule("Coding", "CODING", "G7 G8 G9", 2),
    _subject_rule("Arabic", "ARABIC", "G7 G8 G9 Y9", 4, True),
    _subject_rule("Arabic", "ARABIC", "F4 Y10 Y11", 4, False, elective_group="OTHER OPTIONS"),
    _subject_rule("PPI", "PPI", "G7 G8 G9 G10 G11", 1),
]

SUBJECT_NAME_ALIASES = {
    "mathematics": {"mathematics", "maths", "math"},
    "pre tech": {"pretech", "pretechnical", "pretech"},
    "i science": {"iscience", "integratedscience", "integratedscience"},
    "islamyaat": {"islamyaat", "islamiyat", "islamicstudies"},
}


def _time(minutes: int) -> time:
    return time(minutes // 60, minutes % 60)


def _curriculum_key(curriculum) -> str:
    code = re.sub(r"[^A-Z0-9]", "", curriculum.code.upper())
    name = re.sub(r"[^A-Z0-9]", "", curriculum.name.upper())
    if code == "CBE" or name == "CBE":
        return "CBE"
    if code == "IGCSE" or name == "IGCSE":
        return "IGCSE"
    if code == "844" or name in {"844", "EIGHTFOURFOUR"}:
        return "844"
    raise ValueError(
        f"No timetable rules are configured for curriculum '{curriculum.name}' ({curriculum.code})."
    )


def _normalized_text(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _class_token(curriculum_key: str, class_name: str) -> str:
    normalized = _normalized_text(class_name)
    if curriculum_key == "844":
        return "F4" if normalized.startswith(("FORM4", "FORMFOUR")) else ""
    prefix = "GRADE" if curriculum_key == "CBE" else "YEAR"
    token_prefix = "G" if curriculum_key == "CBE" else "Y"
    for level in range(7, 12) if curriculum_key == "CBE" else range(8, 12):
        if normalized.startswith(f"{prefix}{level}"):
            return f"{token_prefix}{level}"
    return ""


@transaction.atomic
def populate_curriculum_subjects(*, curriculum):
    """Create the subject catalog and class-specific weekly requirements from the DOCX."""
    curriculum_key = _curriculum_key(curriculum)
    classes = list(curriculum.classes.filter(is_active=True).order_by("level_order", "name"))
    offerings_count = 0

    for rule in SUBJECT_RULES:
        target_classes = rule["classes"]
        if "ALL" in target_classes:
            target_classes = {"G7", "G8", "G9", "G10", "G11"} if curriculum_key == "CBE" else (
                {"Y8", "Y9", "Y10", "Y11"} if curriculum_key == "IGCSE" else {"F4"}
            )
        matched_classes = [
            class_group for class_group in classes
            if _class_token(curriculum_key, class_group.name) in target_classes
        ]
        if not matched_classes:
            continue

        subject = Subject.objects.filter(school_id=curriculum.school_id, code=rule["code"]).first()
        if subject is None:
            wanted = _normalized_text(rule["name"])
            aliases = SUBJECT_NAME_ALIASES.get(rule["name"].casefold(), set())
            acceptable = {wanted, *(_normalized_text(alias) for alias in aliases)}
            subject = next((
                existing for existing in Subject.objects.filter(school_id=curriculum.school_id)
                if _normalized_text(existing.name) in acceptable
            ), None)
        if subject is None:
            subject = Subject.objects.create(
                school_id=curriculum.school_id,
                code=rule["code"],
                name=rule["name"],
                description="Subject offering and weekly lesson requirement from the school information request.",
                subject_type=Subject.SubjectType.CORE if rule["compulsory"] else Subject.SubjectType.ELECTIVE,
            )

        for class_group in matched_classes:
            class_subject, _ = ClassSubject.objects.get_or_create(
                class_group=class_group,
                subject=subject,
            )
            class_subject.weekly_lessons = rule["weekly"]
            class_subject.double_lessons_per_week = rule["doubles"]
            class_subject.is_compulsory = rule["compulsory"]
            class_subject.elective_group = rule["elective_group"]
            class_subject.is_active = True
            class_subject.save(update_fields=[
                "weekly_lessons", "double_lessons_per_week", "is_compulsory",
                "elective_group", "is_active",
            ])
            offerings_count += 1
    return offerings_count


@transaction.atomic
def generate_subject_timetable(*, curriculum, term, created_by, request=None):
    """Build a teacherless sample timetable, placing provisional electives in parallel lanes."""
    from .services import create_timetable_slot

    Curriculum.objects.filter(pk=curriculum.pk).order_by().select_for_update().get()
    _curriculum_key(curriculum)
    if term.academic_year.school_id != curriculum.school_id:
        raise ValueError("The selected term must belong to this curriculum's school.")
    existing_slots = TimetableSlot.objects.filter(term=term).filter(
        Q(period__curriculum=curriculum)
        | Q(class_group__curriculum=curriculum)
    )
    existing_slot_rows = list(
        existing_slots.values_list(
            "pk", "teacher_id", "room_id", "teaching_assignment_id"
        )
    )
    if any(teacher_id or room_id or assignment_id for _, teacher_id, room_id, assignment_id in existing_slot_rows):
        raise ValueError(
            "This curriculum has lessons with teacher or room assignments. Remove those assignments before rebuilding its subject timetable."
        )
    if existing_slot_rows:
        existing_slots.filter(pk__in=[row[0] for row in existing_slot_rows]).delete()

    if not curriculum.timetable_periods.exists():
        generate_curriculum_periods(curriculum=curriculum)

    curriculum_periods = list(
        curriculum.timetable_periods.filter(is_break=False)
        .order_by("start_time", "end_time", "order")
    )
    periods_by_day = {
        day: [
            period for period in curriculum_periods
            if not period.days_of_week or day in period.days_of_week
        ]
        for day in SCHOOL_DAYS
    }
    day_capacity = {day: len(periods) for day, periods in periods_by_day.items()}

    classes = list(curriculum.classes.filter(is_active=True).order_by("level_order", "name"))
    if not classes:
        raise ValueError(f"No active classes are configured for {curriculum.name}.")

    class_subjects_by_class = defaultdict(list)
    for class_subject in ClassSubject.objects.filter(
        class_group__in=classes,
        is_active=True,
        weekly_lessons__gt=0,
    ).select_related("subject").order_by("subject__name"):
        class_subjects_by_class[class_subject.class_group_id].append(class_subject)
    classes_without_subjects = [
        class_group.display_name
        for class_group in classes
        if not class_subjects_by_class[class_group.pk]
    ]
    if classes_without_subjects:
        missing = ", ".join(classes_without_subjects)
        raise ValueError(
            f"Add active class subjects with weekly lesson counts for: {missing}. "
            "No timetable slots were created."
        )

    assignments_by_class_subject = {
        assignment.class_subject_id: assignment
        for assignment in TeachingAssignment.objects.filter(
            class_subject__class_group__curriculum=curriculum,
            term=term,
            is_active=True,
        ).select_related("teacher")
    }
    created_slots = 0
    for class_group in classes:
        class_subjects = class_subjects_by_class[class_group.pk]
        lanes = {}
        for class_subject in class_subjects:
            lane_key = (
                f"elective:{class_subject.elective_group}"
                if not class_subject.is_compulsory
                else f"subject:{class_subject.pk}"
            )
            if not class_subject.is_compulsory and not class_subject.elective_group:
                # Subject combinations have not been configured yet. Keep
                # optional subjects in the provisional parallel block agreed
                # for the sample timetable.
                lane_key = "elective:PROVISIONAL OPTIONS"
            lanes.setdefault(lane_key, []).append(class_subject)

        for class_subject in class_subjects:
            if class_subject.double_lessons_per_week * 2 > class_subject.weekly_lessons:
                raise ValueError(
                    f"{class_subject.subject} in {class_group.display_name} has more "
                    "double-lesson periods than its weekly lesson count."
                )

        weekly_slot_demand = sum(
            max(subject.weekly_lessons for subject in lane)
            for lane in lanes.values()
        )
        available_slots = sum(day_capacity.values())
        if weekly_slot_demand > available_slots:
            subject_summary = ", ".join(
                f"{item.subject.name} {item.weekly_lessons}"
                for item in class_subjects
            )
            raise ValueError(
                f"{class_group.display_name} requires {weekly_slot_demand} weekly lesson periods "
                f"after elective parallelization, but its curriculum calendar has {available_slots}. "
                f"Review the configured lesson load. Subjects: {subject_summary}."
            )

        class_load = {day: 0 for day in SCHOOL_DAYS}
        occupied = {day: set() for day in SCHOOL_DAYS}
        planned_slots = []
        ordered_lanes = sorted(
            lanes.values(),
            key=lambda lane: max(subject.weekly_lessons for subject in lane),
            reverse=True,
        )
        for lane in ordered_lanes:
            lane_capacity = max(subject.weekly_lessons for subject in lane)
            maximum_double = max(subject.double_lessons_per_week for subject in lane)
            double_pairs = []
            lane_positions = []

            for _ in range(maximum_double):
                pair_options = []
                used_pair_days = {day for day, _, _ in double_pairs}
                for day in SCHOOL_DAYS:
                    day_periods = periods_by_day[day]
                    for first, second in zip(day_periods, day_periods[1:]):
                        if (
                            first.end_time == second.start_time
                            and first.pk not in occupied[day]
                            and second.pk not in occupied[day]
                        ):
                            pair_options.append((
                                day in used_pair_days,
                                class_load[day] / max(day_capacity[day], 1),
                                day,
                                first.start_time,
                                first,
                                second,
                            ))
                if not pair_options:
                    raise ValueError(
                        f"No adjacent periods are available for all double lessons in {class_group}."
                    )
                _, _, pair_day, _, first, second = min(
                    pair_options, key=lambda option: option[:4]
                )
                double_pairs.append((pair_day, first, second))
                for period in (first, second):
                    occupied[pair_day].add(period.pk)
                    class_load[pair_day] += 1
                    lane_positions.append((pair_day, period))

            singles_needed = lane_capacity - len(lane_positions)
            days_already_used = {day for day, _ in lane_positions}
            while singles_needed:
                day_candidates = []
                for day in SCHOOL_DAYS:
                    free_periods = [
                        period for period in periods_by_day[day]
                        if period.pk not in occupied[day]
                    ]
                    if free_periods:
                        day_candidates.append((
                            day in days_already_used,
                            class_load[day] / max(day_capacity[day], 1),
                            day,
                            free_periods,
                        ))
                if not day_candidates:
                    raise ValueError(
                        f"There are not enough weekly periods to place all subjects for {class_group}."
                    )
                _, _, day, free_periods = min(day_candidates, key=lambda item: item[:3])
                period = free_periods[0]
                occupied[day].add(period.pk)
                class_load[day] += 1
                lane_positions.append((day, period))
                days_already_used.add(day)
                singles_needed -= 1

            lane_positions.sort(key=lambda item: (SCHOOL_DAYS.index(item[0]), item[1].start_time))
            double_positions = [
                (day, period)
                for day, first, second in double_pairs
                for period in (first, second)
            ]
            for class_subject in lane:
                subject_positions = []
                double_period_count = class_subject.double_lessons_per_week * 2
                if double_period_count:
                    subject_positions.extend(double_positions[:double_period_count])
                other_positions = [
                    position for position in lane_positions
                    if position not in double_positions
                ]
                if not double_period_count:
                    # Elective subjects share their provisional parallel block.
                    other_positions = lane_positions
                selected_days = {day for day, _ in subject_positions}
                for position in other_positions:
                    if len(subject_positions) >= class_subject.weekly_lessons:
                        break
                    if position[0] not in selected_days:
                        subject_positions.append(position)
                        selected_days.add(position[0])
                if len(subject_positions) < class_subject.weekly_lessons:
                    for position in other_positions:
                        if len(subject_positions) >= class_subject.weekly_lessons:
                            break
                        if position not in subject_positions:
                            subject_positions.append(position)
                if len(subject_positions) != class_subject.weekly_lessons:
                    raise ValueError(
                        f"Could not place {class_subject.weekly_lessons} weekly lessons for "
                        f"{class_subject.subject} in {class_group}."
                    )
                planned_slots.extend(
                    (class_subject, day, period)
                    for day, period in subject_positions
                )

        for class_subject, day, period in planned_slots:
            assignment = assignments_by_class_subject.get(class_subject.pk)
            create_timetable_slot(
                teaching_assignment=assignment,
                class_subject=class_subject,
                term=term,
                day_of_week=day,
                period=period,
                created_by=created_by,
                request=request,
            )
            created_slots += 1
    return created_slots


def _append(blocks, name, start, end, is_break, day):
    if end <= start:
        return
    blocks.append({"name": name, "start": start, "end": end, "is_break": is_break, "day": day})


def _fill_lessons(blocks, start, end, duration, day, first_number):
    cursor = start
    number = first_number
    while cursor + duration <= end:
        _append(blocks, f"Period {number}", cursor, cursor + duration, False, day)
        cursor += duration
        number += 1
    if cursor < end:
        _append(blocks, "Transition", cursor, end, True, day)
    return number


def _build_40_minute_day(day, config):
    blocks = []
    cursor = 7 * 60
    if day in ASSEMBLY_DAYS:
        _append(blocks, "Assembly", cursor, cursor + 40, True, day)
        cursor += 40

    number = 1
    for name, event_start, event_end in config["fixed_events"]:
        number = _fill_lessons(blocks, cursor, event_start, 40, day, number)
        _append(blocks, name, event_start, event_end, True, day)
        cursor = event_end
    _fill_lessons(blocks, cursor, config["school_end"], 40, day, number)

    day_end = config["school_end"]
    if day == "THU" and not config["form_four_only"]:
        _append(blocks, "Clubs", day_end, day_end + config["clubs_minutes"], True, day)
    if day == "FRI":
        _append(blocks, "Games", day_end, day_end + config["games_minutes"], True, day)
    return blocks


def _build_igcse_day(day, config):
    blocks = []
    cursor = 7 * 60
    if day in ASSEMBLY_DAYS:
        _append(blocks, "Assembly", cursor, cursor + 40, True, day)
        cursor += 40

    lunch_start, lunch_end = config["lunch"]
    if day in ASSEMBLY_DAYS:
        # Three full lessons after assembly; keep lunch fixed at 12:30.
        number = _fill_lessons(blocks, cursor, cursor + 3 * 60, 60, day, 1)
        cursor += 3 * 60
        _append(blocks, "Break", cursor, cursor + config["break_minutes"], True, day)
        cursor += config["break_minutes"]
        number = _fill_lessons(blocks, cursor, lunch_start, 60, day, number)
    else:
        # The 30-minute break follows three lessons and leaves five full
        # hourly periods aligned exactly to the fixed 12:30 lunch.
        number = _fill_lessons(blocks, cursor, cursor + 3 * 60, 60, day, 1)
        cursor += 3 * 60
        _append(blocks, "Break", cursor, cursor + config["break_minutes"], True, day)
        cursor += config["break_minutes"]
        number = _fill_lessons(blocks, cursor, lunch_start, 60, day, number)

    _append(blocks, "Lunch", lunch_start, lunch_end, True, day)
    number = _fill_lessons(blocks, lunch_end, config["school_end"], 60, day, number)
    day_end = config["school_end"]
    if day == "THU":
        _append(blocks, "Clubs", day_end, day_end + config["clubs_minutes"], True, day)
    if day == "FRI":
        _append(blocks, "Games", day_end, day_end + config["games_minutes"], True, day)
    return blocks


def build_curriculum_schedule(curriculum):
    """Return day-specific blocks consolidated into unique period rows."""
    key = _curriculum_key(curriculum)
    config = CURRICULUM_TIMETABLES[key]
    blocks = []
    for day in SCHOOL_DAYS:
        if key == "IGCSE":
            blocks.extend(_build_igcse_day(day, config))
        else:
            blocks.extend(_build_40_minute_day(day, config))

    grouped = {}
    for block in blocks:
        signature = (block["name"], block["start"], block["end"], block["is_break"])
        grouped.setdefault(signature, set()).add(block["day"])

    name_signatures = defaultdict(list)
    for signature in grouped:
        name_signatures[signature[0]].append(signature)

    periods = []
    for signature, days in grouped.items():
        name, start, end, is_break = signature
        day_list = sorted(days, key=SCHOOL_DAYS.index)
        if len(name_signatures[name]) > 1:
            name = f"{name} ({'/'.join(day_list)})"
        periods.append({
            "name": name,
            "start_time": _time(start),
            "end_time": _time(end),
            "is_break": is_break,
            "days_of_week": day_list,
        })
    return sorted(periods, key=lambda item: (item["start_time"], item["end_time"], item["name"]))


@transaction.atomic
def generate_curriculum_periods(*, curriculum):
    """Replace an unassigned curriculum calendar with its computed periods."""
    _curriculum_key(curriculum)  # Fail before touching existing records.
    if (
        TimetableSlot.objects.filter(period__curriculum=curriculum).exists()
        or TimetableSlot.objects.filter(
            teaching_assignment__class_subject__class_group__curriculum=curriculum
        ).exists()
    ):
        raise ValueError("This curriculum already has scheduled lessons. Clear those assignments before rebuilding its periods.")

    curriculum.timetable_periods.all().delete()
    generated = build_curriculum_schedule(curriculum)
    Period.objects.bulk_create([
        Period(
            school_id=curriculum.school_id,
            curriculum=curriculum,
            order=index,
            **period_data,
        )
        for index, period_data in enumerate(generated, start=1)
    ])
    return len(generated)
