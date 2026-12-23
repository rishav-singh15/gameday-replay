"""The r1 momentum rules, checked by hand and against an independent calculation."""

from __future__ import annotations

from collections.abc import Callable
from fractions import Fraction
from itertools import pairwise

import pytest

from gameday import replay
from gameday.domain import Event, Flag, Kind, Side
from gameday.signals import EXCITE_HIGH, WINDOW_MS, components, excitement


def fold(events: list[Event]) -> replay.Projection:
    return replay.fold(replay.initial("s1", events[0].game_id), events)


def each(events: list[Event]) -> list[replay.Projection]:
    projection = replay.initial("s1", events[0].game_id)
    result = []
    for event in events:
        projection = replay.reduce_event(projection, event)
        result.append(projection)
    return result


def test_worked_example_scores_exactly_71(service) -> None:
    signal = service.project("syn-1", "demo1", 18).signal
    assert (signal.margin, signal.delta120, signal.run, signal.recovery) == (2, 6, 6, 4)
    assert signal.lead_changed
    assert signal.scoring_rows == 3
    assert signal.excitement == 71
    assert signal.flags == (Flag.LEAD_CHANGE, Flag.RUN, Flag.EXCITEMENT)
    assert signal.evidence == (14, 16, 18)
    assert signal.explanation == "Six unanswered points and a new lead"
    parts = components(signal)
    assert [round(p.points, 2) for p in parts] == [28.0, 18.75, 20.0, 1.5, 2.5]
    assert sum(p.points for p in parts) == pytest.approx(70.75)
    assert sum(p.weight for p in parts) == 100


def _oracle(events: list[Event], index: int) -> dict[str, object]:
    """Recompute one row from scratch by scanning everything before it, with exact fractions."""
    seen = events[: index + 1]
    now = Fraction(seen[-1].elapsed, 1000)
    scores = [e for e in seen if e.kind == Kind.SCORE]
    home = sum(e.points for e in scores if e.side == Side.H)
    away = sum(e.points for e in scores if e.side == Side.A)
    run = 0
    for event in reversed(scores):
        if event.side != scores[-1].side:
            break
        run += event.points
    signs, h, a = [], 0, 0
    for event in scores:
        h, a = (h + event.points, a) if event.side == Side.H else (h, a + event.points)
        if h != a:
            signs.append(1 if h > a else -1)
    row_scored = seen[-1].kind == Kind.SCORE
    changed = row_scored and home != away and len(signs) > 1 and signs[-1] != signs[-2]
    window = [e for e in scores if now - 120 < Fraction(e.elapsed, 1000) <= now]
    value = (
        35 * max(Fraction(0), 1 - Fraction(abs(home - away), 10))
        + 25 * min(Fraction(1), Fraction(run, 8))
        + 20 * int(changed)
        + 15 * min(Fraction(1), now / 2400)
        + 5 * min(Fraction(1), Fraction(len(window), 6))
    )
    return {
        "excitement": int(value + Fraction(1, 2)),
        "delta": sum(e.points if e.side == Side.H else -e.points for e in window),
        "run": run * (scores[-1].side.sign if scores else 0),
        "changed": changed,
        "changes": sum(1 for x, y in pairwise(signs) if x != y),
        "score": (home, away),
    }


@pytest.mark.parametrize("game_id", ["syn-1", "syn-2"])
def test_every_row_matches_an_independent_calculation(service, game_id: str) -> None:
    total = {"syn-1": 410, "syn-2": 451}[game_id]
    events = list(service.prefix(game_id, "demo1", total))
    for index, projection in enumerate(each(events)):
        wanted = _oracle(events, index)
        signal, state = projection.signal, projection.state
        assert signal.excitement == wanted["excitement"], index + 1
        assert signal.delta120 == wanted["delta"], index + 1
        assert signal.run == wanted["run"] == state.run, index + 1
        assert signal.lead_changed == wanted["changed"], index + 1
        assert state.changes == wanted["changes"], index + 1
        assert (state.h, state.a) == wanted["score"], index + 1


def test_excitement_is_bounded_and_rounds_half_up() -> None:
    assert excitement(0, 8, True, 2_400_000, 6) == 100
    assert excitement(40, 0, False, 0, 0) == 0
    assert excitement(0, 0, False, 0, 0) == 35
    assert excitement(2, 6, True, 240_000, 3) == 71
    # 35 + 25/8 + 15/80 = 38.3125 rounds down; 15 * 80 s / 2400 s = 0.5 rounds up.
    assert excitement(0, 1, False, 30_000, 0) == 38
    assert excitement(20, 0, False, 80_000, 0) == 1
    assert excitement(1, 20, True, 9_000_000, 40) == 97


def test_window_excludes_a_score_exactly_120_seconds_old(make_events: Callable) -> None:
    states = each(make_events("9:00 H SCORE 2", "7:00.1 A SCORE 1", "7:00 A MISS"))
    assert WINDOW_MS == 120_000
    assert states[1].signal.delta120 == 1, "119.9 seconds old still counts"
    assert states[2].signal.delta120 == -1, "exactly 120 seconds old has left the window"


