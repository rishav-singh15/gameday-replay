"""Shared, isolated pytest fixtures.

Invariants enforced for every test:
- ``GAMEDAY_*`` variables are removed, so a developer's shell cannot change results.
- Outbound internet connections are refused. Tests use fake transports instead.

Fixtures:
- ``frozen_clock`` gives a deterministic UTC wall clock, a controllable monotonic clock and a
  recording ``sleep`` that advances both without waiting.
- ``private_root`` gives an empty ``data/private`` layout under ``tmp_path``.
- ``historical_inputs`` locates the developer's private lock. When it is missing the test is
  reported as BLOCKED (skipped with that reason), or fails under ``--require-historical``.
  Skipped historical tests never count as passed.
- ``demo_bundle`` and ``variant_bundle`` build fresh snapshots from the reviewed fictional
  fixture through the real pipeline; ``expected`` is the separately calculated oracle.
- ``make_events`` turns short text rows into canonical events for hand-written streams.
- ``fictional_season`` writes the same fictional games as an ESPN-shaped download with a lock and
  recorded rights, so offline commands can be tested from end to end without private data.
"""

from __future__ import annotations

import io
import json
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gameday.build import build_snapshot, descriptor_path
from gameday.config import PRIVATE_DIR
from gameday.domain import Event, Kind, Side
from gameday.normalize import parse_clock
from gameday.providers.fixture import ATTRIBUTION, FixtureProvider
from gameday.service import Service
from gameday.store import open_bundle

FIXTURES = Path(__file__).parent / "fixtures"
PUBLIC = ("display", "api", "text_export", "screenshots", "video", "redistribution", "local")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--require-historical",
        action="store_true",
        default=False,
        help="Fail instead of reporting BLOCKED when private historical inputs are missing.",
    )


class NetworkBlockedError(RuntimeError):
    """Raised when a test tries to open an internet connection."""


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("GAMEDAY_"):
            monkeypatch.delenv(key)
    monkeypatch.delenv("PORT", raising=False)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    original_connect = socket.socket.connect

    def guarded_connect(sock: socket.socket, address: object) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise NetworkBlockedError("tests must not open network connections; use a fake")
        original_connect(sock, address)

    def blocked_create_connection(*_args: object, **_kwargs: object) -> socket.socket:
        raise NetworkBlockedError("tests must not open network connections; use a fake")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", blocked_create_connection)


@dataclass
class FrozenClock:
    """Deterministic clocks. ``sleep`` records the request and advances time instantly."""

    wall: datetime
    mono: float = 1_000.0
    sleeps: list[float] = field(default_factory=list)

    def now(self) -> datetime:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)


@pytest.fixture
def frozen_clock() -> FrozenClock:
    return FrozenClock(wall=datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC))


@pytest.fixture
def private_root(tmp_path: Path) -> Path:
    root = tmp_path / "data" / "private"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def historical_inputs(request: pytest.FixtureRequest) -> Path:
    """Return the real private directory when a verified lock exists, else report BLOCKED."""
    lock = PRIVATE_DIR / "sources.lock.json"
    if not lock.is_file():
        message = (
            "BLOCKED: no private lock at data/private/sources.lock.json. Record research "
            "rights and run the fetch command first."
        )
        if request.config.getoption("--require-historical"):
            pytest.fail(message)
        pytest.skip(message)
    return PRIVATE_DIR


# --------------------------------------------------------------------------------------------
# Fictional snapshots and streams
# --------------------------------------------------------------------------------------------


def _build(target: Path, section: str, snapshot: str) -> Path:
    build_snapshot(
        FixtureProvider(FIXTURES / "games.json", section),  # type: ignore[arg-type]
        target,
        snapshot=snapshot,
        attribution=ATTRIBUTION,
        display_mode="synthetic",
        channels=PUBLIC,
        audit_path=target.with_suffix(".audit.jsonl"),
    )
    return target


@pytest.fixture(scope="session")
def fixture_path() -> Path:
    return FIXTURES / "games.json"


