"""Clock grammar, ordering, duplicates, markers and the ESPN adapter."""

from __future__ import annotations

import io
import random
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gameday.domain import (
    DomainError,
    Event,
    Kind,
    Side,
    clock_label,
    elapsed_ms,
    number_word,
    period_label,
)
from gameday.normalize import (
    ClockError,
    Marker,
    ProblemCode,
    ordered_events,
    parse_clock,
    with_final,
)
from gameday.providers import Candidate
from gameday.providers.espn import EspnProvider, classify_kind
from gameday.providers.fixture import FixtureProvider

# --------------------------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "period", "millis"),
    [
        ("9:08", 1, 548_000),
        ("0:00.3", 1, 300),
        ("0:3.1", 4, 3_100),
        ("0:0.0", 2, 0),
        ("10:00", 1, 600_000),
        ("5:00", 5, 300_000),
        ("0:45.55", 3, 45_550),
    ],
)
def test_clock_grammar(text: str, period: int, millis: int) -> None:
    assert parse_clock(text, period) == millis


def test_iso_clock_is_a_separate_explicit_grammar() -> None:
    assert parse_clock("PT08M12.00S", 1, iso=True) == 492_000
    assert parse_clock("PT00M03.5S", 4, iso=True) == 3_500
    with pytest.raises(ClockError):
        parse_clock("PT08M12.00S", 1)
    with pytest.raises(ClockError):
        parse_clock("8:12", 1, iso=True)


@pytest.mark.parametrize(
    ("text", "period"),
    [("1:60", 1), ("5:01", 5), ("10:01", 2), ("-0:01", 1), ("soon", 1), ("12", 1), (None, 1)],
)
def test_clock_rejects_impossible_values(text: object, period: int) -> None:
    with pytest.raises(ClockError):
        parse_clock(text, period)


def test_elapsed_time_is_continuous_across_periods() -> None:
    assert elapsed_ms(1, 600_000) == 0
    assert elapsed_ms(1, 0) == elapsed_ms(2, 600_000) == 600_000
    assert elapsed_ms(4, 0) == elapsed_ms(5, 300_000) == 2_400_000
    assert elapsed_ms(5, 0) == elapsed_ms(6, 300_000) == 2_700_000
    with pytest.raises(DomainError):
        elapsed_ms(5, 300_001)


def test_labels() -> None:
    assert [period_label(p) for p in (1, 4, 5, 6)] == ["Q1", "Q4", "OT1", "OT2"]
    assert clock_label(360_000) == "6:00"
    assert clock_label(45_500) == "0:45.5"
    assert clock_label(3_100) == "0:03.1"
    assert number_word(8) == "eight"
    assert number_word(21) == "21"


@pytest.mark.parametrize(
    "values",
    [
        {"points": 4},
        {"points": 0},
        {"side": None},
        {"kind": Kind.MISS},
        {"seq": 0},
        {"left_ms": 600_001},
        {"kind": Kind.END_PERIOD, "points": 0, "side": None},
    ],
)
def test_events_enforce_basketball_invariants(values: dict[str, object]) -> None:
    good = Event("g", 1, "e1", 1, 1_000, Kind.SCORE, Side.H, 2)
    with pytest.raises(DomainError):
        replace(good, **values)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# Ordering
# --------------------------------------------------------------------------------------------


@pytest.fixture
def candidates(fixture_path: Path) -> Callable[[str], list[Candidate]]:
    provider = FixtureProvider(fixture_path, "variants")
    return lambda name: list(provider.plays(f"var-{name}"))


def normalize(rows: list[Candidate]):
    return ordered_events("var", rows, home_id="syn-h", away_id="syn-a")


def test_permuted_input_gives_identical_events(candidates) -> None:
    rows = candidates("neither")
    baseline = normalize(rows)
    assert not baseline.problems
    for seed in range(5):
        shuffled = list(rows)
        random.Random(seed).shuffle(shuffled)  # noqa: S311 - reproducible test order
        assert normalize(shuffled).events == baseline.events


def test_identical_repeats_collapse_once(candidates) -> None:
    game = normalize(candidates("repeated-row"))
    assert not game.problems
    assert game.counts["collapsed_duplicates"] == 1
    assert sum(e.points for e in game.events) == 6


def _codes(rows: list[Candidate]) -> set[ProblemCode]:
    return {problem.code for problem in normalize(rows).problems}


