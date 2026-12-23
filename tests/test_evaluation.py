"""The independent scan, the season evaluation and the benchmark, on fictional data.

The scan's own expectations are written by hand here or come from ``expected.json``. Negative
controls change the source on purpose: a check that cannot fail would prove nothing.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
from conftest import Offline

from gameday import evaluate
from gameday.config import REPO_ROOT
from gameday.evaluate import historical_report, reference_form, reference_scan

SNAPSHOT = "season.sqlite"


def rows(*lines: str) -> pd.DataFrame:
    """``"1 5:00 2 0"`` is one row: period, clock, running home score, running away score."""
    records = []
    for order, line in enumerate(lines, start=1):
        period, clock, home, away = line.split()
        records.append((1, order * 10, order, int(period), clock, int(home), int(away)))
    return pd.DataFrame(records, columns=list(evaluate.SCAN_COLUMNS))


# --------------------------------------------------------------------------------------------
# The scan itself
# --------------------------------------------------------------------------------------------


def test_scan_reads_only_changes_of_the_running_score() -> None:
    scan = reference_scan(
        rows("1 9:00 0 0", "1 8:00 2 0", "1 7:00 2 0", "1 6:00 2 3", "2 9:00 4 3", "2 8:00 5 3")
    )
    assert [(s.key, s.side, s.points) for s in scan.scores] == [
        ("20", "H", 2), ("40", "A", 3), ("50", "H", 2), ("60", "H", 1),
    ]  # fmt: skip
    assert scan.periods == ((2, 3), (3, 0))
    assert scan.final == (5, 3)
    assert scan.winner == "H"
    assert scan.lead_changes() == 2
    assert scan.longest_run() == ("A", 3)  # Harbor also reaches three, but later
    assert scan.deepest_deficit("H") == 1
    assert scan.deepest_deficit("A") == 2
    assert scan.problem is None


def test_scan_answers_the_next_question_inside_the_period_only() -> None:
    scan = reference_scan(
        rows("1 5:00 2 0", "1 5:00 2 1", "1 4:00 2 1", "1 0:01 2 1", "2 9:00 4 1", "3 9:00 4 1")
    )
    assert scan.next_points("10") == ("A", "20")
    assert scan.next_points("20") == ("N", None)
    assert scan.next_points("40") == ("N", None)
    assert scan.periods == ((2, 1), (2, 0), (0, 0))


def test_a_tie_between_two_leads_by_one_side_is_not_a_lead_change() -> None:
    scan = reference_scan(
        rows("1 9:00 2 0", "1 8:00 2 2", "1 7:00 4 2", "1 6:00 4 4", "1 5:00 4 6")
    )
    assert scan.lead_changes() == 1


@pytest.mark.parametrize(
    "lines",
    [
        ("1 9:00 2 0", "1 8:00 1 0"),
        ("1 9:00 2 0", "1 8:00 4 2"),
    ],
)
def test_scan_reports_a_running_score_that_is_not_a_sequence_of_baskets(
    lines: tuple[str, ...],
) -> None:
    assert "not a sequence of baskets" in str(reference_scan(rows(*lines)).problem)


def test_scan_sorts_by_published_order() -> None:
    frame = rows("1 9:00 2 0", "1 8:00 2 2", "1 7:00 5 2")
    assert reference_scan(frame.iloc[::-1]) == reference_scan(frame)


def test_scan_agrees_with_the_hand_calculated_games(
    espn_files: dict[str, bytes], expected: dict[str, dict[str, dict[str, object]]]
) -> None:
    plays = pd.read_parquet(io.BytesIO(espn_files["plays"]))
    scans = [reference_scan(frame) for _, frame in plays.groupby("game_id")]
    for scan, answer in zip(scans, expected["games"].values(), strict=True):
        side, points, *_ = answer["longest_run"]  # type: ignore[misc]
        assert [list(period) for period in scan.periods] == answer["periods"]
        assert list(scan.final) == answer["final"]
        assert scan.lead_changes() == answer["changes"]
        assert scan.longest_run() == (side, points)
        assert scan.winner == answer["win"]["answer"]  # type: ignore[index]


def test_importing_the_module_loads_no_replay_code() -> None:
    program = (
        "import sys, gameday.evaluate\n"
        "names = ('replay', 'settlement', 'signals', 'picks', 'reports', 'service', 'normalize')\n"
        "loaded = [n for n in names if f'gameday.{n}' in sys.modules]\n"
        "assert not loaded, loaded"
    )
    subprocess.run([sys.executable, "-c", program], cwd=REPO_ROOT, check=True, timeout=60)  # noqa: S603


def test_reference_form_uses_the_last_five_results_known_in_time() -> None:
    def game(number: int, day: int, home: int, away: int, h: int, a: int, hour: int = 19) -> tuple:
        tip = pd.Timestamp(2025, 6, day, hour, tz="America/New_York")
        return (number, 2, "STD", tip, True, home, away, h, a)

    table = pd.DataFrame(
        [
            game(1, 1, 7, 8, 80, 70), game(2, 3, 8, 7, 60, 90), game(3, 5, 7, 9, 70, 75),
            game(4, 7, 9, 7, 81, 82), game(5, 9, 7, 8, 88, 80), game(6, 11, 7, 9, 77, 99),
            game(7, 14, 7, 9, 100, 1), game(8, 15, 7, 8, 100, 1),
        ],
        columns=list(evaluate.SCHEDULE_COLUMNS),
    )  # fmt: skip
    tip = pd.Timestamp(2025, 6, 15, 13, tz="America/New_York")
    # The 14 June game tipped 18 hours earlier and is not certainly known. Game 1 is too old.
    assert reference_form(table, 7, tip) == (5, 3, 90 + 70 + 82 + 88 + 77)
    assert reference_form(table, 5, tip) == (0, 0, 0)


# --------------------------------------------------------------------------------------------
# A season from download to report
# --------------------------------------------------------------------------------------------


@pytest.fixture
def built(fictional_season: Offline) -> Offline:
    code, text = fictional_season.run(
        "build", "--provider", "espn", "--season", "2025", "--locked",
        "--output", str(fictional_season.private / SNAPSHOT),
    )  # fmt: skip
    assert code == 0, text
    assert "2 of 16 in-scope games admitted (16 scheduled)" in text
    return fictional_season


def test_evaluate_counts_from_the_whole_schedule(built: Offline) -> None:
    code, text = built.run("evaluate", "--snapshot", str(built.private / SNAPSHOT))
    assert code == 0, text
    report = json.loads((built.private / "evaluation.json").read_text(encoding="utf-8"))
    assert report["passed"]
    assert report["ingest"]["scheduled_games"] == 16
    assert report["ingest"]["admitted_games"] == {"n": 2, "of": 16, "share": 0.125}
    assert report["ingest"]["games_with_plays"]["n"] == 2
    assert report["reconstruction"]["exact_of_completed"]["of"] == 16
    assert report["reconstruction"]["exact_of_admitted"] == {"n": 2, "of": 2, "share": 1.0}
    assert report["settlement"]["exact"] == {"n": 4, "of": 4, "share": 1.0}
    assert report["settlement"]["by_group"]["NEXT in overtime games"]["n"] == 1
    assert report["settlement"]["next_answers"] == {"A": 1, "H": 1}
    assert report["opportunities"]["next_reasons"] == {"LEAD_CHANGE": 1, "SCORING_UPDATE": 1}
    assert report["opportunities"]["next_from_a_signal"]["share"] == 0.5
    assert report["waiting"]["unchanged"] == {"n": 2, "of": 2, "share": 1.0}
    assert report["claims"]["previews"]["exact"]["of"] == 4
    assert report["situations"]["overtime"]["games"]["n"] == 1
    assert report["rebuild"]["same_content"]
    assert report["manual_review"]["status"].startswith("pending")
    assert report["seed"] == 173
    assert "2 of 16" in text


def _inputs(tool: Offline) -> tuple[Path, pd.DataFrame, dict[str, pd.DataFrame]]:
    raw = {path.name.split("_")[0]: path for path in (tool.private / "raw").rglob("*.parquet")}
    schedule, plays = evaluate.load_reference(raw["wnba"], raw["play"])
    return tool.private / SNAPSHOT, schedule, plays


def _evaluate(tool: Offline, schedule: pd.DataFrame, plays: dict[str, pd.DataFrame]) -> dict:
    report, passed = historical_report(
        tool.private / SNAPSHOT, schedule, plays, seed=173, now=tool.clock.now()
    )
    assert report["passed"] == passed
    return report


def test_a_moved_basket_is_found(built: Offline) -> None:
    """Give one basket to the other team in the running score: scores and settlement disagree."""
    _, schedule, plays = _inputs(built)
    game = next(iter(plays))
    frame = plays[game].sort_values("order_index").reset_index(drop=True)
    scored = frame.index[(frame["home_score"] + frame["away_score"]).diff() > 0]
    first = next(i for i in scored if i > 17)
    points = frame["away_score"][first] - frame["away_score"][first - 1]
    assert points > 0  # Ridge scores the deciding basket of the first question
    frame.loc[first:, "away_score"] -= points
    frame.loc[first:, "home_score"] += points
    report = _evaluate(built, schedule, {**plays, game: frame})
    assert not report["passed"]
    assert report["reconstruction"]["problems"][f"espn-{game}"] == [
        "the scoring plays differ", "the period scores differ",
    ]  # fmt: skip
    problems = report["settlement"]["problems"]
    assert [text for key, text in problems.items() if ".next." in key] == [
        "answered A, the walk says H"
    ]
    assert report["settlement"]["false_settlements"] == len(problems)
    assert "final score" in report["claims"]["problems"][f"espn-{game}"]


def test_a_reordered_basket_is_found(built: Offline) -> None:
    _, schedule, plays = _inputs(built)
    game = next(iter(plays))
    frame = plays[game].sort_values("order_index").reset_index(drop=True)
    decisive = 20  # play 21 settles the first question; pretend play 20 already scored
    frame.loc[decisive - 1, ["home_score", "away_score"]] = frame.loc[
        decisive, ["home_score", "away_score"]
    ]
    report = _evaluate(built, schedule, {**plays, game: frame})
    assert "the deciding play differs" in report["settlement"]["problems"].values()
    assert not report["passed"]


def test_wrong_finals_and_pregame_records_are_found(built: Offline) -> None:
    _, schedule, plays = _inputs(built)
    changed = schedule.copy()
    changed.loc[changed["game_id"].astype(str) == next(iter(plays)), "home_score"] += 1
    report = _evaluate(built, changed, plays)
    assert "the final differs from the schedule" in str(report["reconstruction"]["problems"])
    earlier = schedule.copy()
    earlier.loc[earlier.index[0], ["home_score", "away_score"]] = [40, 41]
    report = _evaluate(built, earlier, plays)
    assert report["claims"]["previews"]["problems"]
    assert not report["passed"]


def test_evaluate_refuses_a_snapshot_from_other_files(built: Offline) -> None:
    sidecar = built.private / "season.json"
    document = json.loads(sidecar.read_text(encoding="utf-8"))
    document["source_sha256"] = ["0" * 64, "1" * 64]
    sidecar.write_text(json.dumps(document), encoding="utf-8")
    code, text = built.run("evaluate", "--snapshot", str(built.private / SNAPSHOT))
    assert code == 4
    assert "built from other files" in text


def test_frozen_games_become_a_worksheet(built: Offline) -> None:
    snapshot = str(built.private / SNAPSHOT)
    code, text = built.run("inspect", "--snapshot", snapshot, "--freeze", "1")
    assert code == 0, text
    assert "78" not in text.split("rank", 1)[1]
    code, text = built.run("inspect", "--snapshot", snapshot, "--freeze", "1")
    assert code == 2
    assert "not replaced after the fact" in text
    assert built.run("evaluate", "--snapshot", snapshot)[0] == 0
    report = json.loads((built.private / "evaluation.json").read_text(encoding="utf-8"))
    sheet = report["manual_review"]["featured"][0]
    assert sheet["periods_home_away"] == [[20, 18], [19, 20], [21, 17], [18, 19]]
    assert sheet["questions"][1]["asked_at"] == "Q1 6:00, 10-8"
    assert sheet["questions"][1]["decided_at"] == "Q1 5:41, 10-10"
    assert sheet["matches_game_book"] is None
    assert sheet["game_id"] not in report["manual_review"]["random_sample"]


def test_history_downloads_only_what_is_missing(
    fictional_season: Offline, season_transport: object
) -> None:
    (fictional_season.private / "sources.lock.json").unlink()
    arguments = ("history", "--provider", "espn", "--start", "2025", "--end", "2025",
                 "--reuse-locked")  # fmt: skip
    code, text = fictional_season.run(*arguments, transport=season_transport)
    assert code == 0, text
    assert "2025: downloaded and locked" in text
    code, text = fictional_season.run(*arguments)
    assert "2025: verified locked files" in text


def test_history_reuses_verified_files(built: Offline) -> None:
    code, text = built.run(
        "history", "--provider", "espn", "--start", "2025", "--end", "2025", "--reuse-locked"
    )
    assert code == 0, text
    assert "2025: verified locked files" in text
    assert (built.private / "history" / "espn-2025.sqlite").is_file()
    assert built.run(
        "history", "--provider", "espn", "--start", "2024", "--end", "2025"
    )[0] == 2  # fmt: skip


def test_serve_local_opens_on_loopback_only(built: Offline) -> None:
    snapshot = built.private / SNAPSHOT
    code, text = built.run("serve-local", "--snapshot", str(snapshot), "--port", "8600")
    assert code == 0, text
    command = built.launched[0]
    assert command[command.index("--server.address") + 1] == "127.0.0.1"
    assert command[-2:] == ["--local-snapshot", str(snapshot)]
    for arguments in (
        ("--snapshot", str(REPO_ROOT / "data" / "demo.sqlite")),
        ("--snapshot", str(snapshot), "--port", "80"),
    ):
        assert built.run("serve-local", *arguments)[0] == 2
    assert built.run(
        "rights", "--provider", "espn", "--use", "research", "--status", "prohibited",
        "--seasons", "2025", "--basis", "Withdrawn for the test", "--reviewer", "Test",
    )[0] == 0  # fmt: skip
    code, text = built.run("serve-local", "--snapshot", str(snapshot))
    assert code == 3
    assert len(built.launched) == 1


@pytest.mark.historical
def test_a_private_season_matches_the_scan(historical_inputs: Path) -> None:
    from datetime import UTC, datetime

    from gameday.providers.archive import ArchivePaths, fetch_locked
    from gameday.store import SnapshotStore

    snapshot = historical_inputs / SNAPSHOT
    if not snapshot.is_file():
        pytest.skip("BLOCKED: build data/private/season.sqlite first")
    season = SnapshotStore(snapshot).list_games()[0].season
    files = {
        outcome.role: outcome.path
        for outcome in fetch_locked(
            "espn", season, mode="offline", paths=ArchivePaths(historical_inputs)
        )
    }
    schedule, plays = evaluate.load_reference(files["schedule"], files["plays"])
    report, passed = historical_report(snapshot, schedule, plays, seed=173, now=datetime.now(UTC))
    assert passed, report["reconstruction"]["problems"] or report["settlement"]["problems"]
    games = report["ingest"]["admitted_games"]["n"]
    assert report["settlement"]["exact"] == {"n": 2 * games, "of": 2 * games, "share": 1.0}


# --------------------------------------------------------------------------------------------
# Benchmark
# --------------------------------------------------------------------------------------------


def test_benchmark_measures_every_route_on_a_real_server(tmp_path: Path) -> None:
    """Runs as its own process, because tests may not open connections themselves."""
    done = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        [sys.executable, "-m", "gameday.cli", "--private-dir", str(tmp_path), "benchmark",
         "--repeats", "5"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=180, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr[-2000:]
    report = json.loads((tmp_path / "benchmark.json").read_text(encoding="utf-8"))
    assert report["mode"] == "synthetic"
    routes = report["http"]["routes"]
    assert {(row["route"], row["clients"]) for row in routes} == {
        (name, clients)
        for name in ("health", "games", "preview", "state", "events", "picks", "report")
        for clients in (1, 5)
    }
    assert {row["samples"] for row in routes} == {5}
    assert sum(row["failures"] for row in routes) == 0
    # 410 and 451 events: 27 and 30 batches, less the short ones at a question and at the end.
    assert report["engine_batch_of_15"]["samples"] % 5 == 0
    assert report["engine_batch_of_15"]["samples"] >= 5 * 50
    assert report["drafts"]["samples"] == 5 * 2 * 3


def test_shares_and_percentiles() -> None:
    assert evaluate._share(1, 3) == {"n": 1, "of": 3, "share": 0.333333}
    assert evaluate._share(0, 0)["note"] == "not evaluable"
    summary = evaluate._percentiles([i / 1000 for i in range(1, 101)])
    assert (summary["p50_ms"], summary["p95_ms"], summary["max_ms"]) == (50.0, 95.0, 100.0)