@pytest.fixture(scope="session")
def demo_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The two complete fictional games as a verified snapshot file."""
    return _build(tmp_path_factory.mktemp("demo") / "demo.sqlite", "games", "demo1")


@pytest.fixture(scope="session")
def variant_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The small edge-case games that the audit admits."""
    return _build(tmp_path_factory.mktemp("variants") / "var.sqlite", "variants", "var1")


@pytest.fixture(scope="session")
def expected() -> dict[str, dict[str, dict[str, object]]]:
    return json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def open_service() -> Callable[[Path], Service]:
    def _open(path: Path) -> Service:
        store, descriptor = open_bundle(
            path,
            descriptor_path(path),
            mode="synthetic",
            channel="display",
            today=date(2026, 12, 23),
        )
        return Service(store, descriptor)

    return _open


@pytest.fixture
def service(demo_bundle: Path, open_service: Callable[[Path], Service]) -> Service:
    return open_service(demo_bundle)


@pytest.fixture(scope="session")
def make_events() -> Callable[..., list[Event]]:
    """``make_events("5:00 H SCORE 2", "0:0.0 - END_PERIOD", ...)``; a bare ``Q2`` or ``OT1``
    row switches period."""

    def _make(*rows: str, game_id: str = "t-1", first_seq: int = 1) -> list[Event]:
        period, events = 1, []
        for row in rows:
            if row.startswith("Q"):
                period = int(row[1:])
                continue
            if row.startswith("OT"):
                period = 4 + int(row[2:])
                continue
            clock, side, kind, *points = row.split()
            seq = first_seq + len(events)
            events.append(
                Event(
                    game_id=game_id,
                    seq=seq,
                    source_key=f"e{seq}",
                    period=period,
                    left_ms=parse_clock(clock, period),
                    kind=Kind(kind),
                    side=Side(side) if side != "-" else None,
                    points=int(points[0]) if points else 0,
                )
            )
        return events

    return _make


# --------------------------------------------------------------------------------------------
# A fictional season in the shape of the real download
# --------------------------------------------------------------------------------------------

_TYPE_TEXT = {
    Kind.SCORE: "Jump Shot",
    Kind.MISS: "Layup Shot",
    Kind.REBOUND: "Defensive Rebound",
    Kind.TURNOVER: "Traveling",
    Kind.FOUL: "Personal Foul",
    Kind.SUB: "Substitution",
    Kind.TIMEOUT: "Full Timeout",
    Kind.END_PERIOD: "End Period",
    Kind.FINAL: "End Game",
    Kind.OTHER: "Jumpball",
}