def test_conflicting_repeat_is_refused(candidates) -> None:
    rows = candidates("neither")
    rows.append(replace(rows[1], points=3))
    assert ProblemCode.CONFLICTING_DUPLICATE in _codes(rows)


@pytest.mark.parametrize(
    ("index", "changes", "code"),
    [
        (1, {"provider_order": 1}, ProblemCode.ORDER_DUPLICATE),
        (6, {"provider_order": 99}, ProblemCode.ORDER_GAP),
        (3, {"clock_text": "7:59"}, ProblemCode.CLOCK_REVERSAL),
        (3, {"clock_text": "4.0"}, ProblemCode.BAD_CLOCK),
        (3, {"clock_text": "11:00"}, ProblemCode.BAD_CLOCK),
        (1, {"team_id": "syn-x"}, ProblemCode.UNMAPPED_SCORER),
        (1, {"team_id": None}, ProblemCode.UNMAPPED_SCORER),
        (1, {"points": 4}, ProblemCode.BAD_POINTS),
        (1, {"points": 0}, ProblemCode.BAD_POINTS),
        (3, {"points": 2}, ProblemCode.BAD_POINTS),
        (1, {"kind": Kind.SUB}, ProblemCode.KIND_CONFLICT),
        (3, {"kind": Kind.SCORE}, ProblemCode.KIND_CONFLICT),
        (6, {"clock_text": "0:05.0"}, ProblemCode.BAD_MARKER),
        (2, {"home_label": "syn-a"}, ProblemCode.SIDE_LABEL_CONFLICT),
        (3, {"period": 0}, ProblemCode.BAD_PERIOD),
        (6, {"period": 3}, ProblemCode.PERIOD_GAP),
    ],
)
def test_untrustworthy_rows_quarantine_the_game(candidates, index, changes, code) -> None:
    rows = candidates("neither")
    rows[index] = replace(rows[index], **changes)
    game = normalize(rows)
    assert code in {problem.code for problem in game.problems}
    assert game.events == (), "a quarantined game yields no events"


def test_a_missing_row_leaves_an_order_gap(candidates) -> None:
    rows = candidates("neither")
    del rows[3]
    assert _codes(rows) == {ProblemCode.ORDER_GAP}


def test_opposite_side_order_conflict_is_ambiguous_but_same_side_is_not() -> None:
    def row(key: str, order: int, alt: int, clock: str, team: str | None, points: int, kind: Kind):
        return Candidate(
            "var", key, order, alt, 1, clock, kind, kind.value, team, points > 0, points
        )

    same = [
        row("a", 1, 2, "5:00", "syn-h", 2, Kind.SCORE),
        row("b", 2, 1, "5:00", "syn-h", 1, Kind.SCORE),
        row("c", 3, 3, "0:0.0", None, 0, Kind.END_PERIOD),
    ]
    game = normalize(same)
    assert not game.problems
    assert game.counts["same_side_reorders"] == 1
    opposite = [replace(same[0], team_id="syn-a"), *same[1:]]
    assert _codes(opposite) == {ProblemCode.ORDER_AMBIGUOUS}


def test_unknown_kinds_become_other_and_are_counted(candidates) -> None:
    rows = candidates("neither")
    rows[3] = replace(rows[3], kind=None, kind_text="Something new")
    game = normalize(rows)
    assert not game.problems
    assert game.counts["unknown_kinds"] == 1
    assert game.events[3].kind == Kind.OTHER


def test_rows_logged_after_the_buzzer_stay_inside_the_period(candidates) -> None:
    rows = candidates("neither")
    marker = rows[6]
    rows = [r if r.provider_order <= 7 else replace(r, provider_order=r.provider_order + 1)
            for r in rows]  # fmt: skip
    review = replace(
        marker, source_key="review", provider_order=8, kind=Kind.OTHER, kind_text="Review"
    )
    game = normalize([*rows, review])
    assert not game.problems
    assert [e.source_key for e in game.events[6:8]] == ["review", marker.source_key]
    late_score = replace(review, kind=Kind.SCORE, scoring=True, points=2, team_id="syn-h")
    assert ProblemCode.SCORE_AFTER_END in _codes([*rows, late_score])