def test_same_clock_rows_and_period_breaks(make_events: Callable) -> None:
    states = each(
        make_events(
            "0:10.0 H SCORE 2", "0:10.0 H SCORE 1", "0:0.0 - END_PERIOD",
            "Q2", "9:55 H SCORE 3",
        )
    )  # fmt: skip
    assert [s.signal.run for s in states] == [2, 3, 3, 6]
    assert states[-1].signal.delta120 == 6, "the window crosses the break in elapsed time"
    assert Flag.RUN in states[-1].signal.flags


def test_lead_change_counts_through_ties_but_not_the_first_lead(make_events: Callable) -> None:
    changed = each(make_events("9:00 H SCORE 2", "8:00 A SCORE 2", "7:00 A SCORE 2"))
    assert [s.state.changes for s in changed] == [0, 0, 1]
    assert changed[1].state.ties == 1
    held = each(make_events("9:00 H SCORE 2", "8:00 A SCORE 2", "7:00 H SCORE 2"))
    assert [s.state.changes for s in held] == [0, 0, 0]


def test_run_flag_fires_once_and_rearms_after_an_answer(make_events: Callable) -> None:
    states = each(
        make_events(
            "9:00 H SCORE 3", "8:00 H SCORE 2", "7:00 H SCORE 1", "6:30 H SCORE 2",
            "6:00 A SCORE 1", "5:00 H SCORE 3", "4:00 H SCORE 3",
        )
    )  # fmt: skip
    fired = [s.state.cursor for s in states if Flag.RUN in s.signal.flags]
    assert fired == [3, 7]


def test_recovery_flag_needs_depth_gain_and_proximity(variant_bundle, open_service) -> None:
    service = open_service(variant_bundle)
    signal = service.project("var-comeback", "var1", 5).signal
    assert Flag.RECOVERY in signal.flags
    assert signal.recovery == 6
    assert signal.evidence == (3, 4, 5)
    assert signal.explanation == "Down eight, now within two, with six unanswered points"
    later = service.project("var-comeback", "var1", 7).signal
    assert Flag.RECOVERY not in later.flags, "one flag per deficit episode"
    assert later.recovery == 8


def test_recovery_rearms_only_after_a_new_deficit(make_events: Callable) -> None:
    def down_and_back(start: int) -> list[str]:
        return [
            f"{start}:50 A SCORE 3", f"{start}:40 A SCORE 3", f"{start}:30 A SCORE 2",
            f"{start}:20 H SCORE 3", f"{start}:10 H SCORE 3",
        ]  # fmt: skip

    states = each(make_events(*down_and_back(9), "9:05 H SCORE 2", *down_and_back(8)))
    fired = [s.state.cursor for s in states if Flag.RECOVERY in s.signal.flags]
    assert fired == [5, 11]
    never_level = each(make_events(*down_and_back(9), "9:05 A SCORE 3", "9:01 H SCORE 3"))
    fired = [s.state.cursor for s in never_level if Flag.RECOVERY in s.signal.flags]
    assert fired == [5]


def test_excitement_flag_rearms_below_fifty(service) -> None:
    projection = service.project("syn-1", "demo1", 410)
    armed, fired = True, []
    for mark in projection.marks:
        if armed and mark.excitement >= EXCITE_HIGH:
            fired.append(mark.seq)
            armed = False
        elif mark.excitement < 50:
            armed = True
    counts = dict(projection.flag_counts)
    assert counts["EXCITEMENT"] == len(fired)


def test_displayed_highlights_are_debounced_and_keep_the_first(make_events: Callable) -> None:
    rows = ["9:00 H SCORE 2"]
    for second in (50, 40, 30, 20, 10):
        side = "A" if second in (50, 30, 10) else "H"
        rows.append(f"8:{second} {side} SCORE 3")
    projection = fold(make_events(*rows))
    assert projection.state.changes == 5
    assert dict(projection.flag_counts)["LEAD_CHANGE"] == 5, "raw flags are all counted"
    assert [s.seq for s in projection.highlights] == [2], "shown at most once per 45 seconds"
    later = fold(make_events(*rows, "8:05 H SCORE 3"))
    assert [s.seq for s in later.highlights] == [2, 7]


def test_quiet_stretch_raises_nothing(make_events: Callable) -> None:
    projection = fold(make_events("9:30 H MISS", "9:28 A REBOUND", "9:00 A TURNOVER"))
    assert projection.signal.flags == ()
    assert projection.highlights == ()
    assert projection.signal.explanation == "No scoring in the first 1:00"
    assert projection.signal.excitement == 35


def test_explanations_use_words_and_direction(make_events: Callable) -> None:
    states = each(make_events("9:30 H SCORE 2", "9:00 A SCORE 2", "6:00 A SCORE 1"))
    assert states[0].signal.explanation == "Home by 2 over the first 0:30"
    assert states[1].signal.explanation == "Level scoring over the first 1:00"
    assert states[2].signal.explanation == "A new lead"
