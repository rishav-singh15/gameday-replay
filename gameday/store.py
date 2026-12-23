"""The immutable SQLite snapshot: build it atomically, verify it, read it in bounded slices.

Invariants:
- A snapshot is written once to a temporary file, checked, closed and renamed into place. It is
  never edited. Corrections are a new snapshot.
- Readers open a short-lived, read-only connection per call. Nothing is cached here and no
  connection is shared between visitors.
- Events can be read only as ``after < seq <= through`` for one game. There is no query that
  returns a result, an event total or an overtime flag without reading the events themselves.
- A bundle is served only if its descriptor, file hash, content digest, versions, mode, channel
  and expiry all agree. Anything else fails closed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gameday.domain import (
    MAX_EVENTS,
    RULES_VERSION,
    SCHEMA_VERSION,
    Event,
    Kind,
    Side,
)
from gameday.preview import Preview, preview_from_json

__all__ = [
    "CHANNELS",
    "BuildInfo",
    "BundleDescriptor",
    "EventReader",
    "GameRow",
    "SnapshotError",
    "SnapshotStore",
    "TeamRow",
    "build_db",
    "logical_digest",
    "open_bundle",
    "read_descriptor",
    "sha256_file",
    "write_descriptor",
]

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
MIN_SQLITE = (3, 37)
CHANNELS = ("display", "api", "text_export", "screenshots", "video", "redistribution", "local")
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TABLES = ("build_info", "team", "game", "event", "preview")
_ORDER = {
    "build_info": "id",
    "team": "id",
    "game": "id",
    "event": "game_id, seq",
    "preview": "game_id",
}
_COLUMNS = {
    "build_info": (
        "id",
        "snapshot",
        "schema_v",
        "provider",
        "rules_v",
        "attribution",
        "display_mode",
    ),
    "team": ("id", "name", "short"),
    "game": ("id", "league", "season", "tip_utc", "home", "away", "neutral"),
    "event": (
        "game_id",
        "seq",
        "source_key",
        "period",
        "left_ms",
        "kind",
        "side",
        "points",
        "player",
        "observed_utc",
    ),
    "preview": ("game_id", "cutoff_utc", "features_json", "history_json"),
}


class SnapshotError(Exception):
    """A snapshot is missing, altered, expired or not allowed for this use."""


# --------------------------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BuildInfo:
    snapshot: str
    provider: str
    attribution: str
    display_mode: str
    schema_v: int = SCHEMA_VERSION
    rules_v: str = RULES_VERSION


@dataclass(frozen=True, slots=True)
class TeamRow:
    id: str
    name: str
    short: str


@dataclass(frozen=True, slots=True)
class GameRow:
    """Catalog facts known before tip."""

    id: str
    league: str
    season: int
    tip_utc: str
    home: TeamRow
    away: TeamRow
    neutral: bool


class BundleDescriptor(BaseModel):
    """Sidecar that declares what a database file is and what it may be used for."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    descriptor_v: Literal[1] = 1
    snapshot: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    schema_v: Literal[1]
    rules_v: str
    mode: Literal["synthetic", "historical"]
    provider: Literal["espn", "stats", "synthetic"]
    db_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    logical_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    games: list[str] = Field(min_length=1, max_length=400)
    attribution: str = Field(min_length=1, max_length=400)
    allowed_channels: list[
        Literal["display", "api", "text_export", "screenshots", "video", "redistribution", "local"]
    ] = Field(min_length=1)
    expires_on: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    source_sha256: list[str] = Field(default_factory=list, max_length=32)


class EventReader(Protocol):
    """The only way the replay may obtain events."""

    def read_range(self, game_id: str, after: int, through: int) -> tuple[Event, ...]: ...


# --------------------------------------------------------------------------------------------
# Connections
# --------------------------------------------------------------------------------------------


