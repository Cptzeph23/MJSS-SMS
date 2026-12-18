# Teacher, Curriculum, Class and Timetable Information Request

**To:** School Management  
**Purpose:** Collect the authoritative information needed to configure teacher accounts, classes, subjects, student class placement, and a clash-free timetable before the school adopts the system.

Please complete the tables or provide equivalent Excel workbooks. Use one row per teacher, class/stream, subject offering, lesson requirement, room, or timetable rule. Where something does not apply, write **N/A** rather than leaving it ambiguous. Please identify who has verified each workbook and the date it was approved.

Do not send passwords, national ID copies, medical records, or other sensitive documents in ordinary email or an open spreadsheet. Arrange a secure handover for any sensitive records. Teacher salary data is not required to build the academic timetable; if it is needed for staff records, send it separately to the authorized manager/finance contact.

## 1. School sections and academic calendar

The system currently has one school-wide timetable-period list. Management wants separate junior and senior schedules, so we need the precise divisions before changing that configuration.

| Item | Management response |
|---|---|
| School year name and dates (e.g. 2027; start/end) | |
| Terms/semesters: names, order, start and end dates | |
| Which term is currently active? | |
| Exact grades/classes included in Junior School | |
| Exact grades/classes included in Senior School | |
| Are there additional sections/phases (e.g. pre-primary, primary)? List grades and names. | |
| Do the junior and senior sections use different school days, start/end times, period lengths, breaks, or rooms? Describe each separately. | |
| Days when lessons run (Monday–Friday, Saturday, or other) | |
| Any rotating/Day A-Day B timetable cycle? Explain the cycle and dates. | |
| Any weeks, days, or school-wide events that override the normal timetable? | |

## 2. Classes, grades, and streams

List every class that should be configured, in progression order. Confirm whether class names are grade names (e.g. **Grade 7**) or actual teaching groups (e.g. **Grade 7 Blue**). If students are split into streams, list each stream separately.

| Section (Junior/Senior/other) | Official class/grade name | Order (1–12) | Stream name(s) | Approx. student count/capacity | Classroom/home room | Class teacher (if already decided) | Active this year? |
|---|---|---:|---|---:|---|---|---|
| | | | | | | | |

Please also confirm:

- Whether one grade can have multiple parallel streams and how those streams are named.
- Whether subjects are taught to the whole grade, separately to each stream, or in mixed groups.
- Which grades are new, renamed, combined, or no longer active.
- Whether a class teacher is assigned to every grade/stream, and the duties attached to that assignment.

## 3. Subject catalogue and subject offerings

Provide the full official subject list, including the spelling and code management wants displayed. Then identify which subjects are actually offered to each class/grade and stream. A subject in the catalogue does not by itself tell the system which classes take it.

### 3A. Subject catalogue

| Subject code (if used) | Official subject name | Department/faculty | Core or elective/optional | Description/notes | Active? |
|---|---|---|---|---|---|
| | | | | | |

### 3B. Grade/stream subject offering and weekly lesson requirements

Enter one row for each grade/stream and subject combination. Specify the required weekly lesson count and actual lesson duration; do not assume every lesson has the same duration.

| Section | Grade/class | Stream or all streams | Subject | Core/elective | Required lessons per week | Minutes per lesson | Double/triple periods needed? | Effective term(s) | Notes |
|---|---|---|---|---|---:|---:|---|---|---|
| | | | | | | | | | |

For electives, include the available options, which students may choose them, how choices are recorded, and whether the timetable groups elective students across streams or grades. Identify subjects with practical/lab sessions, split groups, co-teaching, or required consecutive periods.

## 4. Teacher roster and teaching qualifications

Provide one record per teacher, including teachers who should be in the school records but will not need a system login yet. Mark clearly which teachers need a login at launch. The application links an account to a staff profile; teacher profiles also need to exist for assignment to classes and timetable slots.

| Staff/teacher ID | Legal first name | Other/middle name | Surname | Preferred/display name | Work email | Work phone | Job title | Department | Employment type (full/part-time/contract/intern) | Hire date | Active? | Needs login now? |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| | | | | | | | | | | | | |

### 4A. Teacher subject and grade suitability

Enter one row per teacher-subject-grade combination. Include any restrictions or preferred assignments.

