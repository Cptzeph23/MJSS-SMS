"""Curriculum-specific school timetable rules and period generation."""

from __future__ import annotations

from collections import defaultdict
from datetime import time
import re

from django.db import transaction

from .models import Period, TimetableSlot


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
