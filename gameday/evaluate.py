"""Checks that do not take the replay's word for it: scan, evaluation, timings, release gate.

Invariants:
- :func:`reference_scan` shares no code with the replay. It walks the publisher's running score,
  two columns the adapter never reads, and reaches its answers with plain loops. It still uses
  the same publisher, so it checks this program and not the recording itself.
- Importing this module loads no replay, settlement or signal code. The comparison functions
  import them when they run.
- Every share is stored with its numerator and denominator. An empty denominator is reported as
  not evaluable, never as 0% or 100%.
- Reports are private. They hold game ids and timings, and nothing is published from here.
"""

from __future__ import annotations

import json
import os
import platform
import random
import re
import shutil
import socket
import sqlite3
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from http.client import HTTPConnection
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gameday import __version__
from gameday.config import REPO_ROOT

if TYPE_CHECKING:
    import pandas as pd

__all__ = [
    "Check",
    "Scan",
    "ScanScore",
    "benchmark",
    "historical_report",
    "load_reference",
    "openapi_text",
    "publication_files",
    "reference_form",
    "reference_scan",
    "verify_release",
]

SCAN_COLUMNS = (
    "game_id", "id", "order_index", "period_number", "clock_display_value", "home_score",
    "away_score",
)  # fmt: skip
SCHEDULE_COLUMNS = (
    "game_id", "season_type", "type_abbreviation", "game_date_time", "status_type_completed",
    "home_id", "away_id", "home_score", "away_score",
)  # fmt: skip
REVIEW_SAMPLE = 30
WAIT_SECONDS = 10
QUIET_MS = 180_000
LATE_MS = 120_000
COMEBACK_POINTS = 10

Json = dict[str, Any]


# --------------------------------------------------------------------------------------------
# Independent scan
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ScanScore:
    """One increase of the running score, as published."""

    position: int
    key: str
    period: int
    clock: str
    side: str
    points: int
    h: int
    a: int


@dataclass(frozen=True, slots=True)
class Scan:
    """What a plain walk over the running score says about one game."""

    scores: tuple[ScanScore, ...]
    places: Mapping[str, tuple[int, int]]
    periods: tuple[tuple[int, int], ...]
    problem: str | None

    @property
    def final(self) -> tuple[int, int]:
        return (self.scores[-1].h, self.scores[-1].a) if self.scores else (0, 0)

    @property
    def winner(self) -> str | None:
        home, away = self.final
        return "H" if home > away else "A" if away > home else None

    def next_points(self, opening_key: str) -> tuple[str, str | None]:
        """Who scores first after a play, before its period ends, and in which play."""
        position, period = self.places[opening_key]
        for score in self.scores:
            if score.position > position and score.period == period:
                return score.side, score.key
        return "N", None

    def lead_changes(self) -> int:
        ahead, changes = "", 0
        for score in self.scores:
            now = "H" if score.h > score.a else "A" if score.a > score.h else ""
            if now and ahead and now != ahead:
                changes += 1
            ahead = now or ahead
        return changes

    def longest_run(self) -> tuple[str, int]:
        """Side and size of the most unanswered points. The earliest wins a tie."""
        best, side, total = ("", 0), "", 0
        for score in self.scores:
            total = total + score.points if score.side == side else score.points
            side = score.side
            if total > best[1]:
                best = (side, total)
        return best

    def deepest_deficit(self, side: str) -> int:
        sign = 1 if side == "H" else -1
        return max([0, *((s.a - s.h) * sign for s in self.scores)])


def reference_scan(rows: pd.DataFrame) -> Scan:
    """Read one game's rows in published order and note every change of the running score."""
    scores: list[ScanScore] = []
    places: dict[str, tuple[int, int]] = {}
    problem = None
    h = a = 0
    ordered = rows.sort_values("order_index", kind="stable")
    for position, row in enumerate(ordered.itertuples(index=False)):
        key, period = str(row.id), int(row.period_number)
        places[key] = (position, period)
        up_h, up_a = int(row.home_score) - h, int(row.away_score) - a
        if min(up_h, up_a) < 0 or (up_h and up_a):
            problem = problem or f"the running score is not a sequence of baskets at play {key}"
        h, a = int(row.home_score), int(row.away_score)
        if up_h or up_a:
            side, points = ("H", up_h) if up_h else ("A", up_a)
            clock = str(row.clock_display_value)
            scores.append(ScanScore(position, key, period, clock, side, points, h, a))
    last = max((period for _, period in places.values()), default=0)
    periods = tuple(
        tuple(sum(s.points for s in scores if s.period == p and s.side == side) for side in "HA")
        for p in range(1, last + 1)
    )
    return Scan(tuple(scores), places, periods, problem)  # type: ignore[arg-type]


