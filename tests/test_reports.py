"""The final-only report and its evidence."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from gameday import replay
from gameday.domain import Side
from gameday.replay import ScoreMark
from gameday.reports import ReportLockedError, select_highlights, summarize


def test_reports_match_the_oracle(demo_bundle, variant_bundle, open_service, expected) -> None:
    for bundle, version, section in (
        (demo_bundle, "demo1", "games"), (variant_bundle, "var1", "variants"),
    ):  # fmt: skip
        service = open_service(bundle)
        for game_id, wanted in expected[section].items():
            report = service.report(service.project(game_id, version, wanted["events"])).report
            assert [report.h, report.a] == wanted["final"], game_id
            assert [list(p) for p in report.periods] == wanted["periods"], game_id
            assert report.changes == wanted["changes"], game_id
            assert report.ties == wanted["ties"], game_id
            run = report.longest_run
            assert [run.side, run.points, run.from_seq, run.to_seq] == wanted["longest_run"]
            if "highlights" in wanted:
                assert [m.seq for m in report.highlights] == wanted["highlights"]


def test_documented_example_facts(service) -> None:
    report = service.report(service.project("syn-1", "demo1", 410)).report
    assert report.fact_seqs == (214, 226, 409, 410)
    assert (report.winner, report.margin, report.overtimes) == (Side.H, 4, 0)


@pytest.mark.parametrize("cursor", [0, 1, 18, 226, 409])
def test_report_is_locked_before_the_final(service, cursor: int) -> None:
    with pytest.raises(ReportLockedError, match="Continue the replay"):
        service.report(service.project("syn-1", "demo1", cursor))
    with pytest.raises(ReportLockedError):
        summarize(service.project("syn-1", "demo1", cursor))


def test_invalid_replays_have_no_report(service) -> None:
    broken = replay.finish_stream(service.project("syn-1", "demo1", 409))
    with pytest.raises(ReportLockedError):
        service.report(broken)


def test_recovery_comeback_and_closest_moments(variant_bundle, open_service) -> None:
    service = open_service(variant_bundle)
    report = service.report(service.project("var-comeback", "var1", 13)).report
    assert report.comeback == 8, "the winner trailed 0-8"
    assert (report.recovery_h, report.recovery_a) == (8, 1)
    assert report.last_tied is None
    assert abs(report.closest.h - report.closest.a) == 1
    assert report.closest.seq == 11, "the latest of the one-point margins"
    steady = service.report(service.project("var-no-question", "var1", 11)).report
    assert steady.comeback == 0
    assert (steady.last_tied.h, steady.last_tied.a) == (4, 4)


def _mark(seq: int, second: int, value: int) -> ScoreMark:
    return ScoreMark(seq, 1, 0, second * 1000, Side.H, 2, 0, 0, 2, value, False, "")


def test_highlight_selection_spacing_and_ties() -> None:
    marks = [
        _mark(1, 10, 80), _mark(2, 69, 90), _mark(3, 70, 80), _mark(4, 129, 85), _mark(5, 400, 60),
    ]  # fmt: skip
    # 90 at 69 s first; 85 at 129 s is exactly 60 s away; both 80s are too close to 69 s.
    assert [m.seq for m in select_highlights(marks)] == [2, 4, 5]
    tied = [_mark(1, 0, 70), _mark(2, 200, 70), _mark(3, 400, 70), _mark(4, 600, 70)]
    assert [m.seq for m in select_highlights(tied)] == [1, 2, 3]
    assert select_highlights([]) == ()


def test_most_active_period_reports_its_sample(service, make_events: Callable) -> None:
    projection = service.project("syn-2", "demo1", 451)
    active = service.report(projection).report.active
    values = [m.excitement for m in projection.marks if m.period == active.period]
    assert active.rows == len(values)
    assert active.mean == pytest.approx(sum(values) / len(values))
    means = {
        p: sum(m.excitement for m in projection.marks if m.period == p)
        / sum(1 for m in projection.marks if m.period == p)
        for p in range(1, 6)
    }
    assert active.period == max(means, key=lambda p: means[p])