def _espn_schedule(provider: FixtureProvider, numbers: dict[str, int]) -> list[dict[str, object]]:
    rows = []
    for meta, line in provider.games():
        tip = datetime.strptime(str(meta.tip_utc), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        row: dict[str, object] = {
            "id": numbers[meta.game_id], "game_id": numbers[meta.game_id], "season": meta.season,
            "season_type": 2, "type_abbreviation": "STD", "neutral_site": False,
            "time_valid": True, "venue_id": numbers[meta.home_id],
            "game_date_time": tip.astimezone(ZoneInfo("America/New_York")),
            "status_type_completed": True, "status_type_state": "post",
            "status_type_name": "STATUS_FINAL", "status_period": float(len(line.home_periods)),
            "format_regulation_periods": 4.0,
        }  # fmt: skip
        for side, team, name, short, periods in (
            ("home", meta.home_id, meta.home_name, meta.home_short, line.home_periods),
            ("away", meta.away_id, meta.away_name, meta.away_short, line.away_periods),
        ):
            row[f"{side}_id"] = numbers[team]
            row[f"{side}_display_name"], row[f"{side}_abbreviation"] = name, short
            row[f"{side}_score"] = sum(periods)
            row[f"{side}_linescores"] = json.dumps(
                [{"value": float(v), "displayValue": str(v), "period": i}
                 for i, v in enumerate(periods, start=1)]
            )  # fmt: skip
        rows.append(row)
    return rows


def _espn_plays(provider: FixtureProvider, numbers: dict[str, int]) -> list[dict[str, object]]:
    rows = []
    for meta, _ in provider.games():
        h = a = 0
        for order, play in enumerate(provider.plays(meta.game_id), start=1):
            if play.kind == Kind.SCORE:
                h, a = (
                    (h + play.points, a) if play.team_id == meta.home_id else (h, a + play.points)
                )
            rows.append(
                {
                    "game_id": numbers[meta.game_id], "season": meta.season, "season_type": 2,
                    "id": numbers[meta.game_id] * 1000 + order, "order_index": order,
                    "game_play_number": order, "sequence_number": order,
                    "period_number": play.period, "clock_display_value": play.clock_text,
                    "type_text": _TYPE_TEXT[Kind(str(play.kind))],
                    "scoring_play": play.kind == Kind.SCORE, "score_value": play.points,
                    "team_id": numbers[play.team_id] if play.team_id else None,
                    "home_team_id": numbers[meta.home_id], "away_team_id": numbers[meta.away_id],
                    "home_score": h, "away_score": a,
                }
            )  # fmt: skip
    return rows


def _espn_parquet(rows: list[dict[str, object]]) -> bytes:
    import pyarrow as pa
    import pyarrow.parquet as pq

    wide = {"id": pa.int64(), "order_index": pa.int64()}
    eastern = pa.timestamp("us", tz="America/New_York")
    columns = {}
    for name in rows[0]:
        sample = next(row[name] for row in rows if row[name] is not None)
        kind = wide.get(name)
        if kind is None:
            kind = {bool: pa.bool_(), int: pa.int32(), float: pa.float64(), str: pa.string(),
                    datetime: eastern}[type(sample)]  # fmt: skip
        columns[name] = pa.array([row[name] for row in rows], type=kind)
    buffer = io.BytesIO()
    pq.write_table(pa.table(columns), buffer)
    return buffer.getvalue()


@pytest.fixture(scope="session")
def espn_files() -> dict[str, bytes]:
    """Schedule and plays of the fictional season as Parquet bytes with ESPN's column names."""
    provider = FixtureProvider(FIXTURES / "games.json")
    names = [meta.game_id for meta, _ in provider.games()]
    teams = sorted({t for meta, _ in provider.games() for t in (meta.home_id, meta.away_id)})
    numbers = {name: 5000 + i for i, name in enumerate(names)}
    numbers |= {team: 70 + i for i, team in enumerate(teams)}
    return {
        "schedule": _espn_parquet(_espn_schedule(provider, numbers)),
        "plays": _espn_parquet(_espn_plays(provider, numbers)),
    }


@dataclass
class Offline:
    """Runs the command-line tool inside one temporary private directory."""

    private: Path
    clock: FrozenClock
    launched: list[list[str]] = field(default_factory=list)

    def run(self, *arguments: str, transport: object = None) -> tuple[int, str]:
        """Return the exit code with everything that was printed."""
        from gameday.cli import main

        def launch(command: list[str]) -> int:
            self.launched.append(list(command))
            return 0

        out = io.StringIO()
        code = main(
            ["--private-dir", str(self.private), *arguments],
            transport=transport, clock=self.clock, out=out, err=out, launch=launch,
        )  # type: ignore[arg-type]  # fmt: skip
        return code, out.getvalue()


@pytest.fixture
def season_transport(espn_files: dict[str, bytes]) -> object:
    """A stand-in for GitHub that publishes the fictional season."""
    from test_source import FakeTransport, publish

    transport = FakeTransport()
    for role, data in espn_files.items():
        publish(transport, role, data)
    return transport


@pytest.fixture
def fictional_season(
    private_root: Path, frozen_clock: FrozenClock, season_transport: object
) -> Offline:
    """A locked fictional season with a recorded research basis."""
    tool = Offline(private_root, frozen_clock)
    code, text = tool.run(
        "rights", "--provider", "espn", "--use", "research", "--status", "allowed", "--seasons",
        "2025", "--basis", "Fictional test data", "--reviewer", "Test",
    )  # fmt: skip
    assert code == 0, text
    code, text = tool.run(
        "fetch", "--provider", "espn", "--season", "2025", "--record-lock",
        transport=season_transport,
    )  # fmt: skip
    assert code == 0, text
    return tool
