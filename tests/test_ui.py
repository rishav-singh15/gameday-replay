"""Dashboard behaviour through Streamlit's own test runner, with a clock the test controls.

These tests cover actions, reruns and visible text. Layout, focus, the half-second timer and
downloads need a real browser; ``docs/validation.md`` lists those checks and their results.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from html import unescape
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from gameday.build import descriptor_path
from gameday.config import REPO_ROOT, Settings
from gameday.domain import Event, Pick, PickStatus, PickType, Resolution, Side
from gameday.replay import Checkpoint, Mode, ReplaySession, fold, initial
from gameday.service import Service
from gameday.store import SnapshotError, SnapshotStore
from ui import components

APP = str(REPO_ROOT / "app.py")
GAME, OTHER = "syn-1", "syn-2"
SYNTHETIC = "Synthetic example · no historical result"
TEXT_BLOCKS = (
    "title", "header", "subheader", "markdown", "caption", "text", "code", "html", "warning",
    "error", "info", "success",
)  # fmt: skip


@dataclass
class Page:
    """One browser session. Each has its own state; the clock is shared like real time."""

    clock: list[float]
    app: AppTest = field(default_factory=lambda: AppTest.from_file(APP, default_timeout=30))

    def open(self) -> Page:
        self.app.run()
        assert not self.app.exception
        return self

    def click(self, key: str) -> Page:
        self.app.button(key=key).click().run()
        assert not self.app.exception
        return self

    def show(self, view: str) -> Page:
        self.app.segmented_control(key="view").set_value(view).run()
        assert not self.app.exception
        return self

    def wait(self, seconds: float = 0.5) -> Page:
        """Let the clock move, then rerun as the half-second timer would."""
        self.clock[0] += seconds
        self.app.run()
        assert not self.app.exception
        return self

    def play_until(self, *modes: Mode, limit: int = 200) -> Page:
        for _ in range(limit):
            if self.session.mode in modes:
                return self
            self.wait()
        raise AssertionError(f"never reached {modes}, stopped at {self.session.cursor}")

    @property
    def session(self) -> ReplaySession:
        return self.app.session_state["session"]

    @property
    def buttons(self) -> dict[str, object]:
        return {button.key: button for button in self.app.button}

    @property
    def text(self) -> str:
        """Everything a reader can see, without markup or styles."""
        parts = [str(item.value) for kind in TEXT_BLOCKS for item in self.app.get(kind)]
        parts += [button.label for button in self.app.button]
        parts += [expander.label for expander in self.app.expander]
        joined = " ".join(part for part in parts if "<style>" not in part)
        return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", joined)))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [5_000.0]
    monkeypatch.setattr("ui.replay.monotonic", lambda: now[0])
    st.cache_resource.clear()
    return now


@pytest.fixture
def page(clock: list[float]) -> Page:
    return Page(clock).open()


@pytest.fixture
def asked(page: Page) -> Page:
    """A replay stopped at its first contextual question, play 18."""
    return page.click("gd-featured-start").play_until(Mode.AWAITING)


@pytest.fixture
def finished(asked: Page) -> Page:
    """A replay at its final, after choosing Ridge correctly."""
    asked.click("gd-answer-1-18-A").click("gd-resume-1")
    asked.app.segmented_control(key="gd-speed-1").set_value("Express").run()
    return asked.play_until(Mode.DONE)


# --------------------------------------------------------------------------------------------
# First seconds
# --------------------------------------------------------------------------------------------


def test_home_shows_one_start_action_and_only_pregame_facts(page: Page) -> None:
    text = page.text
    assert SYNTHETIC in text
    assert "Harbor" in text
    assert "Ridge" in text
    assert "Saturday 12 July 2025, 4:00 pm Eastern" in text
    assert "Harbor averaged 79.0 points in five earlier games." in text
    assert "Starts without a winner pick." in text
    primary = [button.key for button in page.app.button if button.proto.type == "primary"]
    assert primary == ["gd-featured-start"]
    for secret in ("78–74", "78", "74", "84–81", "410", "451", "overtime"):
        assert secret not in text


def test_start_shows_a_moving_score_within_one_click(page: Page) -> None:
    page.click("gd-featured-start")
    assert page.app.session_state["view"] == "Replay"
    assert page.session.mode == Mode.RUNNING
    assert page.session.cursor == 5
    assert "Latest plays" in page.text
    assert "gd-pause-1" in page.buttons
    assert SYNTHETIC in page.text
    page.wait()
    assert page.session.cursor == 10


def test_a_rerun_before_the_timer_is_due_changes_nothing(page: Page) -> None:
    page.click("gd-featured-start")
    before = page.session
    page.wait(0.2).wait(0.15)
    assert page.session is before


def test_every_speed_reaches_the_same_question(page: Page, clock: list[float]) -> None:
    for speed, batch in (("Slow", 1), ("Standard", 5), ("Express", 15)):
        visitor = Page(clock).open()
        visitor.app.session_state["speed"] = speed
        visitor.click("gd-featured-start")
        assert visitor.session.cursor == batch
        visitor.play_until(Mode.AWAITING)
        assert visitor.session.cursor == 18
        assert visitor.session.pending.trigger == (14, 16, 18)


# --------------------------------------------------------------------------------------------
# Questions
# --------------------------------------------------------------------------------------------


def test_the_replay_waits_for_an_answer(asked: Page) -> None:
    text = asked.text
    assert "The replay is paused. Harbor: six unanswered points and a new lead." in text
    assert "Who scores the next point before this period ends?" in text
    assert "There is no timer: it waits until you answer or skip." in text
    assert asked.buttons["gd-resume-1"].disabled
    assert asked.buttons["gd-step-1"].disabled
    asked.wait(600).wait(600)
    assert asked.session.cursor == 18
    assert asked.session.mode == Mode.AWAITING


def test_answer_locks_before_the_deciding_play_and_shows_the_proof(asked: Page) -> None:
    asked.clock[0] += 3.25
    asked.click("gd-answer-1-18-A")
    response = asked.session.responses[-1]
    assert (response.code, response.lock_cursor, response.elapsed_ms) == ("A", 18, 3250)
    assert asked.session.mode == Mode.PAUSED
    assert asked.session.cursor == 18
    assert "Your answer: Ridge" in asked.text
    asked.click("gd-resume-1").play_until(Mode.RUNNING).wait()
    text = asked.text
    assert "Ridge. You called it: +10 points." in text
    assert "10 points, 1 of 1 correct" in text
    assert "Settled by play #21 at Q1 5:41, score 10–10. Evidence #18, #21, rules r1." in text
    assert "Decides the question" in text


def test_a_wrong_answer_earns_nothing_and_a_skip_is_not_graded(asked: Page) -> None:
    asked.click("gd-answer-1-18-N").click("gd-resume-1").wait()
    assert "Ridge. You chose Neither, so no points." in asked.text
    assert "0 points, 0 of 1 correct" in asked.text
    asked.click("gd-restart-1").click("gd-restart-yes-1")
    asked.click("gd-answer-2-0-skip").play_until(Mode.AWAITING)
    asked.click("gd-answer-2-18-skip").click("gd-resume-2").wait()
    assert "Ridge. You skipped this one." in asked.text
    assert "No graded answers yet." in asked.text


def test_a_second_click_on_an_old_answer_changes_nothing(asked: Page) -> None:
    button = asked.app.button(key="gd-answer-1-18-A")
    button.click().run()
    locked = asked.session
    asked.app.session_state["session"] = locked
    button.click().run()  # the browser sends a click for a button that is already gone
    assert asked.session.responses == locked.responses
    assert asked.session.cursor == 18


def test_a_stale_step_is_refused_and_explained(page: Page) -> None:
    page.click("gd-featured-start").click("gd-pause-1")
    session, service_events = page.session, SnapshotStore(REPO_ROOT / "data" / "demo.sqlite")
    ahead = fold(session.projection, service_events.read_range(GAME, session.cursor, 9))
    step = page.app.button(key="gd-step-1").click()
    page.app.session_state["session"] = replace(session, projection=ahead)
    step.run()
    assert page.session.cursor == 9
    assert "The replay has already moved on. Nothing was changed." in page.text


# --------------------------------------------------------------------------------------------
# Controls
# --------------------------------------------------------------------------------------------


def test_pause_step_and_resume_keep_the_exact_play(page: Page) -> None:
    page.click("gd-featured-start").click("gd-pause-1")
    cursor = page.session.cursor
    page.wait(30)
    assert page.session.cursor == cursor
    page.click("gd-step-1")
    assert page.session.cursor == cursor + 1
    assert page.session.mode == Mode.PAUSED
    page.click("gd-resume-1")
    assert page.session.mode == Mode.RUNNING
    assert page.session.cursor == cursor + 6


def test_restart_asks_first_and_then_clears_answers(asked: Page) -> None:
    asked.click("gd-answer-1-18-A").click("gd-restart-1")
    assert "This clears your answers and points here." in asked.text
    asked.click("gd-restart-no-1")
    assert asked.session.cursor == 18
    asked.click("gd-restart-1").click("gd-restart-yes-1")
    assert asked.session.epoch == 2
    assert asked.session.cursor == 0
    assert asked.session.responses == ()
    assert "Before tip. The replay starts when you choose." in asked.text
    asked.click("gd-answer-2-0-H")
    assert asked.session.responses[0].code == "H"
    assert asked.session.mode == Mode.RUNNING


def test_leaving_the_replay_pauses_it_and_home_offers_the_way_back(page: Page) -> None:
    page.click("gd-featured-start").show("Developer")
    cursor = page.session.cursor
    assert page.session.mode == Mode.PAUSED
    page.wait(30).show("Home")
    assert "Harbor against Ridge is paused where you left it." in page.text
    page.click("gd-return")
    assert page.app.session_state["view"] == "Replay"
    assert page.session.cursor == cursor


def test_starting_another_game_asks_before_closing_the_current_one(page: Page) -> None:
    page.click("gd-featured-start").show("Home").click(f"gd-start-{OTHER}")
    assert page.session.game_id == GAME
    assert "Starting a new replay closes the one in progress" in page.text
    page.click("gd-open-no")
    assert page.session.game_id == GAME
    page.show("Home").click(f"gd-start-{OTHER}").click("gd-open-yes")
    assert page.session.game_id == OTHER
    assert page.session.epoch == 2


def test_preview_names_its_support_and_records_a_winner_choice(page: Page) -> None:
    page.click(f"gd-preview-{GAME}")
    text = page.text
    assert "Earlier games counted 5 5" in text
    assert "Won and lost 3–2 2–3" in text
    assert "No earlier meeting this season is on record." in text
    assert "Only games finished well before tip are counted." in text
    assert "No odds, nothing at stake." in text
    page.app.checkbox(key=f"gd-paused-{GAME}").check()
    page.click(f"gd-win-{GAME}-A")
    assert page.session.mode == Mode.PAUSED
    assert page.session.cursor == 0
    assert page.session.responses[0].code == "A"
    assert "Your answer: Ridge" in page.text


# --------------------------------------------------------------------------------------------
# Separation and recovery
# --------------------------------------------------------------------------------------------


def test_two_visitors_do_not_share_answers_or_position(clock: list[float]) -> None:
    first, second = Page(clock).open(), Page(clock).open()
    first.click("gd-featured-start").play_until(Mode.AWAITING).click("gd-answer-1-18-A")
    assert second.app.session_state["view"] == "Home"
    assert "session" not in second.app.session_state
    second.click(f"gd-start-{OTHER}")
    first.click("gd-resume-1").wait()
    assert first.session.game_id == GAME
    assert first.session.tally.points == 10
    assert second.session.game_id == OTHER
    assert second.session.tally.points == 0
    assert second.session.responses[0].code is None


def test_a_replay_survives_a_code_reload_from_its_checkpoint(asked: Page) -> None:
    asked.click("gd-answer-1-18-A").click("gd-resume-1").wait()
    before = asked.session
    asked.app.session_state["session"] = object()  # what an old class looks like after a reload
    asked.app.run()
    assert asked.session.cursor == before.cursor
    assert asked.session.projection == before.projection
    assert asked.session.tally == before.tally
    assert asked.session.mode == Mode.PAUSED


def test_an_unusable_checkpoint_is_closed_not_trusted(asked: Page) -> None:
    saved = Checkpoint(*asked.app.session_state["checkpoint"])
    broken = replace(saved, cursor=saved.cursor + 1)
    asked.app.session_state["checkpoint"] = tuple(
        getattr(broken, name) for name in broken.__slots__
    )
    asked.app.session_state["session"] = object()
    asked.app.run()
    assert not asked.app.exception
    assert "No replay is open" in asked.text
    assert "could not be restored. Start a fresh one." in asked.text


def test_a_read_failure_pauses_without_inventing_a_result(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    page.click("gd-featured-start")
    cursor, original = page.session.cursor, SnapshotStore.read_range

    def broken(*_args: object, **_kwargs: object) -> tuple[Event, ...]:
        raise SnapshotError("storage is not available")

    monkeypatch.setattr(SnapshotStore, "read_range", broken)
    page.wait()
    assert page.session.mode == Mode.PAUSED
    assert page.session.cursor == cursor
    assert "The recording could not be read. Try Continue in a moment." in page.text
    monkeypatch.setattr(SnapshotStore, "read_range", original)
    page.click("gd-resume-1")
    assert page.session.cursor == cursor + 5


def test_a_recording_that_stops_early_voids_open_questions(
    asked: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked.click("gd-answer-1-18-A")
    original = SnapshotStore.read_range

    def truncated(
        store: SnapshotStore, game_id: str, after: int, through: int
    ) -> tuple[Event, ...]:
        return original(store, game_id, after, min(through, 19)) if after < 19 else ()

    monkeypatch.setattr(SnapshotStore, "read_range", truncated)
    asked.click("gd-resume-1").play_until(Mode.INVALID)
    text = asked.text
    assert "This recording stopped being reliable, so the replay ended." in text
    assert "Unresolved questions are void and worth nothing. Build demo1." in text
    assert "Void. No points either way." in text
    assert asked.session.tally.points == 0
    asked.show("Report & Studio")
    assert "The report opens at the final buzzer" in asked.text


# --------------------------------------------------------------------------------------------
# Failing closed
# --------------------------------------------------------------------------------------------


def _settings(database: Path) -> Settings:
    class Patched(Settings):
        @property
        def bundle_db_path(self) -> Path:
            return database

        @property
        def bundle_descriptor_path(self) -> Path:
            return descriptor_path(database)

    return Patched()


@pytest.mark.parametrize("damage", ["database", "descriptor", "missing"])
def test_a_damaged_bundle_shows_no_game(
    clock: list[float], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    copy = tmp_path / "demo.sqlite"
    shutil.copy(REPO_ROOT / "data" / "demo.sqlite", copy)
    shutil.copy(REPO_ROOT / "data" / "demo.json", descriptor_path(copy))
    if damage == "database":
        with copy.open("r+b") as stream:
            stream.seek(9000)
            stream.write(b"\x00\x01\x02\x03")
    elif damage == "descriptor":
        descriptor_path(copy).write_text("{}", encoding="utf-8")
    else:
        copy.unlink()
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: _settings(copy)))
    page = Page(clock).open()
    assert "The replay data could not be verified, so nothing is shown." in page.text
    assert "Harbor" not in page.text
    assert not page.app.button


def test_a_mode_that_does_not_match_the_bundle_is_refused(
    clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GAMEDAY_MODE", "historical")
    page = Page(clock).open()
    assert "could not be verified" in page.text
    assert not page.app.button


def test_a_private_snapshot_needs_the_command_line_and_loopback(
    clock: list[float], demo_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["app.py", "--local-snapshot", str(demo_bundle)])
    page = Page(clock).open()
    assert "a private snapshot may be opened only on this computer" in page.text
    assert not page.app.button


def test_the_dashboard_runs_with_the_base_dependencies_only() -> None:
    """Community Cloud installs no extras, and the page must not need the HTTP API."""
    program = f"""