def test_missing_markers_are_derived_and_labelled(candidates) -> None:
    game = normalize(candidates("no-marker"))
    assert [end.marker for end in game.period_ends] == [
        Marker.RAW, Marker.NEXT_PERIOD, Marker.RAW, Marker.RAW,
    ]  # fmt: skip
    assert game.events[3].source_key == "gd-end-p2"
    truncated = normalize(candidates("bad-truncated"))
    assert truncated.period_ends[-1].marker == Marker.FINAL_STATUS


def test_final_sentinel_needs_a_closed_period(candidates) -> None:
    game = normalize(candidates("neither"))
    events = with_final(game.events)
    assert events[-1].kind == Kind.FINAL
    assert (events[-1].seq, events[-1].left_ms, events[-1].points) == (17, 0, 0)
    assert events[-1].source_key == "gd-final"
    with pytest.raises(DomainError):
        with_final(events)
    with pytest.raises(DomainError):
        with_final(())


def test_empty_and_oversized_games_are_refused(candidates) -> None:
    assert _codes([]) == {ProblemCode.NO_PLAYS}
    row = candidates("neither")[1]
    many = [replace(row, source_key=f"k{i}", provider_order=i) for i in range(1_501)]
    assert _codes(many) == {ProblemCode.TOO_MANY_EVENTS}


# --------------------------------------------------------------------------------------------
# ESPN adapter
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "scoring", "kind"),
    [
        ("Pullup Jump Shot", True, Kind.SCORE),
        ("Driving Finger Roll Layup", False, Kind.MISS),
        ("Dunk Shot", True, Kind.SCORE),
        ("Free Throw - Flagrant 1 of 2", True, Kind.SCORE),
        ("Free Throw - 2 of 2", False, Kind.MISS),
        ("Bad Pass Turnover", False, Kind.TURNOVER),
        ("Offensive Foul Turnover", False, Kind.TURNOVER),
        ("Traveling", False, Kind.TURNOVER),
        ("Personal Take Foul", False, Kind.FOUL),
        ("Double Technical Foul", False, Kind.FOUL),
        ("Flopping Technical", False, Kind.FOUL),
        ("Coach's Challenge (Overturned)", False, Kind.OTHER),
        ("Ref-Initiated Review (Supported)", False, Kind.OTHER),
        ("No Foul", False, Kind.OTHER),
        ("No Turnover", False, Kind.OTHER),
        ("Offensive Rebound", False, Kind.REBOUND),
        ("Substitution", True, Kind.SUB),
        ("Full Timeout", False, Kind.TIMEOUT),
        ("End Period", False, Kind.END_PERIOD),
        ("End Game", False, Kind.FINAL),
        ("Mystery Play", False, None),
    ],
)
def test_espn_vocabulary(text: str, scoring: bool, kind: Kind | None) -> None:
    assert classify_kind(text, scoring) == kind