def reference_form(schedule: pd.DataFrame, team: int, tip: pd.Timestamp) -> tuple[int, int, int]:
    """(games, wins, points) over a team's last five results that were known before ``tip``."""
    rows = schedule[
        ((schedule["home_id"] == team) | (schedule["away_id"] == team))
        & schedule["status_type_completed"]
        & (schedule["home_score"] != schedule["away_score"])
        & (schedule["game_date_time"] <= tip - timedelta(hours=36))
        & (schedule["game_date_time"].dt.date < tip.date())
    ]
    recent = rows.sort_values(["game_date_time", "game_id"]).tail(5)
    at_home = recent["home_id"] == team
    scored = recent["home_score"].where(at_home, recent["away_score"])
    allowed = recent["away_score"].where(at_home, recent["home_score"])
    return len(recent), int((scored > allowed).sum()), int(scored.sum())


def load_reference(schedule: Path, plays: Path) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    """Regular-season schedule rows, and each game's play rows, straight from the source files."""
    import pandas as pd

    table = pd.read_parquet(schedule, columns=list(SCHEDULE_COLUMNS))
    regular = table[(table["season_type"] == 2) & (table["type_abbreviation"] == "STD")]
    rows = pd.read_parquet(plays, columns=list(SCAN_COLUMNS))
    return regular, {str(game): frame for game, frame in rows.groupby("game_id")}


# --------------------------------------------------------------------------------------------
# Historical evaluation
# --------------------------------------------------------------------------------------------


def _share(count: int, total: int) -> Json:
    if not total:
        return {"n": count, "of": 0, "share": None, "note": "not evaluable"}
    return {"n": count, "of": total, "share": round(count / total, 6)}


def _percentiles(seconds: Sequence[float]) -> Json:
    """Milliseconds at p50, p95 and the maximum, by nearest rank."""
    ordered = sorted(seconds)

    def rank(share: float) -> float:
        index = max(0, min(len(ordered) - 1, round(share * len(ordered)) - 1))
        return round(ordered[index] * 1000, 3)

    return {
        "samples": len(ordered),
        "mean_ms": round(statistics.fmean(ordered) * 1000, 3),
        "p50_ms": rank(0.50),
        "p95_ms": rank(0.95),
        "max_ms": round(ordered[-1] * 1000, 3),
    }


def _environment() -> Json:
    return {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "system": platform.system(),
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
    }


