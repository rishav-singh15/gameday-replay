"""Schema, atomic build, digests, bounded reads and bundle verification."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from gameday.build import (
    Allowlist,
    BuildError,
    build_snapshot,
    descriptor_path,
    export_bundle,
    read_allowlist,
)
from gameday.config import DATA_DIR
from gameday.domain import Kind
from gameday.providers.fixture import ATTRIBUTION, FixtureProvider
from gameday.store import (
    BuildInfo,
    GameRow,
    SnapshotError,
    SnapshotStore,
    TeamRow,
    build_db,
    logical_digest,
    open_bundle,
    read_descriptor,
    sha256_file,
    write_descriptor,
)

TODAY = date(2026, 12, 23)


def reopen(path: Path, **changes: object):
    options = {"mode": "synthetic", "channel": "display", "today": TODAY, **changes}
    return open_bundle(path, descriptor_path(path), **options)  # type: ignore[arg-type]


@pytest.fixture
def copy(demo_bundle: Path, tmp_path: Path) -> Path:
    target = tmp_path / "demo.sqlite"
    shutil.copy(demo_bundle, target)
    shutil.copy(descriptor_path(demo_bundle), descriptor_path(target))
    return target


def test_rebuild_gives_the_same_logical_rows(
    demo_bundle: Path, fixture_path: Path, tmp_path: Path
) -> None:
    again = build_snapshot(
        FixtureProvider(fixture_path),
        tmp_path / "again.sqlite",
        snapshot="demo1",
        attribution=ATTRIBUTION,
        display_mode="synthetic",
        channels=["display"],
    )
    assert again.logical_sha256 == logical_digest(demo_bundle)
    assert again.db_bytes < 5 * 1024 * 1024


def test_committed_demo_bundle_matches_the_fixture(demo_bundle: Path) -> None:
    """The shipped synthetic database must be exactly what the fixture produces."""
    shipped = DATA_DIR / "demo.sqlite"
    descriptor = read_descriptor(DATA_DIR / "demo.json")
    if descriptor.mode != "synthetic":
        pytest.skip("a cleared historical bundle is installed")
    assert descriptor.db_sha256 == sha256_file(shipped)
    assert descriptor.logical_sha256 == logical_digest(shipped) == logical_digest(demo_bundle)


def test_store_reads_are_typed_ordered_and_bounded(demo_bundle: Path) -> None:
    store = SnapshotStore(demo_bundle)
    assert [game.id for game in store.list_games()] == ["syn-1", "syn-2"]
    events = store.read_range("syn-1", 0, 410)
    assert [e.seq for e in events] == list(range(1, 411))
    assert events[-1].kind == Kind.FINAL
    assert [e.seq for e in store.read_range("syn-1", 17, 21)] == [18, 19, 20, 21]
    assert store.read_range("syn-1", 410, 411) == ()
    assert store.read_range("nope", 0, 5) == ()
    assert all(e.player is None and e.observed_utc is None for e in events)
    for bad in (("syn-1", -1, 5), ("syn-1", 6, 5), ("syn-1", 0, 1_501), ("x' OR 1=1", 0, 5)):
        with pytest.raises(SnapshotError):
            store.read_range(*bad)
    assert store.get_preview("nope") is None


def test_catalog_schema_has_no_outcome_columns(demo_bundle: Path) -> None:
    with closing(sqlite3.connect(demo_bundle)) as connection:
        columns = {
            table: {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for table in ("build_info", "team", "game", "preview")
        }
        strict = connection.execute(
            "SELECT count(*) FROM pragma_table_list WHERE strict = 1"
        ).fetchone()[0]
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(game)")}
    words = {"score", "total", "winner", "result", "margin", "overtime", "events", "final"}
    for names in columns.values():
        assert not {name for name in names if any(word in name for word in words)}
    assert strict == 5
    assert {"game_by_tip", "game_by_home", "game_by_away"} <= indexes


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO event VALUES ('syn-1', 999, 'x', 1, 0, 'MISS', 'H', 2, NULL, NULL)",
        "INSERT INTO event VALUES ('syn-1', 999, 'x', 1, 0, 'SCORE', NULL, 2, NULL, NULL)",
        "INSERT INTO event VALUES ('syn-1', 999, 'x', 1, 5, 'END_PERIOD', NULL, 0, NULL, NULL)",
        "INSERT INTO event VALUES ('syn-1', 999, 'e18', 1, 0, 'MISS', 'H', 0, NULL, NULL)",
        "INSERT INTO event VALUES ('syn-1', 'nine', 'x', 1, 0, 'MISS', 'H', 0, NULL, NULL)",
        "INSERT INTO event VALUES ('ghost', 1, 'x', 1, 0, 'MISS', 'H', 0, NULL, NULL)",
        "INSERT INTO game VALUES ('g', 'L', 2025, '2025-07-12T20:00:00Z', 'syn-h', 'syn-h', 0)",
        "INSERT INTO game VALUES ('g', 'L', 2025, 'yesterday', 'syn-h', 'syn-a', 0)",
        "INSERT INTO build_info VALUES (2, 'b', 1, 'synthetic', 'r1', 'x', 'synthetic')",
        "INSERT INTO team VALUES ('t', 'Name', 'X')",
    ],
)
def test_schema_rejects_impossible_rows(copy: Path, statement: str) -> None:
    with closing(sqlite3.connect(copy)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(statement)


def test_reader_connections_cannot_write(demo_bundle: Path) -> None:
    from gameday import store

    with (
        pytest.raises(SnapshotError),
        store._read_only(demo_bundle) as connection,
    ):
        connection.execute("DELETE FROM event")
    assert SnapshotStore(demo_bundle).read_range("syn-1", 0, 1)


def test_bundle_opens_when_everything_agrees(copy: Path) -> None:
    store, descriptor = reopen(copy)
    assert descriptor.snapshot == store.info().snapshot == "demo1"


def _edit(path: Path, **changes: object) -> None:
    sidecar = descriptor_path(path)
    document = json.loads(sidecar.read_text())
    document.update(changes)
    sidecar.write_text(json.dumps(document))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"db_sha256": "0" * 64}, "does not match"),
        ({"snapshot": "demo2"}, "different builds"),
        ({"provider": "espn"}, "different builds"),
        ({"games": ["syn-1"]}, "different games"),
        ({"rules_v": "r0"}, "rules r0"),
        ({"expires_on": "2026-12-22"}, "expired"),
        ({"allowed_channels": ["api"]}, "not cleared"),
        ({"schema_v": 2}, "not a valid"),
        ({"surprise": 1}, "not a valid"),
    ],
)
def test_bundle_fails_closed_on_any_disagreement(copy: Path, changes, message) -> None:
    _edit(copy, **changes)
    with pytest.raises(SnapshotError, match=message):
        reopen(copy)


def test_bundle_mode_and_channel_must_match_the_process(copy: Path) -> None:
    with pytest.raises(SnapshotError, match="expects historical"):
        reopen(copy, mode="historical")
    _edit(copy, expires_on="2026-12-23")
    reopen(copy)


def test_altered_or_missing_files_are_refused(copy: Path, tmp_path: Path) -> None:
    with copy.open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(SnapshotError, match="does not match"):
        reopen(copy)
    copy.unlink()
    with pytest.raises(SnapshotError, match="missing"):
        reopen(copy)
    with pytest.raises(SnapshotError, match="missing"):
        read_descriptor(tmp_path / "none.json")
    with pytest.raises(SnapshotError):
        SnapshotStore(tmp_path / "none.sqlite").info()


def test_paths_with_spaces_and_symbols_work(demo_bundle: Path, tmp_path: Path) -> None:
    folder = tmp_path / "My Projects #1 ?"
    folder.mkdir()
    target = folder / "demo.sqlite"
    shutil.copy(demo_bundle, target)
    assert SnapshotStore(target).read_range("syn-1", 0, 1)[0].seq == 1


def test_failed_build_leaves_no_partial_file(tmp_path: Path, make_events) -> None:
    home, away = TeamRow("h", "Harbor", "HBR"), TeamRow("a", "Ridge", "RDG")
    game = GameRow("t-1", "DEMO", 2025, "2025-07-12T20:00:00Z", home, away, False)
    info = BuildInfo("b1", "synthetic", "x", "synthetic")
    target = tmp_path / "out.sqlite"
    from gameday.preview import Form, Preview

    preview = {"t-1": Preview(Form(), Form(), None, ())}
    incomplete = make_events("5:00 H SCORE 2")
    with pytest.raises(SnapshotError, match="complete"):
        build_db(target, info, [home, away], [game], [incomplete], preview)
    with pytest.raises(SnapshotError, match="at least one"):
        build_db(target, info, [], [], [], {})
    twins = GameRow(
        "t-1", "DEMO", 2025, "2025-07-12T20:00:00Z", home, TeamRow("a", "Ridge", "HBR"), False
    )
    with pytest.raises(SnapshotError, match="short name"):
        build_db(target, info, [home, away], [twins], [incomplete], preview)
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------------------------
# Export of cleared games
# --------------------------------------------------------------------------------------------


def _allow(source: Path, **changes: object) -> Allowlist:
    values: dict[str, object] = {
        "allowlist_v": 1,
        "snapshot": "demo1",
        "db_sha256": sha256_file(source),
        "games": ["syn-2"],
        "channels": ["display", "api", "text_export", "redistribution"],
        "reviewer_reference": "review-1",
        "expires_on": "2027-06-30",
    }
    values.update(changes)
    return Allowlist(**values)  # type: ignore[arg-type]


def test_export_writes_only_approved_games_to_a_fresh_file(copy: Path, tmp_path: Path) -> None:
    target = tmp_path / "public.sqlite"
    summary = export_bundle(copy, _allow(copy), target, snapshot="pub1", today=TODAY)
    store, descriptor = reopen(target)
    assert summary.admitted == 1
    assert descriptor.games == ["syn-2"]
    assert descriptor.expires_on == "2027-06-30"
    assert "local" not in descriptor.allowed_channels
    assert store.read_range("syn-1", 0, 10) == ()
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("SELECT count(*) FROM team").fetchone()[0] == 2
        assert b"syn-1" not in target.read_bytes(), "no trace of an unapproved game"
        keys = connection.execute("SELECT DISTINCT substr(source_key, 1, 1) FROM event").fetchall()
    assert keys == [("e",)]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"channels": ["display", "api"]}, "does not approve"),
        ({"expires_on": "2026-01-01"}, "expired"),
        ({"db_sha256": "0" * 64}, "different snapshot file"),
        ({"snapshot": "other"}, "different snapshot"),
        ({"games": ["syn-9"]}, "not in the snapshot"),
    ],
)
def test_export_refuses_incomplete_approval(copy: Path, tmp_path: Path, changes, message) -> None:
    with pytest.raises(BuildError, match=message):
        export_bundle(
            copy, _allow(copy, **changes), tmp_path / "p.sqlite", snapshot="pub1", today=TODAY
        )
    assert not (tmp_path / "p.sqlite").exists()


def test_export_needs_its_own_snapshot_name_and_a_valid_allowlist(
    copy: Path, tmp_path: Path
) -> None:
    with pytest.raises(BuildError, match="own snapshot name"):
        export_bundle(copy, _allow(copy), tmp_path / "p.sqlite", snapshot="demo1", today=TODAY)
    path = tmp_path / "allow.json"
    with pytest.raises(BuildError, match="does not exist"):
        read_allowlist(path)
    path.write_text('{"allowlist_v": 1}')
    with pytest.raises(BuildError, match="not valid"):
        read_allowlist(path)
    path.write_text(_allow(copy).model_dump_json())
    assert read_allowlist(path).games == ["syn-2"]


def test_descriptor_round_trip_is_stable(copy: Path) -> None:
    sidecar = descriptor_path(copy)
    before = sidecar.read_bytes()
    write_descriptor(sidecar, read_descriptor(sidecar))
    assert sidecar.read_bytes() == before