import sys

class Refuse:
    blocked = ("fastapi", "starlette", "uvicorn", "httpx", "sklearn", "scipy", "api")
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in self.blocked:
            raise ModuleNotFoundError(f"blocked: {{name}}")

import streamlit.testing.v1
for name in [n for n in sys.modules if n.split(".")[0] in Refuse.blocked]:
    del sys.modules[name]
sys.meta_path.insert(0, Refuse())
sys.argv = ["app.py"]
app = streamlit.testing.v1.AppTest.from_file({APP!r}, default_timeout=60).run()
assert not app.exception and not app.error
app.button(key="gd-featured-start").click().run()
assert not app.exception
app.segmented_control(key="view").set_value("Developer").run()
assert not app.exception and len(app.code) == 3
"""
    done = subprocess.run(  # noqa: S603 - fixed interpreter and program
        [sys.executable, "-c", program],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]


# --------------------------------------------------------------------------------------------
# After the final
# --------------------------------------------------------------------------------------------


def test_nothing_about_the_result_is_visible_early(asked: Page) -> None:
    asked.click("gd-answer-1-18-A").click("gd-resume-1").wait().click("gd-pause-1")
    seen = [asked.text]
    charts = [item.proto.spec for item in asked.app.get("plotly_chart")]
    for view in ("Home", "Report & Studio", "Developer"):
        seen.append(asked.show(view).text)
        charts += [item.proto.spec for item in asked.app.get("plotly_chart")]
    assert "The report opens at the final buzzer" in seen[2]
    for text in seen:
        for secret in ("78–74", "Final", "409", "410", "#226", "#390", "eight unanswered"):
            assert secret not in text
    for spec in charts:
        assert json.loads(spec)["layout"]["xaxis"]["range"] == [0.0, 10.0]


def test_report_summarizes_the_game_that_was_watched(finished: Page) -> None:
    assert "See the report" in finished.text
    finished.click("gd-to-report-1")
    text = finished.text
    assert "Harbor 20 19 21 18 78" in text
    assert "Ridge 18 20 17 19 74" in text
    assert "8 points Harbor, plays #214 to #226" in text
    assert "Lead changes 7" in text
    for moment in ("in play #18", "in play #226", "in play #390"):
        assert moment in text
    assert "Points 10 1 of 1 graded Skipped 1" in text
    assert "Winner Skipped Harbor #410" in text
    assert "Next points Ridge Ridge #21" in text


def test_studio_copy_must_be_reviewed_again_after_an_edit(finished: Page) -> None:
    finished.click("gd-to-report-1")
    app = finished.app
    area, review = "gd-text-1-recap", "gd-review-1-recap"
    download = "gd-download-1-recap"
    original = "Harbor finished ahead 78–74. Harbor scored eight unanswered points."
    assert app.text_area(key=area).value == original
    assert app.download_button(key=download).disabled
    app.checkbox(key=review).check().run()
    assert not app.download_button(key=download).disabled
    app.text_area(key=area).set_value("Harbor won by 5.").run()
    assert not app.checkbox(key=review).value
    assert app.download_button(key=download).disabled
    assert "Edited copy · verify changes. Not in this game's facts: 5." in finished.text
    assert original in finished.text
    app.button(key="gd-restore-1-recap").click().run()
    assert app.text_area(key=area).value == original
    assert "Every number has a source." in finished.text


def test_developer_view_shows_the_exact_api_documents(finished: Page, service: Service) -> None:
    finished.show("Developer")
    app = finished.app
    shown = {}
    for name in ("Questions", "State", "Plays", "Preview", "Health", "Report"):
        app.segmented_control(key="gd-document").set_value(name).run()
        shown[name] = json.loads(app.code[1].value)
    version = service.snapshot
    assert shown == {
        "Questions": service.picks_document(GAME, version, 410),
        "State": service.state_document(GAME, version, 410),
        "Plays": service.events_document(GAME, version, at=410, after=405),
        "Preview": service.preview_document(GAME, version),
        "Health": service.health_document(),
        "Report": service.report_document(GAME, version, 410),
    }
    assert not [key for key in finished.buttons if key and key.startswith("gd-")]


# --------------------------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------------------------


@pytest.fixture
def hostile() -> str:
    return "<script>alert('x')</script>&Co"


def test_display_text_is_escaped_everywhere(
    service: Service, hostile: str, make_events: Callable[..., list[Event]]
) -> None:
    game = service.game(GAME, service.snapshot)
    game = replace(game, home=replace(game.home, name=hostile))
    projection = service.project(GAME, service.snapshot, 21)
    pick, resolution = projection.picks[1], projection.resolutions[1]
    events = service.prefix(GAME, service.snapshot, 21)[17:]
    preview = service.get_preview(GAME, service.snapshot).preview
    pieces = [
        components.scoreboard_html(projection.state, game),
        components.feed_html(events, hostile, "Ridge", hostile),
        components.form_guide_html(preview, hostile, "Ridge"),
        components.proof_html(pick, resolution, None, events, hostile, "Ridge"),
        components.margin_table_html(projection.marks, hostile, "Ridge"),
        components.margin_figure(projection, hostile, "Ridge").to_json(),
    ]
    for piece in pieces:
        assert "<script" not in piece
        assert "u003cscript" not in piece


def test_a_long_quiet_stretch_is_counted_not_hidden(
    make_events: Callable[..., list[Event]],
) -> None:
    rows = ["5:00 H SCORE 2", *(f"4:{59 - i:02d} A MISS" for i in range(9)), "4:40 A SCORE 1"]
    events = make_events(*rows)
    projection = initial("s", "t-1")
    pick = Pick(
        id="p", type=PickType.NEXT, question="Q", options=("H", "A", "N"), opened=1, period=1,
        left_ms=300_000, h=2, a=0, reason="", reason_code=None, trigger=(1,), note="",
    )  # fmt: skip
    resolution = Resolution(
        pick_id="p", status=PickStatus.SETTLED, lock_cursor=1, settled_cursor=11, answer="A"
    )
    assert projection.cursor == 0
    html = components.tape_html(pick, resolution, events, "Home", "Away")
    assert "5 more plays, no points" in html
    assert "#6 to #10" in html
    assert html.count("Decides the question") == 1


def test_margin_summary_reads_naturally(service: Service) -> None:
    def summary(cursor: int) -> str:
        projection = service.project(GAME, service.snapshot, cursor)
        return components.margin_summary(projection, "Harbor", "Ridge")

    assert summary(0) == "No points have been scored yet."
    assert summary(18) == (
        "Harbor by 2 now. Harbor led by as many as 2. Ridge led by as many as 4. "
        "1 lead change so far."
    )
    assert summary(410) == (
        "Harbor by 4 at the final. Harbor led by as many as 7. Ridge led by as many as 6. "
        "7 lead changes."
    )


def test_chart_draws_revealed_scores_only(service: Service) -> None:
    projection = service.project(GAME, service.snapshot, 226)
    figure = components.margin_figure(projection, "Harbor", "Ridge", full=True)
    line = figure.data[2]
    assert max(line.x) == projection.state.elapsed / 60_000
    assert tuple(figure.layout.xaxis.range) == (0.0, 30.0)
    assert len(line.x) == len(projection.marks) + 2
    recent = components.margin_figure(
        service.project(GAME, service.snapshot, 410), "Harbor", "Ridge"
    )
    assert len(recent.data[2].x) <= components.CHART_POINTS + 2


def test_labels_and_times() -> None:
    assert components.mode_label("synthetic", "DEMO", 2025) == SYNTHETIC
    assert components.mode_label("historical", "WNBA", 2025) == "Historical replay · WNBA · 2025"
    assert components.tip_text("2025-01-02T01:05:00Z") == (
        "Wednesday 1 January 2025, 8:05 pm Eastern"
    )
    assert components.tip_text("2025-07-12T16:00:00Z") == "Saturday 12 July 2025, 12:00 pm Eastern"
    assert Side.H.value == "H"
