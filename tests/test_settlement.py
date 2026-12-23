"""Outcomes, evidence, voids and points that cannot be counted twice."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from gameday import replay, settlement
from gameday.domain import NEITHER, PickStatus, ReasonCode, Response


def fold(events) -> replay.Projection:
    return replay.fold(replay.initial("s1", "t-1"), events)


def test_outcomes_match_the_hand_calculated_oracle(
    demo_bundle, variant_bundle, open_service, expected
) -> None:
    for bundle, version, section in (
        (demo_bundle, "demo1", "games"), (variant_bundle, "var1", "variants"),
    ):  # fmt: skip
        service = open_service(bundle)
        for game_id, wanted in expected[section].items():
            ledger = service.project(game_id, version, wanted["events"]).resolutions
            win = ledger[0]
            assert win.status == PickStatus.SETTLED, game_id
            assert win.reason_code == ReasonCode.FINAL_WINNER
            assert win.answer == wanted["win"]["answer"], game_id
            assert win.settled_cursor == wanted["win"]["settled"], game_id
            assert list(win.evidence) == wanted["win"]["evidence"], game_id
            if wanted["next"] is None:
                assert len(ledger) == 1
                continue
            answer = ledger[1]
            assert answer.answer == wanted["next"]["answer"], game_id
            assert answer.settled_cursor == wanted["next"]["settled"], game_id
            assert answer.reason_code == wanted["next"]["code"], game_id
            assert list(answer.evidence) == wanted["next"]["evidence"], game_id


def test_proof_records_the_whole_interval(service) -> None:
    proof = service.project("syn-1", "demo1", 21).resolutions[1]
    assert (proof.lock_cursor, proof.checked_from, proof.checked_to) == (18, 19, 21)
    assert (proof.settled_period, proof.settled_left_ms) == (1, 341_000)
    assert (proof.h, proof.a, proof.points) == (10, 10, 2)
    before = service.project("syn-1", "demo1", 20).resolutions[1]
    assert before.status == PickStatus.LOCKED
    assert (before.checked_from, before.checked_to) == (19, 20)
    assert before.answer is None


def test_a_question_is_open_only_at_its_own_cursor(service) -> None:
    assert service.project("syn-1", "demo1", 18).resolutions[1].status == PickStatus.OPEN
    later = service.project("syn-1", "demo1", 19).resolutions[1]
    assert (later.status, later.lock_cursor) == (PickStatus.LOCKED, 18)


def test_the_opening_score_cannot_settle_its_own_question(make_events: Callable) -> None:
    projection = fold(make_events("5:00 H SCORE 2"))
    assert projection.resolutions[1].status == PickStatus.OPEN
    assert projection.resolutions[1].answer is None


def test_same_clock_free_throw_counts(make_events: Callable) -> None:
    projection = fold(make_events("5:00 H SCORE 2", "5:00 A FOUL", "5:00 H SCORE 1"))
    assert projection.resolutions[1].answer == "H"
    assert projection.resolutions[1].settled_left_ms == 300_000


def test_neither_needs_the_period_end_and_stays_in_the_period(make_events: Callable) -> None:
    rows = ["5:00 H SCORE 2", "0:0.2 A MISS"]
    assert fold(make_events(*rows)).resolutions[1].status == PickStatus.LOCKED
    projection = fold(make_events(*rows, "0:0.0 - END_PERIOD", "Q2", "9:00 A SCORE 2"))
    settled = projection.resolutions[1]
    assert (settled.answer, settled.settled_cursor) == (NEITHER, 3)
    assert settled.reason_code == ReasonCode.PERIOD_EMPTY


def test_buzzer_basket_beats_the_period_end(make_events: Callable) -> None:
    projection = fold(make_events("5:00 H SCORE 2", "0:0.0 A SCORE 3", "0:0.0 - END_PERIOD"))
    assert projection.resolutions[1].answer == "A"


def test_corrupt_stream_voids_without_an_answer(make_events: Callable) -> None:
    events = make_events("5:00 H SCORE 2", "4:00 A MISS", "3:00 A SCORE 2")
    projection = fold([events[0], events[2]])
    for resolution in projection.resolutions:
        assert resolution.status == PickStatus.VOID
        assert resolution.answer is None
        assert resolution.reason_code == ReasonCode.INCOMPLETE
    ended = replay.finish_stream(fold(events[:1]))
    assert {r.status for r in ended.resolutions} == {PickStatus.VOID}


def test_settled_results_are_never_overwritten(service) -> None:
    settled = service.project("syn-1", "demo1", 21).resolutions[1]
    assert settlement.void(settled, ReasonCode.CORRECTED, "late change") is settled
    assert settlement.lock_unanswered(service.project("syn-1", "demo1", 18).picks[1], settled) is (
        settled
    )


@pytest.fixture
def final(service) -> replay.Projection:
    return service.project("syn-1", "demo1", 410)


def _answers(final: replay.Projection, win: str | None, following: str | None, epoch: int = 1):
    first, second = final.picks
    return (
        Response(epoch, first.id, win, 0, 100),
        Response(epoch, second.id, following, 18, 100),
    )


@pytest.mark.parametrize(
    ("win", "following", "points", "correct", "graded", "skipped"),
    [
        ("H", "A", 20, 2, 2, 0),
        ("H", "H", 10, 1, 2, 0),
        ("A", "N", 0, 0, 2, 0),
        (None, "A", 10, 1, 1, 1),
        (None, None, 0, 0, 0, 2),
    ],
)
def test_points(final, win, following, points, correct, graded, skipped) -> None:
    tally = settlement.tally(_answers(final, win, following), final.resolutions, 1)
    assert (tally.points, tally.correct, tally.graded, tally.skipped) == (
        points, correct, graded, skipped,
    )  # fmt: skip
    assert tally.eligible == 2
    assert settlement.session_points(_answers(final, win, following), final.resolutions, 1) == (
        points
    )


def test_repeats_and_other_epochs_never_add_points(final) -> None:
    answers = _answers(final, "H", "A")
    doubled = answers + answers + _answers(final, "H", "A", epoch=2)
    ledger = final.resolutions + final.resolutions
    assert settlement.session_points(doubled, ledger, 1) == 20
    assert settlement.session_points(answers, final.resolutions, 2) == 0


def test_unsettled_and_void_picks_are_worth_nothing(service, make_events: Callable) -> None:
    waiting = service.project("syn-1", "demo1", 20)
    tally = settlement.tally(_answers(waiting, "H", "A"), waiting.resolutions, 1)
    assert (tally.points, tally.pending, tally.graded) == (0, 2, 0)
    broken = replay.finish_stream(waiting)
    tally = settlement.tally(_answers(broken, "H", "A"), broken.resolutions, 1)
    assert (tally.points, tally.void, tally.answered, tally.graded) == (0, 2, 2, 0)
