"""The reducer, the session state machine, restoration and integrity failures."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace

import pytest

from gameday import replay
from gameday.domain import Event, Phase, PickStatus, ReasonCode
from gameday.picks import PickError
from gameday.replay import Mode, ReplayError, Speed


@pytest.fixture
def play(service):
    """A started syn-1 session at cursor 0, and its bounded event source."""
    session = replay.new_session("demo1", "syn-1", epoch=1, now=100.0)
    return replay.start(session, "H", 104.2), service.next_event


def run_to_end(session, next_event, batch: int, answers: str | None = "A"):
    """Drive a session with one batch size, answering every question the same way."""
    seen = []
    now = 200.0
    while session.mode not in (Mode.DONE, Mode.INVALID):
        if session.mode == Mode.AWAITING:
            pick = session.open_question
            seen.append((pick.id, session.cursor))
            session = replay.answer(
                session, pick.id, answers, epoch=session.epoch, cursor=session.cursor, now=now
            )
        session = replay.advance(
            session, next_event, epoch=session.epoch, cursor=session.cursor, batch=batch, now=now
        )
    return session, seen


def test_every_batch_size_gives_the_same_ledger(play) -> None:
    session, next_event = play
    baseline, asked = run_to_end(session, next_event, 1)
    assert asked == [("demo1.syn-1.r1.next.18", 18)]
    for batch in (2, 5, 7, 15, 1000):
        other, other_asked = run_to_end(session, next_event, batch)
        assert other.projection == baseline.projection
        assert other_asked == asked
        assert other.tally == baseline.tally


def test_stepwise_states_equal_direct_projection(service) -> None:
    projection = replay.initial("demo1", "syn-2")
    for cursor in range(1, 452):
        projection = replay.reduce_event(projection, service.next_event("syn-2", cursor - 1))
        if cursor % 37 == 0 or cursor > 440:
            assert projection == service.project("syn-2", "demo1", cursor)


def test_a_batch_stops_exactly_on_the_question(play) -> None:
    session, next_event = play
    session = replay.advance(session, next_event, epoch=1, cursor=0, batch=15)
    assert (session.cursor, session.mode) == (15, Mode.RUNNING)
    session = replay.advance(session, next_event, epoch=1, cursor=15, batch=15, now=5.0)
    assert (session.cursor, session.mode) == (18, Mode.AWAITING)
    assert session.open_question.opened == 18
    assert session.opened_at == 5.0
    with pytest.raises(ReplayError):
        replay.advance(session, next_event, epoch=1, cursor=18, batch=1)


def test_stale_or_repeated_ticks_change_nothing(play) -> None:
    session, next_event = play
    moved = replay.advance(session, next_event, epoch=1, cursor=0, batch=5)
    for epoch, cursor in ((1, 0), (2, 5), (1, 6)):
        with pytest.raises(ReplayError, match="moved on"):
            replay.advance(moved, next_event, epoch=epoch, cursor=cursor, batch=5)
    assert moved.cursor == 5


def test_timer_is_due_based_and_never_bursts(play) -> None:
    session, next_event = play
    assert session.next_due == 104.2
    first = replay.tick(session, next_event, 104.2)
    assert first.cursor == Speed.STANDARD.batch
    assert first.next_due == pytest.approx(104.7)
    assert replay.tick(first, next_event, 104.5) is first
    suspended = replay.tick(first, next_event, 9_999.0)
    assert suspended.cursor == 10, "a long gap advances one batch, not many"
    paused = replay.pause(suspended)
    assert replay.tick(paused, next_event, 99_999.0) is paused


def test_a_browser_timer_that_fires_a_little_early_is_not_skipped(play) -> None:
    """Measured in a browser: without slack, every early call was ignored and speed halved."""
    session, next_event = play
    session = replay.set_speed(session, Speed.SLOW)
    now, moves = 104.2, 0
    for early in (0.0, 0.004, 0.011, 0.002, 0.03, 0.0, 0.008):
        moved = replay.tick(session, next_event, now)
        moves += moved is not session
        session, now = moved, now + 0.5 - early
    assert moves == 7
    assert session.cursor == 7


def test_pause_step_resume_and_speed(play) -> None:
    session, next_event = play
    with pytest.raises(ReplayError, match="Pause"):
        replay.step(session, next_event, epoch=1, cursor=0, now=0.0)
    paused = replay.pause(session)
    assert replay.pause(paused) is paused
    stepped = replay.step(paused, next_event, epoch=1, cursor=0, now=0.0)
    assert (stepped.cursor, stepped.mode) == (1, Mode.PAUSED)
    resumed = replay.resume(stepped, 50.0)
    assert (resumed.mode, resumed.next_due) == (Mode.RUNNING, 50.0)
    assert replay.resume(resumed, 60.0) is resumed
    express = replay.set_speed(resumed, Speed.EXPRESS)
    assert replay.tick(express, next_event, 50.0).cursor == 16
    assert replay.set_speed(express, Speed.EXPRESS) is express
    assert [speed.batch for speed in Speed] == [1, 5, 15]


def to_question(session, next_event):
    while session.mode == Mode.RUNNING:
        session = replay.advance(
            session, next_event, epoch=session.epoch, cursor=session.cursor, batch=5, now=10.0
        )
    return session


def test_answering_locks_once_and_waits_for_continue(play) -> None:
    session = to_question(*play)
    pick = session.open_question
    with pytest.raises(ReplayError, match="first"):
        replay.resume(session, 11.0)
    answered = replay.answer(session, pick.id, "H", epoch=1, cursor=18, now=14.2)
    assert answered.mode == Mode.PAUSED
    assert answered.open_question is None
    assert answered.response(pick.id).elapsed_ms == 4_200
    assert replay.answer(answered, pick.id, "H", epoch=1, cursor=18, now=99.0) is answered
    with pytest.raises(PickError, match="already locked"):
        replay.answer(answered, pick.id, "A", epoch=1, cursor=18, now=99.0)
    moved = replay.step(answered, play[1], epoch=1, cursor=18, now=20.0)
    assert moved.cursor == 19
    assert replay.answer(moved, pick.id, "H", epoch=1, cursor=18, now=99.0) is moved


@pytest.mark.parametrize(
    ("epoch", "cursor", "code", "error"),
    [(2, 18, "H", ReplayError), (1, 17, "H", ReplayError), (1, 18, "X", PickError)],
)
def test_invalid_answers_do_not_change_the_session(play, epoch, cursor, code, error) -> None:
    session = to_question(*play)
    pick_id = session.open_question.id
    with pytest.raises(error):
        replay.answer(session, pick_id, code, epoch=epoch, cursor=cursor, now=11.0)
    assert session.open_question is not None


def test_unknown_or_expired_questions_are_refused(play) -> None:
    session, next_event = play
    with pytest.raises(ReplayError, match="no longer open"):
        replay.answer(session, "demo1.syn-1.r1.next.18", "H", epoch=1, cursor=0, now=1.0)
    waiting = to_question(session, next_event)
    skipped = replay.answer(waiting, waiting.open_question.id, None, epoch=1, cursor=18, now=11.0)
    assert skipped.tally.skipped == 1
    assert skipped.tally.answered == 1, "the winner answer still counts"


def test_ten_seconds_without_input_keeps_the_question_open(play) -> None:
    session, next_event = play
    waiting = to_question(session, next_event)
    for now in (12.0, 15.0, 20.0, 600.0):
        assert replay.tick(waiting, next_event, now) is waiting


def test_start_locks_the_winner_choice_or_an_explicit_skip(service) -> None:
    fresh = replay.new_session("demo1", "syn-1", epoch=3, now=0.0)
    assert fresh.open_question.id == "demo1.syn-1.r1.win.0"
    skipped = replay.start(fresh, None, 1.0)
    assert skipped.response("demo1.syn-1.r1.win.0").code is None
    with pytest.raises(PickError):
        replay.start(fresh, "N", 1.0)
    with pytest.raises(ReplayError, match="already started"):
        replay.start(skipped, "H", 2.0)
    with pytest.raises(ReplayError):
        replay.advance(fresh, service.next_event, epoch=3, cursor=0, batch=1)


def test_restart_clears_everything_under_a_new_epoch(play) -> None:
    session, _ = run_to_end(*play, 15)
    assert session.tally.points == 20
    again = replay.restart(session, 500.0)
    assert (again.epoch, again.cursor, again.mode) == (2, 0, Mode.READY)
    assert again.responses == ()
    assert again.tally.points == 0
    old = session.projection.picks[1].id
    with pytest.raises(ReplayError, match="earlier replay"):
        replay.answer(again, old, "A", epoch=1, cursor=18, now=1.0)


def test_sessions_do_not_share_state(service) -> None:
    first = replay.start(replay.new_session("demo1", "syn-1", epoch=1), "H", 0.0)
    second = replay.start(replay.new_session("demo1", "syn-1", epoch=1), "A", 0.0)
    first, _ = run_to_end(first, service.next_event, 15, "A")
    assert second.cursor == 0
    assert second.responses[0].code == "A"
    second, _ = run_to_end(second, service.next_event, 5, "H")
    assert first.projection == second.projection
    assert (first.tally.points, second.tally.points) == (20, 0)


def test_records_are_frozen(play) -> None:
    session, _ = play
    with pytest.raises(FrozenInstanceError):
        session.mode = Mode.DONE  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        session.projection.state.h = 99  # type: ignore[misc]


# --------------------------------------------------------------------------------------------
# Restoration
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stop", [0, 7, 18, 30, 410])
def test_restore_equals_the_original_session(play, service, stop: int) -> None:
    session, next_event = play
    while session.cursor < stop:
        if session.open_question is not None:
            session = replay.answer(
                session, session.open_question.id, "N", epoch=1, cursor=session.cursor, now=11.0
            )
        session = replay.advance(session, next_event, epoch=1, cursor=session.cursor, batch=1)
    saved = replay.checkpoint(session)
    restored = replay.restore(saved, service.prefix("syn-1", "demo1", stop), 500.0)
    assert restored.projection == session.projection
    assert restored.responses == session.responses
    assert restored.tally == session.tally
    assert restored.mode == (Mode.PAUSED if session.mode == Mode.RUNNING else session.mode)


def test_restore_refuses_a_record_that_does_not_fit(play, service) -> None:
    saved = replay.checkpoint(to_question(*play))
    prefix = service.prefix("syn-1", "demo1", 18)
    for changed, events in (
        (saved, prefix[:-1]),
        (replace(saved, pending_id="demo1.syn-1.r1.next.17"), prefix),
        (replace(saved, responses=(("demo1.other.r1.win.0", "H", 0, 0),)), prefix),
    ):
        with pytest.raises(ReplayError):
            replay.restore(changed, events, 0.0)
    with pytest.raises(PickError):
        replay.restore(
            replace(saved, responses=(("demo1.syn-1.r1.win.0", "H", 3, 0),)), prefix, 0.0
        )


# --------------------------------------------------------------------------------------------
# Integrity
# --------------------------------------------------------------------------------------------


def broken(events: list[Event], next_cursor: int) -> replay.Projection:
    projection = replay.fold(replay.initial("s1", "t-1"), events)
    assert projection.cursor == next_cursor
    return projection


def test_missing_event_invalidates_and_voids(make_events: Callable) -> None:
    events = make_events("9:00 H SCORE 2", "8:00 A MISS", "7:00 A SCORE 2")
    projection = replay.fold(replay.initial("s1", "t-1"), [events[0], events[2]])
    assert projection.state.phase == Phase.INVALID
    assert projection.problem == "Event 2 is missing."
    assert (projection.state.h, projection.cursor) == (2, 1), "the last trusted score remains"
    assert projection.resolutions[0].status == PickStatus.VOID
    assert projection.resolutions[0].reason_code == ReasonCode.INCOMPLETE
    with pytest.raises(ReplayError):
        replay.reduce_event(projection, events[1])


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (["9:00 H SCORE 2", "9:30 A MISS"], "backwards"),
        (["9:00 H SCORE 2", "Q2", "9:00 A MISS"], "before the previous one was closed"),
        (["0:0.0 - END_PERIOD", "0:0.0 H MISS"], "follows the end"),
        (["9:00 H SCORE 2", "0:0.0 - FINAL"], "before its last period"),
        (["9:00 H SCORE 2", "0:0.0 - END_PERIOD", "0:0.0 - FINAL"], "before its last period"),
    ],
)
def test_contradictions_invalidate(make_events: Callable, rows, message) -> None:
    projection = replay.fold(replay.initial("s1", "t-1"), make_events(*rows))
    assert projection.state.phase == Phase.INVALID
    assert message in projection.problem


REGULATION = ["0:0.0 - END_PERIOD", "Q2", "0:0.0 - END_PERIOD", "Q3", "0:0.0 - END_PERIOD", "Q4"]


def test_level_final_and_unneeded_overtime_are_refused(make_events: Callable) -> None:
    level = make_events(*REGULATION, "0:0.0 - END_PERIOD", "0:0.0 - FINAL")
    projection = replay.fold(replay.initial("s1", "t-1"), level)
    assert projection.state.phase == Phase.INVALID
    assert "level" in projection.problem
    assert projection.resolutions[0].status == PickStatus.VOID
    decided = make_events(*REGULATION, "5:00 H SCORE 2", "0:0.0 - END_PERIOD", "OT1", "4:00 A MISS")
    projection = replay.fold(replay.initial("s1", "t-1"), decided)
    assert "Overtime" in projection.problem


def test_another_game_never_mixes_in(make_events: Callable) -> None:
    foreign = make_events("9:00 H SCORE 2", game_id="t-2")
    projection = replay.fold(replay.initial("s1", "t-1"), foreign)
    assert projection.state.phase == Phase.INVALID
    assert projection.state.h == 0


def test_a_recording_that_just_stops_is_invalid_not_a_result(service) -> None:
    session = replay.start(replay.new_session("demo1", "syn-1", epoch=1), "H", 0.0)

    def truncated(game_id: str, after: int) -> Event | None:
        return service.next_event(game_id, after) if after < 300 else None

    session, _ = run_to_end(session, truncated, 15)
    assert session.mode == Mode.INVALID
    assert session.cursor == 300
    assert session.projection.resolutions[0].status == PickStatus.VOID
    assert session.projection.resolutions[1].status == PickStatus.SETTLED
    assert session.tally.void == 1


def test_overtime_games_finish(variant_bundle, open_service, expected) -> None:
    service = open_service(variant_bundle)
    wanted = expected["variants"]["var-double-ot"]
    projection = service.project("var-double-ot", "var1", wanted["events"])
    assert projection.state.phase == Phase.FINAL
    assert [mark.period for mark in projection.periods] == [1, 2, 3, 4, 5, 6]
    assert projection.periods[3].h == projection.periods[3].a
    assert projection.periods[4].h == projection.periods[4].a