| Staff/teacher ID | Subject(s) qualified/approved to teach | Grade(s)/section(s) approved | Stream restrictions | Preferred classes | Maximum periods per day/week | Minimum/maximum workload | Can be class teacher? | Notes (e.g. practical qualification) |
|---|---|---|---|---|---|---|---|---|
| | | | | | | | | |

### 4B. Availability and assignment restrictions

| Staff/teacher ID | Unavailable days/periods | Part-time days/hours | Cannot teach at same time as / shared-teacher arrangement | Required free periods | Leave/cover constraints known for this term | Notes |
|---|---|---|---|---|---|---|
| | | | | | | |

Please state whether any lesson should have two teachers, whether a teacher may teach the same subject to multiple streams, and whether teachers can be assigned outside their listed specialization. List planned cover/substitute arrangements separately from permanent assignments.

## 5. Daily schedules and period definitions — complete separately per section

The system currently generates one school-wide sequence of equal-length lesson periods and configured breaks. It does not currently model separate junior/senior period sets, variable-duration periods, or custom break placement. Provide the intended exact bell schedule so the necessary model and interface changes can be scoped accurately.

Complete a copy of this table for **Junior School**, **Senior School**, and any other division with a different schedule.

| Section | Day(s) | Start of school day | End of school day | Period/slot name | Start time | End time | Type (lesson, short break, lunch, assembly, other) | Counts as a teaching period? | Recurs each day? |
|---|---|---|---|---|---|---|---|---|---|
| Junior | | | | | | | | | |
| Senior | | | | | | | | | |

Clarify:

- Exact break and lunch start/end times for each section; whether break lengths differ.
- Whether the school day differs by weekday or grade.
- Whether periods have different durations, or whether lessons can span consecutive periods.
- Whether assembly, games, clubs, library, remedial, study, and teacher briefing slots need to appear in the timetable.
- Whether a cell with no lesson should remain free, or should display a named non-teaching activity.
- Whether a teacher can teach more than one group simultaneously (usually no; identify any legitimate exceptions).
- Whether room allocation is required for every lesson or only labs/special rooms.

## 6. Rooms and teaching spaces

| Room name/code | Section/building | Type (classroom, lab, hall, library, field, other) | Capacity | Subjects/activities requiring it | Available days/times or restrictions |
|---|---|---|---:|---|---|
| | | | | | |

Identify rooms that can be shared between sections and any equipment, capacity, accessibility, or safety constraints. If rooms are not yet allocated, confirm whether the first timetable may leave room assignments blank.

## 7. Teacher-to-class/subject assignments for each term

This is the final assignment list the timetable will schedule. Provide one row for each teacher, class/stream, subject, and term combination. If an assignment changes during the year, provide a separate row with its start/end dates and replacement teacher.

| Academic year | Term | Section | Grade/class | Stream/group | Subject | Teacher ID | Lessons per week | Preferred days/periods | Room requirement | Start/end dates or notes |
|---|---|---|---|---|---|---|---:|---|---|---|
| | | | | | | | | | | |

Confirm whether there can be more than one teacher for the same class-subject-term, or whether each such combination has exactly one lead teacher. The current system supports one active teacher per class-subject per term; team teaching or parallel groups may require a design change.

## 8. Student intake and class placement data

For bulk import, the current in-app student import requires `username`, `admission_number`, `admission_date` (YYYY-MM-DD), `gender` (F/M/O), and `class_name`. It can link family records using `parent_phone` and optional parent name/relationship fields. The current importer places the student in a class but does not accept a stream, photo, or per-student subject selections; those needs must be identified for the import workflow update.

Please provide the source student register with, at minimum:

| Required/desired field | Management confirmation / source column |
|---|---|
| Admission number (unique within this school) | |
| Student username rule (e.g. admission number; confirm uniqueness) | |
| First name and surname as they should appear | |
| Admission date (YYYY-MM-DD) | |
| Gender values and source data quality | |
| Grade/class name matching the approved class list exactly | |
| Stream/group, if used | |
| Status for inactive, transferred, withdrawn, or continuing students | |
| Parent/guardian phone number in consistent international format | |
| Parent/guardian name and relationship | |
| Student subject/elective choices, if applicable | |
| Student photo/passport image availability and matching identifier, if required | |