@contextmanager
def _read_only(path: Path) -> Iterator[sqlite3.Connection]:
    """A private read-only connection, closed on exit."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise SnapshotError(f"the snapshot cannot be opened ({type(exc).__name__})") from None
    with closing(connection):
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA query_only = ON")
            yield connection
        except sqlite3.Error as exc:
            raise SnapshotError(f"the snapshot cannot be read ({type(exc).__name__})") from None


def _columns_sql(table: str, prefix: str = "") -> str:
    return ", ".join(f"{prefix}{name}" for name in _COLUMNS[table])


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _digest(connection: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    for table in _TABLES:
        digest.update(f"#{table}\n".encode())
        query = f"SELECT {_columns_sql(table)} FROM {table} ORDER BY {_ORDER[table]}"  # noqa: S608 - fixed identifiers
        for row in connection.execute(query):
            line = json.dumps(row, separators=(",", ":"), ensure_ascii=False)
            digest.update(line.encode("utf-8") + b"\n")
    return digest.hexdigest()


def logical_digest(path: Path) -> str:
    """SHA-256 over every ordered row. Independent of file layout and SQLite version."""
    with _read_only(path) as connection:
        return _digest(connection)


# --------------------------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------------------------


def canonical_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def build_db(
    path: Path,
    info: BuildInfo,
    teams: Iterable[TeamRow],
    games: Sequence[GameRow],
    events: Iterable[Sequence[Event]],
    previews: Mapping[str, Preview],
) -> str:
    """Write a complete snapshot and return its logical digest.

    Everything happens in one transaction on a new file beside ``path``. Any failure removes
    that file and leaves an existing snapshot untouched.
    """
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise SnapshotError(f"SQLite {'.'.join(map(str, MIN_SQLITE))} or newer is required")
    if not games:
        raise SnapshotError("a snapshot needs at least one game")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".building", dir=path.parent)
    os.close(handle)
    temp = Path(name)
    try:
        with closing(sqlite3.connect(temp, isolation_level=None)) as connection:
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            connection.execute("BEGIN")
            _insert(connection, info, teams, games, events, previews)
            connection.execute("COMMIT")
            digest = _check_built(connection, games)
            connection.execute("VACUUM")
        temp.chmod(0o644)
        temp.replace(path)
        return digest
    except sqlite3.Error as exc:
        raise SnapshotError(f"the snapshot failed validation: {exc}") from None
    finally:
        temp.unlink(missing_ok=True)


def _insert(
    connection: sqlite3.Connection,
    info: BuildInfo,
    teams: Iterable[TeamRow],
    games: Sequence[GameRow],
    events: Iterable[Sequence[Event]],
    previews: Mapping[str, Preview],
) -> None:
    connection.execute(
        "INSERT INTO build_info VALUES (1, :snapshot, :schema_v, :provider, :rules_v, "
        ":attribution, :display_mode)",
        {
            "snapshot": info.snapshot,
            "schema_v": info.schema_v,
            "provider": info.provider,
            "rules_v": info.rules_v,
            "attribution": info.attribution,
            "display_mode": info.display_mode,
        },
    )
    connection.executemany(
        "INSERT INTO team VALUES (:id, :name, :short)",
        [{"id": t.id, "name": t.name, "short": t.short} for t in sorted(teams, key=lambda t: t.id)],
    )
    ordered = sorted(games, key=lambda g: g.id)
    for game in ordered:
        if game.home.short == game.away.short:
            raise SnapshotError(f"{game.id}: both sides share the short name {game.home.short}")
    connection.executemany(
        "INSERT INTO game VALUES (:id, :league, :season, :tip_utc, :home, :away, :neutral)",
        [
            {
                "id": g.id,
                "league": g.league,
                "season": g.season,
                "tip_utc": g.tip_utc,
                "home": g.home.id,
                "away": g.away.id,
                "neutral": int(g.neutral),
            }
            for g in ordered
        ],
    )
    for stream in events:
        connection.executemany(
            "INSERT INTO event VALUES (:game_id, :seq, :source_key, :period, :left_ms, :kind, "
            ":side, :points, :player, :observed_utc)",
            [
                {
                    "game_id": e.game_id,
                    "seq": e.seq,
                    "source_key": e.source_key,
                    "period": e.period,
                    "left_ms": e.left_ms,
                    "kind": e.kind.value,
                    "side": e.side.value if e.side is not None else None,
                    "points": e.points,
                    "player": e.player,
                    "observed_utc": e.observed_utc,
                }
                for e in stream
            ],
        )
    connection.executemany(
        "INSERT INTO preview VALUES (:game_id, :cutoff_utc, :features_json, :history_json)",
        [
            {
                "game_id": g.id,
                "cutoff_utc": g.tip_utc,
                "features_json": canonical_json(previews[g.id].to_json()),
                "history_json": canonical_json(list(previews[g.id].fact_keys)),
            }
            for g in ordered
        ],
    )


def _check_built(connection: sqlite3.Connection, games: Sequence[GameRow]) -> str:
    """Integrity, foreign keys, contiguity and terminal rows, then the content digest."""
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SnapshotError("the new snapshot failed SQLite's integrity check")
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise SnapshotError("the new snapshot has broken references")
    rows = connection.execute(
        "SELECT game_id, count(*), min(seq), max(seq), sum(kind = 'FINAL') FROM event "
        "GROUP BY game_id"
    ).fetchall()
    found = {row[0]: row[1:] for row in rows}
    for game in games:
        count, first, last, finals = found.get(game.id, (0, 0, 0, 0))
        if count == 0 or first != 1 or last != count or finals != 1 or count > MAX_EVENTS:
            raise SnapshotError(f"{game.id}: events are not a complete 1..n sequence")
    return _digest(connection)


# --------------------------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------------------------


class SnapshotStore:
    """Bounded, read-only access to one snapshot file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def info(self) -> BuildInfo:
        with _read_only(self.path) as connection:
            row = connection.execute(
                "SELECT snapshot, provider, attribution, display_mode, schema_v, rules_v "
                "FROM build_info WHERE id = 1"
            ).fetchone()
        if row is None:
            raise SnapshotError("the snapshot has no build information")
        return BuildInfo(*row)

    def list_games(self) -> tuple[GameRow, ...]:
        """All catalog entries in tip order. Contains no outcome fields."""
        with _read_only(self.path) as connection:
            rows = connection.execute(
                "SELECT g.id, g.league, g.season, g.tip_utc, g.neutral, "
                "h.id, h.name, h.short, a.id, a.name, a.short "
                "FROM game AS g JOIN team AS h ON h.id = g.home JOIN team AS a ON a.id = g.away "
                "ORDER BY g.tip_utc, g.id"
            ).fetchall()
        return tuple(
            GameRow(
                id=r[0],
                league=r[1],
                season=r[2],
                tip_utc=r[3],
                neutral=bool(r[4]),
                home=TeamRow(*r[5:8]),
                away=TeamRow(*r[8:11]),
            )
            for r in rows
        )

    def get_preview(self, game_id: str) -> tuple[str, Preview] | None:
        """(cutoff, preview) for one game, or None when the game is unknown."""
        with _read_only(self.path) as connection:
            row = connection.execute(
                "SELECT cutoff_utc, features_json, history_json FROM preview WHERE game_id = ?",
                (game_id,),
            ).fetchone()
        if row is None:
            return None
        return row[0], preview_from_json(json.loads(row[1]), json.loads(row[2]))

    def read_range(self, game_id: str, after: int, through: int) -> tuple[Event, ...]:
        """Events with ``after < seq <= through`` in order. Never touches a later row."""
        if not _ID.fullmatch(game_id) or not 0 <= after <= through <= MAX_EVENTS:
            raise SnapshotError("invalid event range")
        with _read_only(self.path) as connection:
            rows = connection.execute(
                f"SELECT {_columns_sql('event')} FROM event "  # noqa: S608 - fixed identifiers
                "WHERE game_id = ? AND seq > ? AND seq <= ? ORDER BY seq",
                (game_id, after, through),
            ).fetchall()
        return tuple(_event(row) for row in rows)


