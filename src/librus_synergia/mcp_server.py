"""MCP server: one student's Librus Synergia for Claude and other MCP clients.

    pip install "librus-synergia[mcp]"
    librus-synergia-mcp            # or: python -m librus_synergia.mcp_server

Speaks MCP over stdin/stdout, so an MCP client (Claude Desktop, Claude Code,
...) starts it as a subprocess. Environment:

    LIBRUS_LOGIN, LIBRUS_PASSWORD   the Synergia login (required)
    LIBRUS_SESSION_FILE             keep the login session between runs, so
                                    Librus sees a known device (optional;
                                    holds login cookies - keep it private)
    LIBRUS_MCP_OPEN_MESSAGES=1      also offer `read_message` (see below)

Read only: no tool sends anything to Librus. Listing messages does not mark
them read. The one exception is `read_message`, which opens a whole message
- Librus then marks it read, exactly as opening it in the app does - so it is
only offered when LIBRUS_MCP_OPEN_MESSAGES=1.

One login serves every tool call; reference data (subjects, teachers, ...)
is kept for a while instead of being fetched on every call.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import sys
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
except ImportError as err:  # pragma: no cover - depends on the install
    raise ImportError(
        'The MCP server needs the "mcp" extra: pip install "librus-synergia[mcp]"'
    ) from err

from . import __version__
from ._dates import school_today
from .cli import _load_json, _save_json
from .client import LibrusSessionData
from .exceptions import LibrusAuthError, LibrusError
from .librus import Librus, week_start_of
from .models import (
    GradeCategoryData,
    GradeData,
    GradingSystemData,
    LessonData,
)
from .parsers import parse_grade_value

MAX_TIMETABLE_DAYS = 28
MAX_UPCOMING_DAYS = 60
MAX_LIST = 50

# Agenda categories / texts that mean a graded test. "kartkówka" and "quiz"
# are short ones.
_TEST_RE = re.compile(r"sprawdzian|praca klasowa|egzamin|diagnoz|test\b", re.IGNORECASE)
_QUIZ_RE = re.compile(r"kartk[oó]w|quiz", re.IGNORECASE)
_LATE_RE = re.compile(r"późn", re.IGNORECASE)

INSTRUCTIONS = """\
Read-only access to one Polish school student's Librus Synergia e-gradebook.
Grades run 1-6 (6 is best, 1 fails); "+" adds and "-" takes off a little
(5+ = 5.5, 4- = 3.75 at most schools); marks like "np", "bz", "+" alone are
notes, not numbers, and don't count. An average is weighted by each grade's
category weight; grades whose category doesn't count are left out. Semester 1
ends in late January. Names, texts and categories come from the school in
Polish - quote them as they are. Dates are YYYY-MM-DD, Poland's time zone.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
MARKS_READ = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)


def _fold(text: str) -> str:
    """Lower case without Polish letters, for forgiving name matching."""
    text = text.lower().replace("ł", "l")
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def _matches(query: str | None, name: str) -> bool:
    return not query or _fold(query.strip()) in _fold(name)


