"""The MCP server (`librus_synergia.mcp_server`), driven through a real MCP
client connected in-process, over a stand-in for `Librus`."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from typing import Any, cast

import pytest
from mcp import Client

from librus_synergia import mcp_server
from librus_synergia.exceptions import LibrusAuthError, LibrusUnexpectedResponseError
from librus_synergia.librus import Librus, week_start_of
from librus_synergia.mcp_server import build_server, weighted_average
from librus_synergia.models import (
    AttendanceData,
    AttendanceTypeData,
    ClassData,
    GradeCategoryData,
    GradeData,
    GradingSystemData,
    HomeworkAssignmentData,
    HomeworkEventData,
    LessonData,
    LuckyNumberData,
    MeData,
    MessageData,
)

TODAY = date(2026, 12, 9)  # a Wednesday


def _grade(
    grade_id: int,
    value: str,
    *,
    subject_id: int = 1,
    category_id: int | None = 10,
    semester: int | None = 1,
    add_date: str = "2026-10-01 10:00:00",
    **flags: Any,
) -> GradeData:
    return GradeData(
        id=grade_id,
        value=value,
        category_id=category_id,
        subject_id=subject_id,
        semester=semester,
        add_date=add_date,
        is_semester_proposition=flags.pop("is_semester_proposition", False),
        is_final_proposition=flags.pop("is_final_proposition", False),
        **flags,
    )


class FakeLibrus:
    """The `Librus` methods the server calls, with fixed answers."""

    def __init__(self) -> None:
        self.opened: list[str] = []
        self.fail_with: Exception | None = None

    def _check(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    async def me(self) -> MeData:
        self._check()
        return MeData(account_id="1", first_name="Zosia", last_name="Kowalska")

    async def school_class(self) -> ClassData:
        return ClassData(
            number=7,
            symbol="a",
            tutor_id=5,
            begin_school_year="2026-09-01",
            end_first_semester="2027-01-31",
            end_school_year="2027-06-25",
        )

    async def school(self) -> None:
        return None

    async def student_number(self) -> int:
        raise LibrusUnexpectedResponseError("informacja page changed")

    async def teachers(self) -> dict[int | str, str]:
        return {5: "Anna Nowak"}

    async def subjects(self) -> dict[int | str, str]:
        return {1: "Matematyka", 2: "Język polski"}

    async def classrooms(self) -> dict[int | str, str]:
        return {7: "12"}

    async def grades(self) -> list[GradeData]:
        self._check()
        return [
            _grade(1, "5", category_id=10),  # weight 3
            _grade(2, "3", category_id=11),  # weight 1
            _grade(3, "np", category_id=11),  # not a number
            _grade(4, "1", category_id=12),  # category doesn't count
            _grade(5, "4", is_semester_proposition=True),
            _grade(6, "6", subject_id=2, semester=2, add_date="2026-12-01 09:00:00"),
            _grade(7, "4+", subject_id=2, improves_id=6, add_date="2026-12-05 09:00:00"),
        ]

    async def grade_categories(self) -> dict[int, GradeCategoryData]:
        return {
            10: GradeCategoryData(id=10, name="Sprawdzian", count_to_average=True, weight=3),
            11: GradeCategoryData(id=11, name="Kartkówka", count_to_average=True, weight=1),
            12: GradeCategoryData(id=12, name="Próbna", count_to_average=False, weight=1),
        }

    async def grading_system(self) -> GradingSystemData:
        return GradingSystemData()

    async def timetable(self, week_of: date | None = None) -> dict[date, list[LessonData]]:
        if week_of != week_start_of(TODAY):
            return {}
        return {
            TODAY: [
                LessonData(
                    lesson_no=1,
                    hour_from="08:00",
                    hour_to="08:45",
                    subject_id=1,
                    teacher_id=5,
                    classroom_id=7,
                    is_canceled=True,
                    is_substitution=False,
                )
            ]
        }

    async def free_days(self) -> list[Any]:
        return []

    async def agenda(self) -> list[HomeworkEventData]:
        return [
            HomeworkEventData(
                id=1,
                date=(TODAY + timedelta(days=2)).isoformat(),
                content="Ułamki",
                category_id=3,
                subject_id=1,
                time_from=None,
            ),
            HomeworkEventData(
                id=2,
                date=(TODAY - timedelta(days=2)).isoformat(),
                content="Already past",
                category_id=3,
                subject_id=1,
                time_from=None,
            ),
        ]

    async def agenda_categories(self) -> dict[int, str]:
        return {3: "Sprawdzian"}

    async def homework(self) -> list[HomeworkAssignmentData]:
        return [
            HomeworkAssignmentData(
                id="h1",
                topic="Zadania 1-5",
                text="str. 40",
                teacher_id=5,
                date="2026-12-08",
                due_date=(TODAY + timedelta(days=1)).isoformat(),
                category_id=None,
                lesson_id=77,
            )
        ]

    async def homework_categories(self) -> dict[int, str]:
        return {}

    async def lesson_subjects(self) -> dict[int, int]:
        return {77: 1, 78: 2}

    async def attendances(self) -> list[AttendanceData]:
        def record(n: int, type_id: int, lesson_id: int) -> AttendanceData:
            return AttendanceData(
                id=n,
                lesson_id=lesson_id,
                lesson_no=n,
                date=f"2026-12-0{n}",
                semester=1,
                type_id=type_id,
            )

        return [record(1, 100, 77), record(2, 1, 77), record(3, 3, 78), record(4, 2, 78)]

    async def attendance_types(self) -> dict[int, AttendanceTypeData]:
        return {
            100: AttendanceTypeData(id=100, name="Obecność", is_presence_kind=True),
            1: AttendanceTypeData(id=1, name="Nieobecność", is_presence_kind=False),
            3: AttendanceTypeData(id=3, name="Nieobecność uspr.", is_presence_kind=False),
            2: AttendanceTypeData(id=2, name="Spóźnienie", is_presence_kind=True),
        }

    async def messages(self, mailbox: str = "inbox", *, limit: int = 10) -> list[MessageData]:
        return [
            MessageData(
                id="m1",
                sender_name="Anna Nowak",
                topic="Wycieczka",
                content="Szanowni Państwo...",
                send_date="2026-12-08 10:00:00",
                read_date=None,
                has_attachment=False,
                mailbox=mailbox,
            )
        ][:limit]

    async def message(self, message_id: str, mailbox: str = "inbox") -> Any:
        self.opened.append(message_id)
        return None

    async def lucky_number(self) -> LuckyNumberData:
        return LuckyNumberData(day=TODAY.isoformat(), number=12)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "school_today", lambda: TODAY)


def _server(fake: FakeLibrus, **kwargs: Any) -> Any:
    async def get() -> Librus:
        return cast(Librus, fake)

    return build_server(get, **kwargs)


async def _call(fake: FakeLibrus, tool: str, args: dict[str, Any] | None = None) -> Any:
    async with Client(_server(fake)) as client:
        result = await client.call_tool(tool, args or {})
    return result


def test_weighted_average_skips_term_grades_non_numbers_and_non_counting_categories() -> None:
    fake = FakeLibrus()
    grades = asyncio.run(fake.grades())
    categories = asyncio.run(fake.grade_categories())
    # (5*3 + 3*1) / 4 - "np", the non-counting 1 and the proposition left out
    assert weighted_average([g for g in grades if g.subject_id == 1], categories) == 4.5


async def test_tools_are_read_only_and_read_message_is_opt_in() -> None:
    async with Client(_server(FakeLibrus())) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert "read_message" not in tools
    assert {"grades", "timetable", "upcoming", "attendance", "messages"} <= set(tools)
    for tool in tools.values():
        assert tool.annotations is not None and tool.annotations.read_only_hint is True

    async with Client(_server(FakeLibrus(), allow_open_messages=True)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert tools["read_message"].annotations is not None
    assert tools["read_message"].annotations.read_only_hint is False


async def test_grades_per_subject_with_averages_proposals_and_corrections() -> None:
    result = await _call(FakeLibrus(), "grades")
    assert not result.is_error
    data = result.structured_content
    maths = next(s for s in data["subjects"] if s["subject"] == "Matematyka")
    assert maths["average_semester_1"] == 4.5
    assert maths["proposed_semester_grade"] == "4"
    assert [g["value"] for g in maths["grades"]] == ["5", "3", "np", "1"]
    assert maths["grades"][0]["category"] == "Sprawdzian"
    assert maths["grades"][0]["teacher"] is None
    polish = next(s for s in data["subjects"] if s["subject"] == "Język polski")
    assert polish["grades"][1]["corrects"] == "6"


async def test_grades_subject_filter_ignores_case_and_polish_letters() -> None:
    result = await _call(FakeLibrus(), "grades", {"subject": "JEZYK"})
    assert [s["subject"] for s in result.structured_content["subjects"]] == ["Język polski"]

    missing = await _call(FakeLibrus(), "grades", {"subject": "chemia"})
    assert missing.is_error


async def test_grades_since_filters_the_lists() -> None:
    result = await _call(FakeLibrus(), "grades", {"since": "2026-12-03"})
    polish = next(
        s for s in result.structured_content["subjects"] if s["subject"] == "Język polski"
    )
    assert [g["value"] for g in polish["grades"]] == ["4+"]

    bad = await _call(FakeLibrus(), "grades", {"since": "yesterday"})
    assert bad.is_error


async def test_timetable_marks_cancelled_lessons_and_limits_days() -> None:
    result = await _call(FakeLibrus(), "timetable", {"days": 1})
    day = result.structured_content["days"][0]
    assert day["date"] == TODAY.isoformat()
    assert day["lessons"][0] == {
        "lesson_no": 1,
        "from": "08:00",
        "to": "08:45",
        "subject": "Matematyka",
        "teacher": "Anna Nowak",
        "room": "12",
        "canceled": True,
    }
    assert (await _call(FakeLibrus(), "timetable", {"days": 60})).is_error


async def test_upcoming_lists_future_tests_and_homework_with_subject() -> None:
    result = await _call(FakeLibrus(), "upcoming", {"days": 7})
    data = result.structured_content
    assert [e["text"] for e in data["agenda"]] == ["Ułamki"]
    assert data["agenda"][0]["kind"] == "test"
    assert data["homework"][0]["subject"] == "Matematyka"


async def test_attendance_counts_absences_lateness_and_subjects() -> None:
    result = await _call(FakeLibrus(), "attendance")
    data = result.structured_content
    assert data["recorded"] == 4
    assert data["present"] == 2
    assert (data["unexcused"], data["excused"], data["late"]) == (1, 1, 1)
    assert data["attendance_percentage"] == 50.0
    assert data["by_subject"]["Matematyka"] == {"recorded": 2, "absent": 1, "late": 0}
    assert [a["kind"] for a in data["absences_and_latenesses"]] == ["late", "excused", "unexcused"]


async def test_student_without_register_number_still_answers() -> None:
    result = await _call(FakeLibrus(), "student")
    data = result.structured_content
    assert data["name"] == "Zosia Kowalska"
    assert data["class"] is not None
    assert data["homeroom_teacher"] == "Anna Nowak"
    assert data["register_number"] is None


async def test_messages_list_never_opens_a_message() -> None:
    fake = FakeLibrus()
    result = await _call(fake, "messages", {"limit": 5})
    assert result.structured_content["messages"][0]["read"] is False
    assert fake.opened == []


async def test_librus_errors_come_back_as_tool_errors() -> None:
    fake = FakeLibrus()
    fake.fail_with = LibrusAuthError("bad password")
    result = await _call(fake, "grades")
    assert result.is_error
    assert "Logging in to Librus failed" in result.content[0].text


async def test_after_call_runs_after_every_call() -> None:
    calls: list[int] = []
    fake = FakeLibrus()
    async with Client(_server(fake, after_call=lambda: calls.append(1))) as client:
        await client.call_tool("lucky_number", {})
        await client.call_tool("messages", {})
    assert len(calls) == 2


def test_main_needs_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LIBRUS_LOGIN", raising=False)
    monkeypatch.delenv("LIBRUS_PASSWORD", raising=False)
    assert mcp_server.main() == 2
    assert "LIBRUS_LOGIN" in capsys.readouterr().err