def _commit() -> str | None:
    git = shutil.which("git")
    if git is None or not (REPO_ROOT / ".git").exists():
        return None
    done = subprocess.run(  # noqa: S603 - fixed program and arguments
        [git, "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    return done.stdout.strip() or None


def _header(kind: str, now: datetime) -> Json:
    from gameday.domain import RULES_VERSION, SCHEMA_VERSION

    return {
        "report": kind,
        "report_v": 1,
        "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "program": __version__,
        "commit": _commit(),
        "rules": RULES_VERSION,
        "schema": SCHEMA_VERSION,
        "environment": _environment(),
    }


def peak_rss_mib() -> float | None:
    """Peak memory of this process, or None where the platform does not report it."""
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


@dataclass
class _GameCheck:
    """One game replayed and compared with the independent walk."""

    game_id: str
    replay: Any
    report: Any
    events: tuple[Any, ...]
    scan: Scan
    schedule_total: tuple[int, int] | None

    def reconstruction_problems(self) -> list[str]:
        """Every way the replayed score differs from the published running score."""
        problems = [self.scan.problem] if self.scan.problem else []
        replayed = [
            (e.source_key, e.period, e.side.value, e.points)
            for e in self.events
            if e.kind.value == "SCORE"
        ]
        if replayed != [(s.key, s.period, s.side, s.points) for s in self.scan.scores]:
            problems.append("the scoring plays differ")
        if self.report.periods != self.scan.periods:
            problems.append("the period scores differ")
        if (self.report.h, self.report.a) != self.schedule_total:
            problems.append("the final differs from the schedule")
        return problems

    def answer_problem(self, pick: Any, resolution: Any) -> str | None:
        """Why one settled question disagrees with the walk, or None when it is exact."""
        if resolution.status.value != "SETTLED":
            return f"{resolution.status.value.lower()} although the walk has an answer"
        decisive = self.events[resolution.settled_cursor - 1]
        if pick.type.value == "WIN":
            expected, exact = self.scan.winner, decisive.kind.value == "FINAL"
        else:
            expected, key = self.scan.next_points(self.events[pick.opened - 1].source_key)
            exact = (
                decisive.source_key == key
                if key is not None
                else decisive.kind.value == "END_PERIOD" and decisive.period == pick.period
            )
        if resolution.answer != expected:
            return f"answered {resolution.answer}, the walk says {expected}"
        return None if exact else "the deciding play differs"

    def claim_problems(self) -> list[str]:
        """Report figures that the walk does not support."""
        claims = {
            "final score": (self.report.h, self.report.a) == self.scan.final,
            "winner": self.report.winner.value == self.scan.winner,
            "overtime periods": self.report.overtimes == max(0, len(self.scan.periods) - 4),
            "lead changes": self.report.changes == self.scan.lead_changes(),
            "longest run": (self.report.longest_run.side.value, self.report.longest_run.points)
            == self.scan.longest_run(),
            "comeback": self.report.comeback == self.scan.deepest_deficit(self.report.winner.value),
        }
        return [name for name, supported in claims.items() if not supported]


CLAIMS_PER_REPORT = 6


def historical_report(
    snapshot: Path,
    schedule: pd.DataFrame,
    plays: Mapping[str, pd.DataFrame],
    *,
    seed: int,
    now: datetime,
    featured: Sequence[str] = (),
    rebuild: Callable[[Path], Any] | None = None,
) -> tuple[Json, bool]:
    """Evaluate every in-scope game of one season. Returns the report and whether gates passed.

    ``plays`` and ``schedule`` come from :func:`load_reference`, ``rebuild`` writes the same
    snapshot again to a given path so that its digest can be compared.
    """
    from gameday.replay import fold, initial
    from gameday.reports import summarize
    from gameday.store import SnapshotStore, sha256_file

    store = SnapshotStore(snapshot)
    info = store.info()
    games = store.list_games()
    totals = {
        str(row.game_id): (int(row.home_score), int(row.away_score))
        for row in schedule.itertuples(index=False)
        if row.status_type_completed
    }
    checks = []
    for game in games:
        events = store.read_range(game.id, 0, 1500)
        projection = fold(initial(info.snapshot, game.id), events)
        raw = game.id.removeprefix("espn-")
        checks.append(
            _GameCheck(
                game.id, projection, summarize(projection), events,
                reference_scan(plays[raw]), totals.get(raw),
            )
        )  # fmt: skip

    failures = {c.game_id: p for c in checks if (p := c.reconstruction_problems())}
    settlement, settled_ok = _settlement(checks)
    claims = {c.game_id: p for c in checks if (p := c.claim_problems())}
    forms, forms_ok = _forms(store, schedule)
    waits = _open_windows(checks, info.snapshot)
    with_plays = sum(str(row.game_id) in plays for row in schedule.itertuples(index=False))
    report = {
        **_header("evaluation", now),
        "seed": seed,
        "snapshot": {
            "name": info.snapshot,
            "provider": info.provider,
            "db_sha256": sha256_file(snapshot),
            "bytes": snapshot.stat().st_size,
            "first_tip": games[0].tip_utc,
            "last_tip": games[-1].tip_utc,
            "seasons": sorted({game.season for game in games}),
        },
        "ingest": {
            "scheduled_games": len(schedule),
            "games_with_plays": _share(with_plays, len(schedule)),
            "completed_games": len(totals),
            "admitted_games": _share(len(games), len(schedule)),
            "events": sum(len(c.events) for c in checks),
            "source_rows": int(sum(len(plays[c.game_id.removeprefix("espn-")]) for c in checks)),
        },
        "reconstruction": {
            "exact_of_completed": _share(len(checks) - len(failures), len(totals)),
            "exact_of_admitted": _share(len(checks) - len(failures), len(checks)),
            "problems": failures,
        },
        "opportunities": _opportunities(checks),
        "settlement": settlement,
        "waiting": waits,
        "situations": _situations(checks),
        "claims": {
            "supported": _share(
                len(checks) * CLAIMS_PER_REPORT - sum(map(len, claims.values())),
                len(checks) * CLAIMS_PER_REPORT,
            ),
            "problems": claims,
            "previews": forms,
        },
        "manual_review": _review_sheet(checks, games, featured, seed),
    }
    if rebuild is not None:
        report["rebuild"] = _timed_rebuild(rebuild, snapshot, report["ingest"]["events"])
    report["peak_rss_mib"] = peak_rss_mib()
    passed = (
        not failures
        and settled_ok
        and not claims
        and forms_ok
        and report["opportunities"]["duplicates"] == 0
        and waits["unchanged"]["n"] == waits["unchanged"]["of"]
        and report.get("rebuild", {}).get("same_content", True)
    )
    report["passed"] = passed
    return report, passed


def _settlement(checks: Sequence[_GameCheck]) -> tuple[Json, bool]:
    problems: dict[str, str] = {}
    tested: Counter[str] = Counter()
    exact: Counter[str] = Counter()
    answers: Counter[str] = Counter()
    voids = false_voids = false_settlements = 0
    for check in checks:
        for pick, resolution in zip(check.replay.picks, check.replay.resolutions, strict=True):
            groups = [pick.type.value, f"opened in period {pick.period}"]
            if pick.type.value == "NEXT":
                close = "within 5" if abs(pick.h - pick.a) <= 5 else "6 or more apart"
                groups.append(f"NEXT, {close}")
                answers[str(resolution.answer)] += 1
            if len(check.scan.periods) > 4:
                groups.append(f"{pick.type.value} in overtime games")
            problem = check.answer_problem(pick, resolution)
            void = resolution.status.value == "VOID"
            voids += void
            if problem is not None:
                problems[pick.id] = problem
                false_voids += void
                false_settlements += not void
            for group in groups:
                tested[group] += 1
                exact[group] += problem is None
    total = tested["WIN"] + tested["NEXT"]
    return {
        "exact": _share(total - len(problems), total),
        "by_group": {g: _share(exact[g], tested[g]) for g in sorted(tested)},
        "next_answers": dict(sorted(answers.items())),
        "voids": _share(voids, total),
        "false_voids": false_voids,
        "false_settlements": false_settlements,
        "problems": problems,
    }, not problems


def _opportunities(checks: Sequence[_GameCheck]) -> Json:
    per_game = Counter(len(c.replay.picks) for c in checks)
    offers = [p for c in checks for p in c.replay.picks]
    reasons = Counter(p.reason_code.value for p in offers if p.type.value == "NEXT")
    keys = Counter((c.game_id, p.type, p.opened) for c in checks for p in c.replay.picks)
    contextual = sum(count for reason, count in reasons.items() if reason != "SCORING_UPDATE")
    return {
        "questions_per_game": {str(k): v for k, v in sorted(per_game.items())},
        "games_with_next": _share(sum(reasons.values()), len(checks)),
        "next_reasons": dict(sorted(reasons.items())),
        "next_from_a_signal": _share(contextual, sum(reasons.values())),
        "duplicates": sum(count - 1 for count in keys.values()),
    }


def _situations(checks: Sequence[_GameCheck]) -> Json:
    """How often each situation occurs, and how often a question was asked inside it."""
    seen: Counter[str] = Counter()
    asked: Counter[str] = Counter()
    for check in checks:
        marks, last = check.replay.marks, len(check.scan.periods)
        nexts = [p for p in check.replay.picks if p.type.value == "NEXT"]

        def late(item: Any) -> bool:
            return item.period >= 4 and item.left_ms <= LATE_MS and abs(item.h - item.a) <= 5

        def quiet(first: Any, second: Any) -> bool:
            return first.period == second.period and first.left_ms - second.left_ms >= QUIET_MS

        found = {
            "level after tip": (check.report.ties > 0, any(p.h == p.a for p in nexts)),
            "overtime": (last > 4, any(p.period > 4 for p in nexts)),
            "comeback of 10 or more": (
                check.report.comeback >= COMEBACK_POINTS,
                any(p.reason_code.value == "RECOVERY" for p in nexts),
            ),
            "within 5 in the last two minutes": (any(map(late, marks)), any(map(late, nexts))),
            "three minutes without points": (
                any(quiet(x, y) for x, y in pairwise(marks)),
                False,
            ),
        }
        for name, (occurred, inside) in found.items():
            seen[name] += occurred
            asked[name] += inside
    return {
        name: {"games": _share(seen[name], len(checks)), "games_asked_inside_it": asked[name]}
        for name in seen
    }


def _open_windows(checks: Sequence[_GameCheck], snapshot: str) -> Json:
    """Play each game to its first question, then leave it alone for ten seconds."""
    from gameday import replay

    tested = unchanged = 0
    for check in checks:
        now = 0.0

        def following(_game: str, after: int, events: tuple[Any, ...] = check.events) -> Any:
            return events[after] if after < len(events) else None

        session = replay.new_session(
            snapshot, check.game_id, epoch=1, speed=replay.Speed.EXPRESS, now=now
        )
        session = replay.start(session, None, now)
        while session.mode == replay.Mode.RUNNING:
            now += replay.TICK_SECONDS
            session = replay.tick(session, following, now)
        if session.mode != replay.Mode.AWAITING:
            continue
        tested += 1
        waiting = session
        for _ in range(int(WAIT_SECONDS / replay.TICK_SECONDS)):
            now += replay.TICK_SECONDS
            waiting = replay.tick(waiting, following, now)
        unchanged += waiting is session
    return {"seconds": WAIT_SECONDS, "unchanged": _share(unchanged, tested)}


def _forms(store: Any, schedule: pd.DataFrame) -> tuple[Json, bool]:
    """Recompute each pregame record from the schedule file with pandas."""
    by_id = {str(row.game_id): row for row in schedule.itertuples(index=False)}
    problems, total = [], 0
    for game in store.list_games():
        row = by_id[game.id.removeprefix("espn-")]
        preview = store.get_preview(game.id)[1]
        for form, team in ((preview.home, row.home_id), (preview.away, row.away_id)):
            total += 1
            expected = reference_form(schedule, team, row.game_date_time)
            if (form.n, form.wins, form.points_for) != expected:
                problems.append(f"{game.id} {team}")
    return {"exact": _share(total - len(problems), total), "problems": problems}, not problems


def _review_sheet(
    checks: Sequence[_GameCheck], games: Sequence[Any], featured: Sequence[str], seed: int
) -> Json:
    """What a person still has to compare with official game books, chosen without results."""
    by_id = {check.game_id: check for check in checks}
    pool = sorted(set(by_id) - set(featured))
    sample = random.Random(seed).sample(pool, min(REVIEW_SAMPLE, len(pool)))  # noqa: S311
    names = {game.id: f"{game.away.name} at {game.home.name}, {game.tip_utc}" for game in games}
    stress = {
        "overtime": [c.game_id for c in checks if len(c.scan.periods) > 4],
        "both teams score at one clock": [
            c.game_id
            for c in checks
            if any(
                (x.period, x.clock) == (y.period, y.clock) and x.side != y.side
                for x, y in pairwise(c.scan.scores)
            )
        ],
    }
    return {
        "status": "pending: compare with official game books by hand",
        "featured": [_worksheet(by_id[g], names[g]) for g in featured if g in by_id],
        "random_sample": {g: names[g] for g in sorted(sample)},
        "stress_set": stress,
    }


def _worksheet(check: _GameCheck, name: str) -> Json:
    from gameday.domain import clock_label, period_label

    questions = []
    for pick, resolution in zip(check.replay.picks, check.replay.resolutions, strict=True):
        decisive = check.events[resolution.settled_cursor - 1]
        questions.append(
            {
                "question": pick.question,
                "asked_at": f"{period_label(pick.period)} {clock_label(pick.left_ms)}, "
                f"{pick.h}-{pick.a}",
                "answer": resolution.answer,
                "decided_at": f"{period_label(decisive.period)} {clock_label(decisive.left_ms)}, "
                f"{resolution.h}-{resolution.a}",
                "source_play": decisive.source_key,
            }
        )
    return {
        "game_id": check.game_id,
        "game": name,
        "periods_home_away": [list(period) for period in check.report.periods],
        "questions": questions,
        "reviewer": None,
        "reviewed_on": None,
        "matches_game_book": None,
    }


def _timed_rebuild(rebuild: Callable[[Path], Any], snapshot: Path, events: int) -> Json:
    from gameday.store import logical_digest

    with tempfile.TemporaryDirectory(dir=snapshot.parent, prefix=".rebuild-") as folder:
        started = time.perf_counter()
        rebuild(Path(folder) / snapshot.name)
        seconds = time.perf_counter() - started
        same = logical_digest(Path(folder) / snapshot.name) == logical_digest(snapshot)
    return {
        "seconds": round(seconds, 2),
        "events_per_second": round(events / seconds),
        "same_content": same,
        "note": "from cached source files; download time is not measured here",
    }


# --------------------------------------------------------------------------------------------
# Benchmark
# --------------------------------------------------------------------------------------------

ENGINE_LIMIT_MS = 100.0
API_LIMIT_MS = 300.0
CONTENT_LIMIT_MS = 100.0
WARMUPS = 10
CLIENTS = (1, 5)


def _timed(action: Callable[[], object]) -> float:
    started = time.perf_counter()
    action()
    return time.perf_counter() - started


def benchmark(bundle: Path, *, repeats: int, now: datetime) -> tuple[Json, bool]:
    """Time the engine, the drafts and the HTTP API on one bundle. Returns (report, passed)."""
    from gameday import content
    from gameday.build import descriptor_path
    from gameday.service import Service
    from gameday.store import open_bundle, read_descriptor

    descriptor = read_descriptor(descriptor_path(bundle))
    channel = "local" if "local" in descriptor.allowed_channels else "display"

    def opened() -> Service:
        return Service(
            *open_bundle(
                bundle, descriptor_path(bundle), mode=descriptor.mode, channel=channel,
                today=now.date(),
            )
        )  # fmt: skip

    startup = _percentiles(
        [_timed(lambda: opened().catalog(descriptor.snapshot)) for _ in range(5)]
    )
    service = opened()
    games = [game.id for game in service.catalog(descriptor.snapshot, 0, 5).items]
    batches: list[float] = []
    for _ in range(repeats):
        for game in games:
            batches.extend(_replay_batches(service, game))
    finals = {game: _last_cursor(service, game) for game in games}
    folds = [
        _timed(lambda g=game: service.project(g, descriptor.snapshot, finals[g]))
        for _ in range(repeats)
        for game in games
    ]
    drafts: list[float] = []
    for game in games:
        row = service.game(game, descriptor.snapshot)
        projection = service.project(game, descriptor.snapshot, finals[game])
        view = service.get_preview(game, descriptor.snapshot)
        report = service.report(projection).report
        home, away = row.home.name, row.away.name
        for _ in range(repeats):
            drafts.append(_timed(lambda r=report, h=home, a=away: content.render_recap(r, h, a)))
            drafts.append(
                _timed(lambda v=view, h=home, a=away: content.render_preview(v.story, h, a))
            )
            drafts.append(
                _timed(lambda p=projection, h=home, a=away: content.render_pick(p.picks[-1], h, a))
            )
    engine, drafting = _percentiles(batches), _percentiles(drafts)
    http = _http_benchmark(bundle, service, games[0], finals[games[0]], repeats)
    report = {
        **_header("benchmark", now),
        "snapshot": descriptor.snapshot,
        "mode": descriptor.mode,
        "games": len(games),
        "repeats": repeats,
        "open_and_verify": startup,
        "engine_batch_of_15": {**engine, "limit_p95_ms": ENGINE_LIMIT_MS},
        "project_whole_game": _percentiles(folds),
        "drafts": {**drafting, "limit_mean_ms": CONTENT_LIMIT_MS},
        "http": http,
        "peak_rss_mib": peak_rss_mib(),
    }
    slowest = max((row["p95_ms"] for row in http.get("routes", [])), default=0.0)
    failed = sum(row["failures"] for row in http.get("routes", []))
    passed = (
        engine["p95_ms"] < ENGINE_LIMIT_MS
        and drafting["mean_ms"] < CONTENT_LIMIT_MS
        and slowest < API_LIMIT_MS
        and not failed
    )
    report["passed"] = passed
    return report, passed


def _last_cursor(service: Any, game: str) -> int:
    cursor = 0
    while service.next_event(game, cursor) is not None:
        cursor += 1
    return cursor


def _replay_batches(service: Any, game: str) -> Iterator[float]:
    """Seconds for each full batch of 15 events, including its storage reads."""
    from gameday import replay

    session = replay.start(
        replay.new_session(service.snapshot, game, epoch=1, speed=replay.Speed.EXPRESS), None, 0.0
    )
    while session.mode not in (replay.Mode.DONE, replay.Mode.INVALID):
        question = session.open_question
        if question is not None:
            session = replay.answer(
                session, question.id, "N", epoch=1, cursor=session.cursor, now=0.0
            )
        before = session.cursor
        started = time.perf_counter()
        session = service.next_batch(session, epoch=1, cursor=before, budget=15, now=0.0)
        seconds = time.perf_counter() - started
        if session.cursor - before == 15:
            yield seconds


@contextmanager
def _api_process() -> Iterator[tuple[int, int]]:
    """A real server on a free loopback port. Yields (port, process id)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {k: v for k, v in os.environ.items() if k != "PORT"}
    process = subprocess.Popen(  # noqa: S603 - fixed program and arguments
        [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port",
         str(port), "--log-level", "warning"],
        cwd=REPO_ROOT, env={**environment, "GAMEDAY_LOG_LEVEL": "WARNING"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("the API process stopped during startup")
            try:
                if _request(HTTPConnection("127.0.0.1", port, timeout=5), "/v1/health"):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("the API process did not become ready")
        yield port, process.pid
    finally:
        process.terminate()
        process.wait(timeout=10)


def _request(connection: HTTPConnection, path: str) -> bool:
    connection.request("GET", path)
    response = connection.getresponse()
    response.read()
    return response.status == 200


def _http_benchmark(bundle: Path, service: Any, game: str, last: int, repeats: int) -> Json:
    """100 measured requests per route after 10 warm-ups, with one and with five clients."""
    from importlib.util import find_spec

    if bundle.resolve() != REPO_ROOT / "data" / "demo.sqlite":
        return {"note": "not measured: the API serves only the preset bundle"}
    if find_spec("fastapi") is None or find_spec("uvicorn") is None:
        return {"note": "not measured: install the api extra"}
    version = service.snapshot
    root = f"/v1/games/{game}"
    paths = {
        "health": "/v1/health",
        "games": "/v1/games",
        "preview": f"{root}/preview?v={version}",
        "state": f"{root}/state?v={version}&at={last}",
        "events": f"{root}/events?v={version}&at={last}&limit=100",
        "picks": f"{root}/picks?v={version}&at={last}",
        "report": f"{root}/report?v={version}&at={last}",
    }
    routes = []
    with _api_process() as (port, pid):

        def client(path: str, count: int) -> tuple[list[float], int]:
            connection = HTTPConnection("127.0.0.1", port, timeout=30)
            seconds, failures = [], 0
            for _ in range(count):
                started = time.perf_counter()
                failures += not _request(connection, path)
                seconds.append(time.perf_counter() - started)
            connection.close()
            return seconds, failures

        for clients in CLIENTS:
            for name, path in paths.items():
                client(path, WARMUPS)
                with ThreadPoolExecutor(clients) as pool:
                    share = -(-repeats // clients)
                    parts = list(pool.map(lambda _, p=path, n=share: client(p, n), range(clients)))
                routes.append(
                    {
                        "route": name,
                        "clients": clients,
                        **_percentiles([s for seconds, _ in parts for s in seconds]),
                        "failures": sum(failures for _, failures in parts),
                    }
                )
        memory = _rss_mib(pid)
    return {"limit_p95_ms": API_LIMIT_MS, "routes": routes, "server_rss_mib": memory}


def _rss_mib(pid: int) -> float | None:
    """Current memory of another process, on Linux and macOS."""
    program = shutil.which("ps")
    if program is None:
        return None
    done = subprocess.run(  # noqa: S603 - fixed program, integer argument
        [program, "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    text = done.stdout.strip()
    return round(int(text) / 1024, 1) if text.isdigit() else None


# --------------------------------------------------------------------------------------------
# Release gate
# --------------------------------------------------------------------------------------------

NOTICE = (
    "GameDay is an independent demonstration. Historical replays use recorded events. Simulated "
    "examples are labeled. No affiliation with or endorsement by any league, team or platform is "
    "implied. Points have no financial value."
)
SYNTHETIC_LABEL = "Synthetic example · no historical result"
NO_LICENCE = "No licence has been chosen yet"
REQUIRED_FILES = (
    "README.md", "app.py", "api/main.py", "data/demo.json", "data/demo.sqlite", "pyproject.toml",
    "uv.lock", ".python-version", ".streamlit/config.toml", "docs/data.md", "docs/openapi.json",
    "deploy/api-requirements.txt",
)  # fmt: skip
MAX_FILE_BYTES = 5 * 1024 * 1024
_SKIPPED_FOLDERS = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".idea", ".vscode",
}  # fmt: skip
_FORBIDDEN_NAMES = re.compile(
    r"(?i)(?:^|/)(?:blueprint.*|project_state.*|.*handoff.*|\.env|\.ds_store|sources\.lock\.json|"
    r"rights\.json|approved\.json|featured\.json|denylist\.txt|secrets\.toml)$"
    r"|\.(?:parquet|feather|pkl|pickle|joblib|log|sqlite-journal|sqlite-wal|zip)$"
    r"|(?:^|/)data/private/"
)
_SENSITIVE = {
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "access token": re.compile(
        r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{40,}|AKIA[0-9A-Z]{16}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[\w-]{35}|sk-[A-Za-z0-9_-]{24,})"
    ),
    "personal folder": re.compile(r"/(?:Users|home)/[A-Za-z][\w.-]*/"),
    "email address": re.compile(r"\b[\w.+-]+@(?!example\.)[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"),
}
_PNG_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"sRGB", b"gAMA", b"cHRM", b"pHYs"}


@dataclass(frozen=True, slots=True)
class Check:
    """One release condition. ``detail`` explains a failure or adds a note."""

    name: str
    ok: bool
    detail: str = ""


def publication_files(root: Path) -> list[str]:
    """Files Git would publish, or every ordinary file when this is not a Git checkout."""
    git = shutil.which("git")
    if git is not None and (root / ".git").exists():
        done = subprocess.run(  # noqa: S603 - fixed program and arguments
            [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, text=True, check=True,
        )  # fmt: skip
        return sorted(name for name in done.stdout.split("\0") if name and (root / name).is_file())
    found = []
    for folder, folders, names in os.walk(root):
        here = Path(folder).relative_to(root)
        folders[:] = [
            d for d in folders if d not in _SKIPPED_FOLDERS and (here / d) != Path("data/private")
        ]
        found += [(here / name).as_posix() for name in names if name != ".DS_Store"]
    return sorted(found)


def verify_release(
    root: Path, bundle: Path, *, today: date, denylist: Iterable[str] = ()
) -> list[Check]:
    """Every condition that must hold before this checkout is published."""
    files = publication_files(root)
    checks = [*_bundle_checks(root, bundle, today), *_file_checks(root, files, denylist)]
    checks += [_text_check(root), _licence_check(root), _media_check(root, files)]
    checks += [_requirements_check(root), _contract_check(root)]
    return checks


def _bundle_checks(root: Path, bundle: Path, today: date) -> list[Check]:
    from gameday.build import (
        MAX_PUBLIC_BYTES,
        MAX_PUBLIC_GAMES,
        PUBLIC_CHANNELS,
        descriptor_path,
    )
    from gameday.domain import MAX_EVENTS, Phase, PickStatus
    from gameday.service import Service
    from gameday.store import SnapshotError, logical_digest, open_bundle, read_descriptor

    try:
        descriptor = read_descriptor(descriptor_path(bundle))
        for channel in PUBLIC_CHANNELS:
            store, _ = open_bundle(
                bundle, descriptor_path(bundle), mode=descriptor.mode, channel=channel, today=today
            )
    except SnapshotError as exc:
        return [Check("bundle opens for every public use", False, str(exc))]
    checks = [Check("bundle opens for every public use", True, f"{descriptor.mode} mode")]
    checks.append(Check("content digest", logical_digest(bundle) == descriptor.logical_sha256))
    size, count = bundle.stat().st_size, len(descriptor.games)
    checks.append(
        Check(
            "size limits",
            size <= MAX_PUBLIC_BYTES and count <= MAX_PUBLIC_GAMES,
            f"{size:,} bytes, {count} games",
        )
    )
    if descriptor.mode == "historical":
        dated = descriptor.expires_on is not None and "local" not in descriptor.allowed_channels
        checks.append(Check("historical approval has an end date", dated))
    unfinished = []
    service = Service(store, descriptor)
    for game in descriptor.games:
        events = store.read_range(game, 0, MAX_EVENTS)
        projection = service.project(game, descriptor.snapshot, len(events))
        settled = all(r.status == PickStatus.SETTLED for r in projection.resolutions)
        neutral = all(e.player is None and e.observed_utc is None for e in events)
        if projection.state.phase != Phase.FINAL or not settled or not neutral:
            unfinished.append(game)
    checks.append(Check("every game replays to a settled final", not unfinished, _some(unfinished)))
    if descriptor.mode == "synthetic":
        checks.append(_reproducible(root, descriptor))
    return checks


def _reproducible(root: Path, descriptor: Any) -> Check:
    """Fictional games must come from the reviewed fixture, not from an edited database."""
    from gameday.build import build_snapshot
    from gameday.providers.fixture import FixtureProvider

    name = "fictional games rebuild to the same content"
    source = root / "tests" / "fixtures" / "games.json"
    if not source.is_file():
        return Check(name, False, "tests/fixtures/games.json is missing")
    with tempfile.TemporaryDirectory() as folder:
        summary = build_snapshot(
            FixtureProvider(source), Path(folder) / "demo.sqlite", snapshot=descriptor.snapshot,
            attribution=descriptor.attribution, display_mode="synthetic",
            channels=descriptor.allowed_channels,
        )  # fmt: skip
    return Check(name, summary.logical_sha256 == descriptor.logical_sha256)


def _some(items: Sequence[str]) -> str:
    return ", ".join(items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")


def _file_checks(root: Path, files: Sequence[str], denylist: Iterable[str]) -> list[Check]:
    missing = [name for name in REQUIRED_FILES if name not in files]
    private = [name for name in files if _FORBIDDEN_NAMES.search(name)]
    databases = [n for n in files if n.endswith(".sqlite") and n != "data/demo.sqlite"]
    large = [name for name in files if (root / name).stat().st_size > MAX_FILE_BYTES]
    competing = [
        name for name in files if name in ("requirements.txt", "environment.yml", "Pipfile")
    ]
    words = [word.strip().casefold() for word in denylist if word.strip()]
    sensitive, named = [], []
    for name in files:
        data = (root / name).read_bytes()
        text = data.decode("utf-8", errors="ignore")
        lowered = text.casefold()
        if name != "uv.lock" and b"\0" not in data[:1024]:
            sensitive += [
                f"{name}: {kind}" for kind, rule in _SENSITIVE.items() if rule.search(text)
            ]
        named += [name for word in words if word in lowered or word in name.casefold()]
    return [
        Check("required files", not missing, _some(missing)),
        Check("no private files", not (private or databases), _some([*private, *databases])),
        Check("no file above 5 MiB", not large, _some(large)),
        Check("one dependency definition for the host", not competing, _some(competing)),
        Check("no secrets or personal details", not sensitive, _some(sensitive)),
        Check(
            "private word list",
            not named,
            _some(sorted(set(named))) if named else f"{len(words)} words checked",
        ),
    ]


def _text_check(root: Path) -> Check:
    readme = root / "README.md"
    text = " ".join(readme.read_text(encoding="utf-8").split()) if readme.is_file() else ""
    absent = [name for name, needed in (("notice", NOTICE), ("label", SYNTHETIC_LABEL))
              if needed not in text]  # fmt: skip
    return Check("README carries the notice and the data label", not absent, _some(absent))


def _licence_check(root: Path) -> Check:
    name = "licence is stated"
    path = root / "LICENSE"
    readme = (
        (root / "README.md").read_text(encoding="utf-8") if (root / "README.md").is_file() else ""
    )
    if not path.is_file():
        stated = NO_LICENCE in readme
        return Check(name, stated, "no LICENSE file; the README says so" if stated else "unclear")
    text = path.read_text(encoding="utf-8")
    template = re.search(r"\[(?:year|fullname)\]|<(?:year|name)", text) is not None
    contradicted = NO_LICENCE in readme
    problem = "unfilled template" if template else "the README still says none is chosen"
    return Check(name, not (template or contradicted), problem if template or contradicted else "")


def _media_check(root: Path, files: Sequence[str]) -> Check:
    """Screenshots must be plain pixels: no text, location or camera blocks."""
    problems = []
    for name in files:
        if name.lower().endswith((".jpg", ".jpeg", ".gif", ".mp4", ".mov", ".webp")):
            problems.append(f"{name}: review this format by hand")
        elif name.lower().endswith(".png"):
            extra = sorted(set(_png_chunks((root / name).read_bytes())) - _PNG_CHUNKS)
            problems += [f"{name}: {chunk.decode('latin-1')}" for chunk in extra]
    return Check("images carry no metadata", not problems, _some(problems))


def _png_chunks(data: bytes) -> Iterator[bytes]:
    position = 8
    while position + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[position : position + 8])
        yield kind
        position += 12 + length


def _requirements_check(root: Path) -> Check:
    """The container must install the versions that the lock file resolved."""
    import tomllib

    name = "container requirements match the lock"
    exported, lock = root / "deploy" / "api-requirements.txt", root / "uv.lock"
    if not exported.is_file() or not lock.is_file():
        return Check(name, False, "missing file")
    locked = {
        package["name"]: package["version"]
        for package in tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    }
    text = exported.read_text(encoding="utf-8")
    pins = dict(re.findall(r"^([a-z0-9][\w.-]*)==([^\s;\\]+)", text, flags=re.MULTILINE))
    wrong = [pin for pin, version in pins.items() if locked.get(pin) != version]
    wrong += [p for p in ("fastapi", "pydantic", "uvicorn") if p not in pins]
    hashed = text.count("--hash=sha256:") >= len(pins)
    return Check(name, not wrong and hashed, _some(wrong) if wrong else f"{len(pins)} packages")


def _contract_check(root: Path) -> Check:
    from importlib.util import find_spec

    name = "docs/openapi.json matches the API"
    path = root / "docs" / "openapi.json"
    if not path.is_file():
        return Check(name, False, "missing file")
    if find_spec("fastapi") is None:
        return Check(name, True, "not compared: install the api extra")
    return Check(name, path.read_text(encoding="utf-8") == openapi_text())


def openapi_text() -> str:
    """The public contract as sorted JSON, without anything from this machine."""
    from api.main import create_app
    from gameday.config import Settings

    document = create_app(Settings()).openapi()
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