def _espn_files(tmp_path: Path, *, venues: tuple[int, int] = (1, 2)) -> EspnProvider:
    lines = "[{'value': 3.0} {'value': 0.0} {'value': 0.0} {'value': 0.0}]"
    zero = "[{'value': 1.0} {'value': 0.0} {'value': 0.0} {'value': 0.0}]"
    tip = pa.array([1_750_000_000_000_000] * 2, type=pa.timestamp("us", tz="America/New_York"))
    schedule = pa.table(
        {
            "game_id": pa.array([11, 12], pa.int32()),
            "season": pa.array([2020] * 2, pa.int32()),
            "season_type": pa.array([2] * 2, pa.int32()),
            "type_abbreviation": ["STD", "STD"],
            "home_id": pa.array([5, 5], pa.int32()),
            "away_id": pa.array([6, 6], pa.int32()),
            "home_display_name": ["Harbor"] * 2,
            "away_display_name": ["Ridge"] * 2,
            "home_abbreviation": ["HBR"] * 2,
            "away_abbreviation": ["RDG"] * 2,
            "neutral_site": [False] * 2,
            "time_valid": [True, False],
            "game_date_time": tip,
            "venue_id": pa.array(list(venues), pa.int32()),
            "status_type_completed": [True] * 2,
            "status_type_state": ["post"] * 2,
            "status_type_name": ["STATUS_FINAL"] * 2,
            "home_linescores": [lines] * 2,
            "away_linescores": [zero, "garbled"],
            "home_score": pa.array([3] * 2, pa.int32()),
            "away_score": pa.array([1] * 2, pa.int32()),
        }
    )
    rows = [
        # id, order_index, game_play_number, period, clock, type, scoring, value, team
        (1, 0, 2, 1, "5:00", "Layup Shot", True, 2, 5),
        (2, 1, 1, 1, "5:00", "Free Throw - 1 of 1", True, 0, 5),
        (3, 2, 3, 1, "4:00", "Free Throw - Technical", True, 0, 6),
        (4, 3, 4, 1, "3:00", "Bad Pass\nTurnover", False, 0, 6),
        *((10 + p, 3 + p, 4 + p, p, "0:0.0", "End Period", False, 0, None) for p in range(1, 5)),
        (20, 8, 9, 4, "0:0.0", "End Game", False, 0, None),
    ]
    plays = pa.table(
        {
            "game_id": pa.array([11] * len(rows), pa.int32()),
            "id": pa.array([r[0] for r in rows], pa.int64()),
            "order_index": pa.array([r[1] for r in rows], pa.int64()),
            "game_play_number": pa.array([r[2] for r in rows], pa.int32()),
            "period_number": pa.array([r[3] for r in rows], pa.int32()),
            "clock_display_value": [r[4] for r in rows],
            "type_text": [r[5] for r in rows],
            "scoring_play": [r[6] for r in rows],
            "score_value": pa.array([r[7] for r in rows], pa.int32()),
            "team_id": pa.array([r[8] for r in rows], pa.int32()),
            "home_team_id": pa.array([5] * len(rows), pa.int32()),
            "away_team_id": pa.array([6] * len(rows), pa.int32()),
            "text": ["must never be read"] * len(rows),
        }
    )
    for name, table in (("schedule", schedule), ("plays", plays)):
        buffer = io.BytesIO()
        pq.write_table(table, buffer)
        (tmp_path / f"{name}.parquet").write_bytes(buffer.getvalue())
    return EspnProvider(tmp_path / "schedule.parquet", tmp_path / "plays.parquet", 2020)


def test_espn_adapter_maps_identity_time_and_reference(tmp_path: Path) -> None:
    (meta, reference), (second, unparsed) = _espn_files(tmp_path).games()
    assert (meta.game_id, meta.home_id, meta.away_id) == ("espn-11", "espn-t5", "espn-t6")
    assert meta.tip_utc == "2025-06-15T15:06:40Z"
    assert meta.regular
    assert not meta.neutral
    assert (reference.home_periods, reference.away_periods) == ((3, 0, 0, 0), (1, 0, 0, 0))
    assert reference.completed
    assert second.tip_utc is None, "an unreliable time is not guessed"
    assert unparsed.home_periods == (), "an unverified line is not used"


def test_single_venue_season_is_neutral(tmp_path: Path) -> None:
    assert all(meta.neutral for meta, _ in _espn_files(tmp_path, venues=(9, 9)).games())


def test_espn_free_throw_value_rule_is_applied_and_counted(tmp_path: Path) -> None:
    provider = _espn_files(tmp_path)
    rows = list(provider.plays("espn-11"))
    assert [(r.points, r.points_rule) for r in rows[:3]] == [
        (2, None), (1, "FREE_THROW_VALUE"), (1, "FREE_THROW_VALUE"),
    ]  # fmt: skip
    assert rows[3].kind_text == "Bad Pass Turnover"
    game = ordered_events("espn-11", rows, home_id="espn-t5", away_id="espn-t6")
    assert not game.problems
    assert game.counts["rule_FREE_THROW_VALUE"] == 2
    assert game.counts["same_side_reorders"] == 1
    assert [e.points for e in game.events[:3]] == [2, 1, 1], "the basket precedes its free throw"
    assert provider.play_game_ids() == {"espn-11"}
    assert list(provider.plays("espn-99")) == []


def test_adapter_reads_only_the_allowlisted_columns(tmp_path: Path, monkeypatch) -> None:
    provider = _espn_files(tmp_path)
    requested: list[str] = []
    original = pq.read_table

    def spy(path: Path, columns: list[str]) -> pa.Table:
        requested.extend(columns)
        return original(path, columns=columns)

    monkeypatch.setattr(pq, "read_table", spy)
    list(provider.plays("espn-11"))
    forbidden = {"text", "home_score", "away_score", "score_source", "possession_number"}
    assert requested
    assert forbidden.isdisjoint(requested)