def _parse_day(value: str | None, field: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError as err:
        raise ToolError(f"{field} must be a date like 2026-09-01, not {value!r}") from err


def _day(value: str | None) -> str | None:
    """The YYYY-MM-DD part of a Librus date or date-time."""
    return value[:10] if value else None


def _name(lookup: dict[Any, str], key: Any) -> str | None:
    return lookup.get(key) if key is not None else None


def _counts(grade: GradeData) -> bool:
    return not (
        grade.is_semester_proposition
        or grade.is_final_proposition
        or grade.is_semester
        or grade.is_final
    )


def weighted_average(
    grades: Iterable[GradeData],
    categories: dict[int, GradeCategoryData],
    grading: GradingSystemData | None = None,
) -> float | None:
    """The average Librus shows: ordinary grades only (no semester or final
    grades or their propositions), weighted by category, leaving out the
    categories that don't count and the marks that aren't numbers."""
    total = weight_sum = 0.0
    for grade in grades:
        if not _counts(grade):
            continue
        category = categories.get(grade.category_id) if grade.category_id is not None else None
        if category is not None and not category.count_to_average:
            continue
        value = parse_grade_value(grade.value, grading)
        if value is None:
            continue
        weight = category.weight if category is not None else 1.0
        total += value * weight
        weight_sum += weight
    return round(total / weight_sum, 2) if weight_sum else None


def _term_grade(grades: list[GradeData], flag: str) -> str | None:
    return next((g.value for g in grades if getattr(g, flag)), None)


def _lesson(
    lesson: LessonData,
    subjects: dict[int | str, str],
    teachers: dict[int | str, str],
    rooms: dict[int | str, str],
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "lesson_no": lesson.lesson_no,
        "from": lesson.hour_from,
        "to": lesson.hour_to,
        "subject": _name(subjects, lesson.subject_id),
        "teacher": _name(teachers, lesson.teacher_id),
        "room": _name(rooms, lesson.classroom_id),
    }
    if lesson.is_canceled:
        entry["canceled"] = True
    if lesson.is_substitution:
        entry["substitution"] = True
        original = lesson.original
        if original is not None:
            entry["instead_of"] = {
                "subject": _name(subjects, original.subject_id),
                "teacher": _name(teachers, original.teacher_id),
                "room": _name(rooms, original.classroom_id),
                "date": original.date,
                "lesson_no": original.lesson_no,
            }
        if lesson.substitution_note:
            entry["note"] = lesson.substitution_note
    return entry


def _test_kind(*texts: str | None) -> str | None:
    text = " ".join(t for t in texts if t)
    if _QUIZ_RE.search(text):
        return "quiz"
    if _TEST_RE.search(text):
        return "test"
    return None


async def _optional[T](awaitable: Awaitable[T]) -> T | None:
    """None instead of a Librus error - for a detail a tool can do without.
    A failed login still raises."""
    try:
        return await awaitable
    except LibrusAuthError:
        raise
    except LibrusError:
        return None


GetLibrus = Callable[[], Awaitable[Librus]]


def build_server(
    get_librus: GetLibrus,
    *,
    allow_open_messages: bool = False,
    after_call: Callable[[], None] | None = None,
    close: Callable[[], Awaitable[None]] | None = None,
) -> MCPServer[Any]:
    """The MCP server. `get_librus` hands out the (logged-in on first use)
    `Librus`; `after_call` runs after each tool call (the command line saves
    the session there); `close` when the server stops."""

    @asynccontextmanager
    async def lifespan(_server: MCPServer[Any]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if close is not None:
                await close()

    server: MCPServer[Any] = MCPServer(
        "librus-synergia",
        title="Librus Synergia",
        instructions=INSTRUCTIONS,
        version=__version__,
        lifespan=lifespan,
    )

    async def fetch[T](load: Callable[[Librus], Awaitable[T]]) -> T:
        try:
            librus = await get_librus()
            return await load(librus)
        except LibrusAuthError as err:
            raise ToolError(f"Logging in to Librus failed: {err}") from err
        except LibrusError as err:
            raise ToolError(f"Librus didn't answer as expected: {err}") from err
        finally:
            if after_call is not None:
                after_call()

    @server.tool(annotations=READ_ONLY)
    async def student() -> dict[str, Any]:
        """The student: name, class, homeroom teacher, register number, school
        and the school year's dates (start, end of semester 1, end)."""

        async def load(librus: Librus) -> dict[str, Any]:
            me, klass, school, teachers, number = await asyncio.gather(
                librus.me(),
                librus.school_class(),
                librus.school(),
                librus.teachers(),
                _optional(librus.student_number()),
            )
            return {
                "name": me.display_name,
                "class": klass.display_name if klass else None,
                "homeroom_teacher": _name(teachers, klass.tutor_id) if klass else None,
                "register_number": number,
                "school": school.name if school else None,
                "town": school.town if school else None,
                "school_year_start": klass.begin_school_year if klass else None,
                "first_semester_end": klass.end_first_semester if klass else None,
                "school_year_end": klass.end_school_year if klass else None,
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def grades(
        subject: str | None = None,
        since: str | None = None,
        semester: int | None = None,
    ) -> dict[str, Any]:
        """Grades per subject with averages (weighted, as Librus counts them)
        and the semester / final grades and their proposals ("propozycja").

        subject: part of a subject name ("mat" finds Matematyka), any case.
        since: only grades added on or after this date (YYYY-MM-DD).
        semester: 1 or 2 - only that semester's grades in the lists.
        Averages per semester and for the year are always included."""
        since_day = _parse_day(since, "since")
        if semester not in (None, 1, 2):
            raise ToolError("semester must be 1 or 2")

        async def load(librus: Librus) -> dict[str, Any]:
            all_grades, subjects, categories, teachers, grading = await asyncio.gather(
                librus.grades(),
                librus.subjects(),
                librus.grade_categories(),
                librus.teachers(),
                librus.grading_system(),
            )
            by_id = {g.id: g for g in all_grades}
            by_subject: dict[Any, list[GradeData]] = {}
            for grade in all_grades:
                by_subject.setdefault(grade.subject_id, []).append(grade)
            result = []
            for subject_id, subject_grades in by_subject.items():
                name = _name(subjects, subject_id) or str(subject_id)
                if not _matches(subject, name):
                    continue
                listed = []
                for g in sorted(subject_grades, key=lambda g: g.add_date or ""):
                    if not _counts(g):
                        continue
                    if semester is not None and g.semester not in (semester, None):
                        continue
                    if since_day and (_day(g.add_date) or "") < since_day.isoformat():
                        continue
                    category = categories.get(g.category_id) if g.category_id else None
                    item: dict[str, Any] = {
                        "value": g.value,
                        "category": category.name if category else None,
                        "weight": category.weight if category else None,
                        "counts_to_average": category.count_to_average if category else True,
                        "date": _day(g.add_date),
                        "semester": g.semester,
                        "teacher": _name(teachers, g.teacher_id),
                    }
                    if g.comments:
                        item["comments"] = g.comments
                    if g.improves_id is not None and g.improves_id in by_id:
                        item["corrects"] = by_id[g.improves_id].value
                    listed.append(item)
                result.append(
                    {
                        "subject": name,
                        "average_semester_1": weighted_average(
                            (g for g in subject_grades if g.semester == 1), categories, grading
                        ),
                        "average_semester_2": weighted_average(
                            (g for g in subject_grades if g.semester == 2), categories, grading
                        ),
                        "average_year": weighted_average(subject_grades, categories, grading),
                        "proposed_semester_grade": _term_grade(
                            subject_grades, "is_semester_proposition"
                        ),
                        "semester_grade": _term_grade(subject_grades, "is_semester"),
                        "proposed_final_grade": _term_grade(subject_grades, "is_final_proposition"),
                        "final_grade": _term_grade(subject_grades, "is_final"),
                        "grades": listed,
                    }
                )
            result.sort(key=lambda s: _fold(str(s["subject"])))
            if subject and not result:
                raise ToolError(f"No subject with grades matches {subject!r}")
            return {
                "overall_average_year": weighted_average(all_grades, categories, grading),
                "subjects": result,
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def other_grades(subject: str | None = None) -> dict[str, Any]:
        """Grades outside the 1-6 scale: point grades (points / max, with the
        percentage), text grades ("oceny kształtujące") and descriptive grades.
        Empty lists when the school doesn't use them."""

        async def load(librus: Librus) -> dict[str, Any]:
            points, texts, descriptive, subjects, teachers = await asyncio.gather(
                librus.point_grades(),
                librus.text_grades(),
                librus.descriptive_grades(),
                librus.subjects(),
                librus.teachers(),
            )

            def keep(subject_id: Any) -> bool:
                return _matches(subject, _name(subjects, subject_id) or "")

            return {
                "point_grades": [
                    {
                        "subject": _name(subjects, g.subject_id),
                        "value": g.value,
                        "points": g.points,
                        "max_points": g.max_points,
                        "percentage": g.percentage,
                        "category": g.category,
                        "date": _day(g.add_date),
                        "teacher": _name(teachers, g.teacher_id),
                        "comments": g.comments,
                    }
                    for g in points
                    if keep(g.subject_id)
                ],
                "text_grades": [
                    {
                        "subject": _name(subjects, g.subject_id),
                        "value": g.value,
                        "category": g.category,
                        "date": g.date or _day(g.add_date),
                        "teacher": _name(teachers, g.teacher_id),
                    }
                    for g in texts
                    if keep(g.subject_id)
                ],
                "descriptive_grades": [
                    {
                        "subject": _name(subjects, g.subject_id),
                        "value": g.value,
                        "skill": g.skill,
                        "date": g.date or _day(g.add_date),
                        "teacher": _name(teachers, g.teacher_id),
                        "comments": g.comments,
                    }
                    for g in descriptive
                    if keep(g.subject_id)
                ],
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def timetable(start_date: str | None = None, days: int = 7) -> dict[str, Any]:
        """Lessons day by day, with cancelled lessons, substitutions (and what
        they replace) and free days. start_date defaults to today; days 1-28."""
        start = _parse_day(start_date, "start_date") or school_today()
        if not 1 <= days <= MAX_TIMETABLE_DAYS:
            raise ToolError(f"days must be between 1 and {MAX_TIMETABLE_DAYS}")
        end = start + timedelta(days=days - 1)
        weeks = sorted({week_start_of(start + timedelta(days=n)) for n in range(days)})

        async def load(librus: Librus) -> dict[str, Any]:
            week_lessons, (subjects, teachers, rooms, free) = await asyncio.gather(
                asyncio.gather(*(librus.timetable(week) for week in weeks)),
                asyncio.gather(
                    librus.subjects(),
                    librus.teachers(),
                    librus.classrooms(),
                    librus.free_days(),
                ),
            )
            lessons: dict[date, list[LessonData]] = {}
            for week in week_lessons:
                lessons.update(week)
            result = []
            day = start
            while day <= end:
                free_day = next(
                    (
                        f
                        for f in free
                        if (f.date_from or "")
                        <= day.isoformat()
                        <= (f.date_to or f.date_from or "")
                    ),
                    None,
                )
                entry: dict[str, Any] = {
                    "date": day.isoformat(),
                    "weekday": day.strftime("%A"),
                    "lessons": [
                        _lesson(lesson, subjects, teachers, rooms)
                        for lesson in sorted(
                            lessons.get(day, []),
                            key=lambda lesson: (lesson.hour_from or "", lesson.lesson_no or 0),
                        )
                    ],
                }
                if free_day is not None:
                    entry["free_day"] = free_day.name
                if entry["lessons"] or free_day is not None or day.weekday() < 5:
                    result.append(entry)
                day += timedelta(days=1)
            return {"days": result}

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def upcoming(days: int = 14) -> dict[str, Any]:
        """What's coming in the next `days` days (1-60): the school agenda
        ("Terminarz": tests, quizzes, trips, meetings, ...) and homework due.
        `kind` is "test" or "quiz" for graded tests, else null."""
        if not 1 <= days <= MAX_UPCOMING_DAYS:
            raise ToolError(f"days must be between 1 and {MAX_UPCOMING_DAYS}")
        today = school_today()
        first, last = today.isoformat(), (today + timedelta(days=days)).isoformat()

        async def load(librus: Librus) -> dict[str, Any]:
            agenda, categories, homework, hw_categories = await asyncio.gather(
                librus.agenda(),
                librus.agenda_categories(),
                librus.homework(),
                librus.homework_categories(),
            )
            subjects, teachers, lesson_subjects = await asyncio.gather(
                librus.subjects(), librus.teachers(), librus.lesson_subjects()
            )
            events = []
            for item in sorted(agenda, key=lambda h: (h.date or "", h.time_from or "")):
                if not first <= (item.date or "") <= last:
                    continue
                category = _name(categories, item.category_id)
                events.append(
                    {
                        "date": item.date,
                        "time": item.time_from,
                        "category": category,
                        "subject": _name(subjects, item.subject_id),
                        "text": item.content,
                        "kind": _test_kind(category, item.content),
                    }
                )
            due = []
            for hw in sorted(homework, key=lambda h: h.due_date or ""):
                if not first <= (_day(hw.due_date) or "") <= last:
                    continue
                subject_id = lesson_subjects.get(hw.lesson_id) if hw.lesson_id is not None else None
                due.append(
                    {
                        "due_date": _day(hw.due_date),
                        "given": _day(hw.date),
                        "subject": _name(subjects, subject_id),
                        "category": _name(hw_categories, hw.category_id),
                        "topic": hw.topic,
                        "text": hw.text,
                        "teacher": _name(teachers, hw.teacher_id),
                        "attachments": [a.filename for a in hw.attachments if a.filename],
                    }
                )
            return {"from": first, "to": last, "agenda": events, "homework": due}

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def attendance(since: str | None = None, semester: int | None = None) -> dict[str, Any]:
        """Attendance: totals, a breakdown per subject and the absences and
        latenesses themselves (newest first, up to 50). Presence records are
        only counted, not listed. since: YYYY-MM-DD; semester: 1 or 2."""
        since_day = _parse_day(since, "since")
        if semester not in (None, 1, 2):
            raise ToolError("semester must be 1 or 2")

        async def load(librus: Librus) -> dict[str, Any]:
            records, types, lesson_subjects, subjects = await asyncio.gather(
                librus.attendances(),
                librus.attendance_types(),
                librus.lesson_subjects(),
                librus.subjects(),
            )
            totals = {"recorded": 0, "present": 0, "unexcused": 0, "excused": 0, "late": 0}
            per_subject: dict[str, dict[str, int]] = {}
            listed = []
            for record in sorted(records, key=lambda r: (r.date or "", r.lesson_no or 0)):
                if semester is not None and record.semester != semester:
                    continue
                if since_day and (record.date or "") < since_day.isoformat():
                    continue
                kind_type = types.get(record.type_id) if isinstance(record.type_id, int) else None
                if kind_type is None:
                    continue
                if kind_type.is_presence_kind:
                    kind = "late" if _LATE_RE.search(kind_type.name) else "present"
                else:
                    kind = "excused" if kind_type.is_excused_absence else "unexcused"
                totals["recorded"] += 1
                if kind in ("present", "late"):
                    totals["present"] += 1
                if kind != "present":
                    totals[kind] += 1
                subject_id = (
                    lesson_subjects.get(record.lesson_id) if record.lesson_id is not None else None
                )
                subject_name = _name(subjects, subject_id)
                if subject_name:
                    row = per_subject.setdefault(
                        subject_name, {"recorded": 0, "absent": 0, "late": 0}
                    )
                    row["recorded"] += 1
                    if kind in ("excused", "unexcused"):
                        row["absent"] += 1
                    elif kind == "late":
                        row["late"] += 1
                if kind != "present":
                    listed.append(
                        {
                            "date": record.date,
                            "lesson_no": record.lesson_no,
                            "subject": subject_name,
                            "type": kind_type.name,
                            "kind": kind,
                        }
                    )
            percentage = (
                round(100 * totals["present"] / totals["recorded"], 1)
                if totals["recorded"]
                else None
            )
            return {
                **totals,
                "attendance_percentage": percentage,
                "by_subject": dict(sorted(per_subject.items(), key=lambda kv: _fold(kv[0]))),
                "absences_and_latenesses": listed[::-1][:MAX_LIST],
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def behaviour() -> dict[str, Any]:
        """Behaviour: teachers' notes ("uwagi": positive, negative or neutral)
        and the behaviour grades ("ocena z zachowania")."""

        async def load(librus: Librus) -> dict[str, Any]:
            notes, categories, behaviour_grades, teachers = await asyncio.gather(
                librus.notes(),
                librus.note_categories(),
                librus.behaviour_grades(),
                librus.teachers(),
            )
            return {
                "notes": [
                    {
                        "date": _day(n.date),
                        "sentiment": n.sentiment,
                        "category": _name(categories, n.category_id),
                        "teacher": _name(teachers, n.teacher_id),
                        "text": n.text,
                    }
                    for n in sorted(notes, key=lambda n: n.date or "", reverse=True)
                ],
                "behaviour_grades": [
                    {
                        "grade": g.display,
                        "name": g.name,
                        "semester": g.semester,
                        "date": _day(g.add_date),
                        "text": g.text,
                        "comments": g.comments,
                    }
                    for g in sorted(behaviour_grades, key=lambda g: g.add_date or "")
                ],
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def messages(mailbox: str = "inbox", limit: int = 10) -> dict[str, Any]:
        """Recent messages, newest first, with Librus's shortened preview of
        each. Listing does NOT mark anything read. mailbox: "inbox", "outbox"
        (sent), "archive/inbox" (past school years) or a secondary box such
        as "substitutions" / "alerts" / "justifications"; limit 1-50."""
        if not 1 <= limit <= MAX_LIST:
            raise ToolError(f"limit must be between 1 and {MAX_LIST}")

        async def load(librus: Librus) -> dict[str, Any]:
            listed = await librus.messages(mailbox, limit=limit)
            return {
                "mailbox": mailbox,
                "messages": [
                    {
                        "id": m.id,
                        "from": m.sender_name,
                        "to": m.receiver_name,
                        "topic": m.topic,
                        "preview": m.content,
                        "sent": m.send_date,
                        "read": m.read_date is not None,
                        "has_attachment": m.has_attachment,
                    }
                    for m in listed
                ],
            }

        return await fetch(load)

    if allow_open_messages:

        @server.tool(annotations=MARKS_READ)
        async def read_message(message_id: str, mailbox: str = "inbox") -> dict[str, Any]:
            """The whole text of one message (id from `messages`). Opening it
            MARKS IT READ in Librus, as opening it in the app does - only use
            it when the user asks for that message."""

            async def load(librus: Librus) -> dict[str, Any]:
                full = await librus.message(message_id, mailbox)
                if full is None:
                    raise ToolError("This school has no Librus messages module")
                return {
                    "id": full.id,
                    "from": full.sender_name,
                    "topic": full.topic,
                    "sent": full.send_date,
                    "text": full.content,
                    "attachments": [a.filename for a in full.attachments if a.filename],
                }

            return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def announcements(limit: int = 10, unread_only: bool = False) -> dict[str, Any]:
        """School announcements ("Tablica ogłoszeń"), newest first, whole
        text. Reading them here doesn't mark them read. limit 1-50."""
        if not 1 <= limit <= MAX_LIST:
            raise ToolError(f"limit must be between 1 and {MAX_LIST}")

        async def load(librus: Librus) -> dict[str, Any]:
            notices = await librus.announcements()
            notices = sorted(
                notices,
                key=lambda n: n.start_date or n.creation_date or "",
                reverse=True,
            )
            return {
                "announcements": [
                    {
                        "title": n.subject,
                        "text": n.content,
                        "from": _day(n.start_date),
                        "until": _day(n.end_date),
                        "read": n.was_read,
                    }
                    for n in notices
                    if not (unread_only and n.was_read)
                ][:limit]
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def lucky_number() -> dict[str, Any]:
        """Today's lucky number ("szczęśliwy numerek"): the student with this
        register number isn't asked to answer that day. Librus may already
        show the next school day's number - check `day`."""

        async def load(librus: Librus) -> dict[str, Any]:
            lucky, number = await asyncio.gather(
                librus.lucky_number(), _optional(librus.student_number())
            )
            if lucky is None:
                return {"number": None, "day": None, "is_today": None, "is_yours": None}
            return {
                "number": lucky.number,
                "day": lucky.day,
                "is_today": lucky.day == school_today().isoformat(),
                "is_yours": None if number is None else lucky.number == number,
            }

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def lesson_topics(
        subject: str | None = None, since: str | None = None, limit: int = 30
    ) -> dict[str, Any]:
        """What was taught: the topic of each lesson held, newest first.
        subject: part of a subject name; since: YYYY-MM-DD; limit 1-200."""
        since_day = _parse_day(since, "since")
        if not 1 <= limit <= 200:
            raise ToolError("limit must be between 1 and 200")

        async def load(librus: Librus) -> dict[str, Any]:
            topics, subjects, teachers = await asyncio.gather(
                librus.lesson_topics(), librus.subjects(), librus.teachers()
            )
            result = []
            for t in topics:
                name = _name(subjects, t.subject_id) or ""
                if not _matches(subject, name):
                    continue
                if since_day and (t.date or "") < since_day.isoformat():
                    continue
                result.append(
                    {
                        "date": t.date,
                        "lesson_no": t.lesson_no,
                        "subject": name or None,
                        "topic": t.topic,
                        "teacher": _name(teachers, t.teacher_id),
                    }
                )
                if len(result) >= limit:
                    break
            return {"lessons": result}

        return await fetch(load)

    @server.tool(annotations=READ_ONLY)
    async def free_days() -> dict[str, Any]:
        """Days off from today on: holidays, breaks and the school's own free
        days. `lessons` set means only those lessons are off, not the day."""

        async def load(librus: Librus) -> dict[str, Any]:
            today = school_today().isoformat()
            days = await librus.free_days()
            return {
                "free_days": [
                    {
                        "name": f.name,
                        "from": f.date_from,
                        "to": f.date_to or f.date_from,
                        "lessons": None if f.whole_day else [f.lesson_no_from, f.lesson_no_to],
                    }
                    for f in sorted(days, key=lambda f: f.date_from or "")
                    if (f.date_to or f.date_from or "") >= today
                ]
            }

        return await fetch(load)

    return server


class _Account:
    """The one Librus login of the command line: created on first use,
    with the session file read at the start and written after each call."""

    def __init__(self, login: str, password: str, session_file: Path | None) -> None:
        self._login = login
        self._password = password
        self._session_file = session_file
        self._librus: Librus | None = None
        self._lock = asyncio.Lock()

    async def get(self) -> Librus:
        async with self._lock:
            if self._librus is None:
                saved = _load_json(self._session_file)
                self._librus = Librus(
                    self._login,
                    self._password,
                    session_data=LibrusSessionData(**saved) if saved else None,
                    cache_reference_data=True,
                )
            return self._librus

    def save_session(self) -> None:
        if self._librus is not None and self._session_file is not None:
            try:
                _save_json(
                    self._session_file,
                    dataclasses.asdict(self._librus.session_data),
                    private=True,
                )
            except OSError as err:
                print(f"Could not save the session file: {err}", file=sys.stderr)

    async def close(self) -> None:
        if self._librus is not None:
            self.save_session()
            await self._librus.close()


def main() -> int:
    login = os.environ.get("LIBRUS_LOGIN")
    password = os.environ.get("LIBRUS_PASSWORD")
    if not login or not password:
        print(
            "librus-synergia-mcp: set LIBRUS_LOGIN and LIBRUS_PASSWORD in the MCP "
            "client's configuration for this server.",
            file=sys.stderr,
        )
        return 2
    session_file = os.environ.get("LIBRUS_SESSION_FILE")
    account = _Account(login, password, Path(session_file).expanduser() if session_file else None)
    server = build_server(
        account.get,
        allow_open_messages=os.environ.get("LIBRUS_MCP_OPEN_MESSAGES") == "1",
        after_call=account.save_session,
        close=account.close,
    )
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
