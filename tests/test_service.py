"""The shared contract, its bounds and its independence from any front end."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from gameday import replay
from gameday.config import REPO_ROOT
from gameday.domain import Phase, PickStatus
from gameday.reports import ReportLockedError
from gameday.service import (
    CursorRangeError,
    GameNotFoundError,
    Service,
    ServiceError,
    SnapshotChangedError,
)


def test_catalog_pages(service: Service) -> None:
    first = service.catalog("demo1", 0, 1)
    assert [g.id for g in first.items] == ["syn-1"]
    assert first.next_offset == 1
    second = service.catalog("demo1", 1, 1)
    assert [g.id for g in second.items] == ["syn-2"]
    assert second.next_offset is None
    assert service.catalog("demo1", 50, 10).items == ()
    for offset, limit in ((-1, 10), (0, 0), (0, 26)):
        with pytest.raises(ServiceError):
            service.catalog("demo1", offset, limit)


def test_every_operation_checks_the_version(service: Service) -> None:
    session = replay.new_session("old", "syn-1", epoch=1)
    calls = (
        lambda: service.catalog("old"),
        lambda: service.get_preview("syn-1", "old"),
        lambda: service.project("syn-1", "old", 1),
        lambda: service.event_page("syn-1", "old", after=0, at=1, limit=1),
        lambda: service.next_batch(session, epoch=1, cursor=0, budget=1, now=0.0),
        lambda: service.report(replay.initial("old", "syn-1")),
    )
    for call in calls:
        with pytest.raises(SnapshotChangedError):
            call()


@pytest.mark.parametrize("game_id", ["nope", "", "syn-1; DROP TABLE", "../syn-1", "x" * 65])
def test_unknown_games_are_not_found(service: Service, game_id: str) -> None:
    with pytest.raises(GameNotFoundError):
        service.project(game_id, "demo1", 1)
    with pytest.raises(GameNotFoundError):
        service.get_preview(game_id, "demo1")


def test_projection_bounds(service: Service) -> None:
    start = service.project("syn-1", "demo1", 0)
    assert start.state.phase == Phase.PRE
    assert start.signal is None
    assert start.resolutions[0].status == PickStatus.OPEN
    assert service.project("syn-1", "demo1", 410).state.phase == Phase.FINAL
    for cursor in (-1, 411, 1_500, 9_999):
        with pytest.raises(CursorRangeError) as caught:
            service.project("syn-1", "demo1", cursor)
        assert "410" not in str(caught.value), "the message must not reveal the length"


def test_event_pages_are_contiguous_and_bounded(service: Service) -> None:
    collected, after = [], 0
    while True:
        page = service.event_page("syn-1", "demo1", after=after, at=60, limit=25)
        collected += [e.seq for e in page.items]
        if page.next_after is None:
            break
        after = page.next_after
    assert collected == list(range(1, 61))
    assert service.event_page("syn-1", "demo1", after=60, at=60, limit=5).items == ()
    assert service.event_page("syn-1", "demo1", after=0, at=0, limit=5).items == ()
    single = service.event_page("syn-1", "demo1", after=17, at=18, limit=25)
    assert [e.seq for e in single.items] == [18]
    assert single.next_after is None
    for after, at in ((5, 4), (-1, 4), (0, 411)):
        with pytest.raises(CursorRangeError):
            service.event_page("syn-1", "demo1", after=after, at=at, limit=5)
    for limit in (0, 101):
        with pytest.raises(ServiceError):
            service.event_page("syn-1", "demo1", after=0, at=5, limit=limit)


def test_session_and_projection_agree_at_every_cursor(service: Service) -> None:
    session = replay.start(replay.new_session("demo1", "syn-1", epoch=1), None, 0.0)
    while session.cursor < 60:
        question = session.open_question
        if question is not None:
            session = replay.answer(
                session, question.id, None, epoch=1, cursor=session.cursor, now=1.0
            )
        session = service.next_batch(session, epoch=1, cursor=session.cursor, budget=1, now=1.0)
        assert session.projection == service.project("syn-1", "demo1", session.cursor)


def test_report_needs_this_snapshot_and_a_final(service: Service) -> None:
    with pytest.raises(ReportLockedError):
        service.report(service.project("syn-1", "demo1", 100))


def test_next_event_ends_quietly(service: Service) -> None:
    assert service.next_event("syn-1", 409).seq == 410
    assert service.next_event("syn-1", 410) is None
    assert service.next_event("syn-1", 1_500) is None


def test_runtime_core_needs_no_heavy_or_web_dependency() -> None:
    """The optional API image installs only Pydantic, FastAPI and Uvicorn."""
    code = (
        "import sys; import gameday.service, gameday.replay, gameday.reports, gameday.content, "
        "gameday.store, gameday.config; "
        "bad = sorted({'pandas', 'pyarrow', 'numpy', 'sklearn', 'scipy', 'streamlit', 'plotly', "
        "'fastapi'} & set(sys.modules)); print(','.join(bad))"
    )
    result = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == ""


def test_core_modules_never_import_a_front_end() -> None:
    for path in Path(REPO_ROOT, "gameday").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "import streamlit" not in text, path.name
        if path.name not in {"evaluate.py", "cli.py"}:
            assert "from api" not in text, path.name
            assert "fastapi" not in text, path.name