def _event(row: Sequence[object]) -> Event:
    game_id, seq, key, period, left_ms, kind, side, points, player, observed = row
    return Event(
        game_id=str(game_id),
        seq=int(seq),  # type: ignore[call-overload]
        source_key=str(key),
        period=int(period),  # type: ignore[call-overload]
        left_ms=int(left_ms),  # type: ignore[call-overload]
        kind=Kind(str(kind)),
        side=Side(str(side)) if side is not None else None,
        points=int(points),  # type: ignore[call-overload]
        player=str(player) if player is not None else None,
        observed_utc=str(observed) if observed is not None else None,
    )


# --------------------------------------------------------------------------------------------
# Bundles
# --------------------------------------------------------------------------------------------


def write_descriptor(path: Path, descriptor: BundleDescriptor) -> None:
    """Write the sidecar atomically in a stable, readable form."""
    text = json.dumps(descriptor.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as out:
            out.write(text)
        temp.chmod(0o644)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def read_descriptor(path: Path) -> BundleDescriptor:
    try:
        return BundleDescriptor.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SnapshotError(f"{path.name} is missing") from None
    except (OSError, UnicodeDecodeError, ValidationError):
        raise SnapshotError(f"{path.name} is not a valid bundle descriptor") from None


def open_bundle(
    db_path: Path,
    descriptor_path: Path,
    *,
    mode: str,
    channel: str,
    today: date,
) -> tuple[SnapshotStore, BundleDescriptor]:
    """Verify a bundle for one use and return its reader. Any disagreement refuses to start."""
    descriptor = read_descriptor(descriptor_path)
    if descriptor.mode != mode:
        raise SnapshotError(f"the bundle is {descriptor.mode} but this process expects {mode}")
    if channel not in descriptor.allowed_channels:
        raise SnapshotError(f"the bundle is not cleared for {channel} use")
    if descriptor.expires_on is not None and date.fromisoformat(descriptor.expires_on) < today:
        raise SnapshotError(f"permission for this bundle expired on {descriptor.expires_on}")
    if descriptor.rules_v != RULES_VERSION:
        raise SnapshotError(f"the bundle uses rules {descriptor.rules_v}, not {RULES_VERSION}")
    if not db_path.is_file():
        raise SnapshotError(f"{db_path.name} is missing")
    if sha256_file(db_path) != descriptor.db_sha256:
        raise SnapshotError(f"{db_path.name} does not match its descriptor")
    store = SnapshotStore(db_path)
    info = store.info()
    if (info.snapshot, info.schema_v, info.rules_v, info.display_mode, info.provider) != (
        descriptor.snapshot,
        descriptor.schema_v,
        descriptor.rules_v,
        descriptor.mode,
        descriptor.provider,
    ):
        raise SnapshotError("the database and its descriptor name different builds")
    if sorted(game.id for game in store.list_games()) != sorted(descriptor.games):
        raise SnapshotError("the database and its descriptor list different games")
    return store, descriptor