Confirm how to handle duplicate admission numbers, missing parent phone numbers, siblings sharing a number, students with multiple guardians, and students whose class or stream is not yet confirmed. Do not include student medical notes or identity-document scans unless management has approved a secure transfer and a clear operational need.

## 9. Assessment and reporting setup needed before marks entry

The teacher assessment area is driven by term-specific assessment structures. Provide the approved structure for each relevant section/subject/term, including the categories, weights, and maximum marks. Weights for a structure must total 100% in the current system.

| Section/grade scope | Term | Subject or all subjects | Structure name | Assessment component/type | Weight (%) | Maximum marks | Planned date/window | Grading scheme to apply |
|---|---|---|---|---|---:|---:|---|---|
| | | | | | | | | |

Also provide the approved grading bands (mark range, grade, points if used, and remark), whether class positions should be shown, and who reviews/verifies/approves and publishes results. Confirm the term start/end dates because assessment structures and teacher assignments are term-scoped.

## 10. Staff records and access decisions

For each teacher, confirm:

- Whether the person is only a staff record or also needs an application login at launch.
- The approved username convention and email/phone contact for account recovery.
- Which role is required (normally Teacher; confirm any class-teacher duties separately).
- Who is authorized to receive temporary credentials through a secure channel.
- Whether qualifications/certification records should be entered now. The system has optional qualification type, title, institution, year, and document fields.
- Whether payroll/salary is in scope. Salary is an existing staff-profile field and should be collected separately from academic assignment data with restricted access.

## 11. Current system map and decisions before implementation

The existing backend already represents:

- School, academic years, terms, departments, grades/classes, and optional streams.
- A subject catalogue and a class-subject link (subjects offered to a class).
- Staff profiles linked to user accounts, with employment details, optional qualifications, department, and salary.
- Term-specific teaching assignments linking a teacher to one class-subject.
- Student enrollments in class-subjects for an academic year; teachers’ class rosters are based on these enrollments.
- Timetable periods, school rooms, and weekday timetable slots. Clash constraints prevent a teacher, class, or assigned room from occupying two slots at the same time.
- Teacher attendance, student attendance, workload summaries, assessment structures, marks, grading, and result workflow.

Please explicitly decide these items before we finalize the schema and onboarding workflow:

1. Junior/senior grade boundary and the official labels of each division.
2. Whether each division needs its own school-day pattern and period list. The current period model is school-wide, so this requires a timetable-section/profile change.
3. Whether class and subject offerings apply by grade or by stream, and how electives are represented.
4. Whether teachers can co-teach, teach parallel groups, or cover another teacher temporarily. Current assignment uniqueness allows one teacher per class-subject-term.
5. How a student's class placement should create the required subject enrollments. Current class placement/import alone does not create every `Enrollment` row; teacher rosters depend on those subject-enrollment records.
6. Whether periods can vary in duration and whether double lessons, rotating cycles, assemblies, clubs, and non-teaching duties must be scheduled.
7. Whether every lesson requires a room and whether any room restrictions must be enforced.
8. Whether staff records should be created before accounts, or whether every teacher should receive a login immediately. Current teacher account creation creates the user and staff profile together.
9. Whether students’ stream placement, subject choices, and photos must be included in the student import at launch; these are not currently part of the bulk import columns.
10. Who may create teachers, assignments, timetables, and student records, and who validates the final configuration before it becomes active.

## 12. Suggested submission package

Please return:

1. Approved school-section and academic-calendar sheet.
2. Complete classes/streams list.
3. Subject catalogue and grade/stream subject-offering matrix with weekly lesson requirements.
4. Teacher roster, qualification/subject suitability matrix, and availability constraints.
5. Separate junior and senior bell schedules, including all breaks and non-teaching slots.
6. Room list and restrictions.
7. Teacher/class/subject/term assignment matrix.
8. Student roster with confirmed grade/stream and guardian contact columns.
9. Assessment and grading configuration for the first active term.
10. A management-approved contact who can resolve conflicting or missing data.

**Approval:**  
Prepared by: ____________________  Date: __________  
Verified by school management: ____________________  Role: ____________________  Date: __________
