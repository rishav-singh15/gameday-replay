"""When questions open, who may answer, and stable identities."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from gameday import picks, replay
from gameday.domain import Flag, PickStatus, PickType


def fold(events) -> replay.Projection:
    return replay.fold(replay.initial("s1", "t-1"), events)


def next_pick(events):
    projection = fold(events)
    return next((p for p in projection.picks if p.type == PickType.NEXT), None)


def test_winner_question_is_the_only_one_before_tip() -> None:
    projection = replay.initial("demo1", "syn-1")
    assert len(projection.picks) == 1
    pick = projection.picks[0]
    assert pick.id == "demo1.syn-1.r1.win.0"
    assert pick.options == ("H", "A")
    assert (pick.period, pick.left_ms, pick.opened) == (1, 600_000, 0)
    assert projection.resolutions[0].status == PickStatus.OPEN


def test_reviewed_games_open_exactly_the_expected_questions(
    demo_bundle, variant_bundle, open_service, expected
) -> None:
    for bundle, version, section in (
        (demo_bundle, "demo1", "games"), (variant_bundle, "var1", "variants"),
    ):  # fmt: skip
        service = open_service(bundle)
        for game_id, wanted in expected[section].items():
            offers = service.project(game_id, version, wanted["events"]).picks[1:]
            if wanted["next"] is None:
                assert offers == (), game_id
                continue
            (offer,) = offers
            assert offer.opened == wanted["next"]["opened"], game_id
            assert offer.reason_code == wanted["next"]["reason"], game_id


def test_signal_row_wins_over_the_routine_fallback(service) -> None:
    pick = service.project("syn-1", "demo1", 18).picks[1]
    assert pick.reason_code == Flag.LEAD_CHANGE
    assert pick.trigger == (14, 16, 18)
    assert pick.question == "Who scores the next point before this period ends?"
    assert "Free throws count" in pick.note
    assert (pick.h, pick.a) == (10, 8)


def test_priority_is_recovery_then_lead_then_run(make_events: Callable) -> None:
    rows = ["9:50 A SCORE 3", "9:40 A SCORE 2"]
    assert next_pick(make_events(*rows)) is None
    run = next_pick(make_events(*rows, "9:30 A SCORE 1"))
    assert run.reason_code == Flag.RUN
    both = next_pick(
        make_events("9:50 A SCORE 3", "9:40 H SCORE 2", "9:30 H SCORE 2", "9:20 H SCORE 2")
    )
    assert both.reason_code == Flag.LEAD_CHANGE
    assert both.opened == 3, "the first eligible row is used"


@pytest.mark.parametrize(
    ("rows", "opened"),
    [
        (["6:01 H SCORE 2", "4:00 H MISS"], None),
        (["6:00 H SCORE 2"], 1),
        (["1:30 H SCORE 2"], 1),
        (["1:29 H SCORE 2"], None),
        (["0:0.0 - END_PERIOD", "Q2", "9:59 A SCORE 1"], 2),
        (["0:0.0 - END_PERIOD", "Q2", "1:29 A SCORE 1"], None),
    ],
)
def test_fallback_boundaries(make_events: Callable, rows, opened) -> None:
    pick = next_pick(make_events(*rows))
    assert (pick.opened if pick else None) == opened
    if pick:
        assert pick.reason_code == Flag.SCORING_UPDATE
        assert pick.reason.startswith("Scoring update: ")
        assert pick.trigger == (pick.opened,)


def test_no_question_opens_in_overtime(make_events: Callable) -> None:
    quarters = ["0:0.0 - END_PERIOD", "Q2", "0:0.0 - END_PERIOD", "Q3", "0:0.0 - END_PERIOD",
                "Q4", "0:0.0 - END_PERIOD", "OT1"]  # fmt: skip
    events = make_events(*quarters, "4:00 H SCORE 3", "3:50 H SCORE 3", "3:40 H SCORE 2")
    projection = fold(events)
    assert Flag.RUN in projection.highlights[-1].flags
    assert next_pick(events) is None


def test_only_one_next_question_per_game(service) -> None:
    projection = service.project("syn-1", "demo1", 410)
    assert [p.type for p in projection.picks] == [PickType.WIN, PickType.NEXT]


def test_identifiers_are_restricted() -> None:
    assert picks.pick_id("demo1", "espn-401736326", "next", 12) == (
        "demo1.espn-401736326.r1.next.12"
    )
    for snapshot, game in (("demo.1", "g"), ("demo1", "g/1"), ("", "g"), ("demo1", "g 1")):
        with pytest.raises(picks.PickError):
            picks.pick_id(snapshot, game, "win", 0)


def test_lock_rules(service) -> None:
    pick = service.project("syn-1", "demo1", 18).picks[1]
    for code in ("H", "A", "N", None):
        assert picks.choose(pick, code) == code
    for bad in ("h", "Harbor", "", "X"):
        with pytest.raises(picks.PickError):
            picks.choose(pick, bad)
    locked = picks.lock((), pick, "A", epoch=1, cursor=18, elapsed_ms=900)
    assert locked[0].lock_cursor == 18
    assert picks.lock(locked, pick, "A", epoch=1, cursor=25, elapsed_ms=1) is locked
    with pytest.raises(picks.PickError, match="already locked"):
        picks.lock(locked, pick, None, epoch=1, cursor=18, elapsed_ms=1)
    with pytest.raises(picks.PickError, match="moved on"):
        picks.lock((), pick, "A", epoch=1, cursor=19, elapsed_ms=1)


def test_winner_question_has_no_neither_option(service) -> None:
    pick = service.project("syn-1", "demo1", 0).picks[0]
    with pytest.raises(picks.PickError):
        picks.choose(pick, "N")
