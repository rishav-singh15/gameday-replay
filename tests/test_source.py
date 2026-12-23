"""Asset matching, HTTP safety, downloads, hashes, lock, cache, rights and profiling.

Everything here is offline. A fake transport plays GitHub's role and serves small fictional
Parquet files that reproduce the hazards observed in the real 2025 release: an All-Star game
inside the regular-season type, unpadded sub-ten-second clocks, same-clock scoring by both
teams, two orderings that disagree, a duplicated End Game row and NumPy-style period scores.
"""

from __future__ import annotations

import hashlib
import io
import json
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gameday.cli import main
from gameday.providers import ProviderError, namespaced_id
from gameday.providers.archive import (
    API_ROOT,
    DOWNLOAD_ROOT,
    PRESETS,
    ArchivePaths,
    HttpClient,
    IntegrityError,
    InvalidRequestError,
    LinescoreError,
    NotApprovedError,
    RateLimitedError,
    Response,
    RightsRecord,
    SourceUnavailableError,
    TransientNetworkError,
    classify_clock,
    download_asset,
    fetch_locked,
    parse_linescores,
    parse_seasons,
    profile_season,
    read_lock,
    record_rights,
    require_rights,
    resolve_asset,
    write_lock,
)

ASSET_HOST = "https://release-assets.githubusercontent.com"
EASTERN = ZoneInfo("America/New_York")

# --------------------------------------------------------------------------------------------
# Fake GitHub
# --------------------------------------------------------------------------------------------

Entry = tuple[int, dict[str, str], bytes] | Exception | Callable[[str], Response]


@dataclass
class FakeTransport:
    """Serves queued responses per URL; the last queued response repeats."""

    routes: dict[str, list[Entry]] = field(default_factory=dict)
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    def add(self, url: str, *entries: Entry) -> None:
        self.routes[url] = list(entries)

    def get(self, url: str, headers: dict[str, str], timeout: float) -> Response:
        self.requests.append((url, dict(headers)))
        queue = self.routes.get(url)
        if not queue:
            return Response(404, {}, io.BytesIO(b""), url)
        entry = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(entry, Exception):
            raise entry
        if callable(entry):
            return entry(url)
        status, response_headers, body = entry
        return Response(status, dict(response_headers), io.BytesIO(body), url)


def json_entry(payload: object, status: int = 200, **headers: str) -> Entry:
    return (status, {"content-type": "application/json; charset=utf-8", **headers}, _json(payload))


def _json(payload: object) -> bytes:
    return json.dumps(payload).encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def asset_payload(
    tag: str,
    name: str,
    data: bytes,
    *,
    asset_id: int,
    updated: str = "2026-12-20T08:00:00Z",
    digest: bool = True,
    **overrides: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": asset_id,
        "name": name,
        "size": len(data),
        "state": "uploaded",
        "updated_at": updated,
        "browser_download_url": f"{DOWNLOAD_ROOT}{tag}/{name}",
        "content_type": "application/octet-stream",
    }
    if digest:
        payload["digest"] = f"sha256:{sha(data)}"
    payload.update(overrides)
    return payload


def publish(
    transport: FakeTransport,
    role: str,
    data: bytes,
    *,
    season: int = 2025,
    provider: str = "espn",
    asset_id: int | None = None,
    updated: str = "2026-12-20T08:00:00Z",
    digest: bool = True,
    signature: str = "sig1",
) -> dict[str, object]:
    """Publish one asset: release JSON, a redirect from github.com and the signed asset URL."""
    preset = PRESETS[(provider, role)]
    name = preset.filename(season)
    asset_id = asset_id if asset_id is not None else (101 if role == "schedule" else 202)
    payload = asset_payload(
        preset.tag, name, data, asset_id=asset_id, updated=updated, digest=digest
    )
    release = {"id": 7 if role == "schedule" else 8, "tag_name": preset.tag, "assets": [payload]}
    transport.add(
        f"{API_ROOT}/repos/sportsdataverse/sportsdataverse-data/releases/tags/{preset.tag}",
        json_entry(release),
    )
    signed = f"{ASSET_HOST}/github-production-release-asset/{asset_id}?sp=r&sig={signature}"
    transport.add(preset.url(season), (302, {"location": signed}, b""))
    transport.add(
        signed,
        (200, {"content-type": "application/octet-stream", "content-length": str(len(data))}, data),
    )
    return payload


# --------------------------------------------------------------------------------------------
# Fictional ESPN-shaped season
# --------------------------------------------------------------------------------------------


@dataclass
class FakeGame:
    game_id: int
    season_type: int
    code: str
    home: int
    away: int
    tip: datetime
    periods: int
    events: list[tuple[int, str, str, str, int]]  # period, clock, kind, side, points
    swap_order_index: tuple[int, int] | None = None  # event indexes whose order_index swap
    extra_end_game: bool = False
    neutral: bool = False


def fictional_games() -> list[FakeGame]:
    return [
        FakeGame(
            1001,
            2,
            "STD",
            901,
            902,
            datetime(2025, 6, 1, 19, 0, tzinfo=EASTERN),
            4,
            [
                (1, "9:21", "Layup Shot", "H", 2),
                (1, "8:10", "Jump Shot", "A", 3),
                (1, "7:00", "Bad Pass\nTurnover", "A", 0),
                (1, "0:3.1", "Free Throw - 1 of 2", "A", 1),
                (2, "5:00", "Jump Shot", "H", 2),
                (2, "5:00", "Free Throw - 1 of 1", "A", 1),
                (3, "7:30", "Layup Shot", "H", 2),
                (4, "1:05", "Jump Shot", "A", 2),
                (4, "0:45.5", "Layup Shot", "H", 2),
            ],
        ),
        FakeGame(
            1002,
            2,
            "ALLSTAR",
            903,
            904,
            datetime(2025, 7, 19, 20, 30, tzinfo=EASTERN),
            4,
            [(p, "5:00", "Jump Shot", "H" if p % 2 else "A", 2) for p in range(1, 5)],
            neutral=True,
        ),
        FakeGame(
            1003,
            2,
            "STD",
            902,
            901,
            datetime(2025, 6, 3, 19, 30, tzinfo=EASTERN),
            5,
            [
                (1, "6:00", "Jump Shot", "H", 2),
                (2, "4:00", "Jump Shot", "A", 2),
                (3, "3:00", "Layup Shot", "H", 2),
                (4, "2:00", "Free Throw - Technical", "H", 1),
                (4, "2:00", "Free Throw - 1 of 1", "A", 1),
                (4, "1:00", "Jump Shot", "A", 2),
                (5, "4:00", "Jump Shot", "H", 3),
            ],
            swap_order_index=(3, 4),
            extra_end_game=True,
        ),
        FakeGame(
            1004,
            3,
            "RD16",
            901,
            902,
            datetime(2025, 9, 14, 15, 0, tzinfo=EASTERN),
            4,
            [(p, "2:00", "Jump Shot", "A", 2) for p in range(1, 5)],
        ),
    ]


def legacy_lines(values: list[int]) -> str:
    items = [
        f"{{'value': {v}.0, 'displayValue': '{v}', 'period': {i}}}" for i, v in enumerate(values, 1)
    ]
    return "[" + "\n ".join(items) + "]"


def period_totals(game: FakeGame, side: str) -> list[int]:
    totals = [0] * game.periods
    for period, _clock, _kind, who, points in game.events:
        if who == side:
            totals[period - 1] += points
    return totals


def schedule_bytes(games: list[FakeGame], *, drop: str | None = None) -> bytes:
    columns: dict[str, tuple[pa.DataType, list[object]]] = {
        "id": (pa.int32(), [g.game_id for g in games]),
        "game_id": (pa.int32(), [g.game_id for g in games]),
        "season": (pa.int32(), [2025] * len(games)),
        "season_type": (pa.int32(), [g.season_type for g in games]),
        "type_abbreviation": (pa.string(), [g.code for g in games]),
        "home_id": (pa.int32(), [g.home for g in games]),
        "away_id": (pa.int32(), [g.away for g in games]),
        "home_display_name": (pa.string(), [f"Harbor {g.home}" for g in games]),
        "away_display_name": (pa.string(), [f"Ridge {g.away}" for g in games]),
        "neutral_site": (pa.bool_(), [g.neutral for g in games]),
        "time_valid": (pa.bool_(), [True] * len(games)),
        "game_date_time": (pa.timestamp("us", tz="America/New_York"), [g.tip for g in games]),
        "status_type_completed": (pa.bool_(), [True] * len(games)),
        "status_type_state": (pa.string(), ["post"] * len(games)),
        "status_type_name": (pa.string(), ["STATUS_FINAL"] * len(games)),
        "status_period": (pa.float64(), [float(g.periods) for g in games]),
        "format_regulation_periods": (pa.float64(), [4.0] * len(games)),
        "home_linescores": (pa.string(), [legacy_lines(period_totals(g, "H")) for g in games]),
        "away_linescores": (pa.string(), [legacy_lines(period_totals(g, "A")) for g in games]),
        "home_score": (pa.int32(), [sum(period_totals(g, "H")) for g in games]),
        "away_score": (pa.int32(), [sum(period_totals(g, "A")) for g in games]),
        "home_logo": (pa.string(), ["https://example.invalid/logo.png"] * len(games)),
    }
    if drop:
        columns.pop(drop)
    table = pa.table({k: pa.array(v, type=t) for k, (t, v) in columns.items()})
    return _parquet(table)


def _play_row(
    game: FakeGame, period: int, clock: str, kind: str, side: str | None, points: int
) -> dict[str, object]:
    team = game.home if side == "H" else game.away if side == "A" else None
    return {
        "game_id": game.game_id,
        "period_number": period,
        "clock_display_value": clock,
        "type_text": kind,
        "scoring_play": points > 0,
        "score_value": points,
        "team_id": team,
        "home_team_id": game.home,
        "away_team_id": game.away,
        "season": 2025,
        "season_type": game.season_type,
        "game_spread": -3.5,
        "home_score": 0,
        "text": "narrative that the replay must never read",
    }


def plays_bytes(games: list[FakeGame], *, drop: str | None = None) -> bytes:
    rows: list[dict[str, object]] = []
    for game in games:
        game_rows = [_play_row(game, 1, "10:00", "Jumpball", "H", 0)]
        event_rows: list[int] = []
        for period in range(1, game.periods + 1):
            for event in game.events:
                if event[0] == period:
                    event_rows.append(len(game_rows))
                    game_rows.append(_play_row(game, *event))
            game_rows.append(_play_row(game, period, "0:0.0", "End Period", None, 0))
        game_rows.append(_play_row(game, game.periods, "0:0.0", "End Game", None, 0))
        if game.extra_end_game:
            game_rows.append(_play_row(game, game.periods, "0:0.0", "End Game", None, 0))
        order = list(range(len(game_rows)))
        if game.swap_order_index is not None:
            a, b = (event_rows[i] for i in game.swap_order_index)
            order[a], order[b] = order[b], order[a]
        for number, row in enumerate(game_rows, start=1):
            row["game_play_number"] = number
            row["id"] = game.game_id * 1000 + number
            row["sequence_number"] = number * 2
            row["order_index"] = order[number - 1]
        rows.extend(game_rows)
    types = {
        "game_play_number": pa.int32(),
        "id": pa.int64(),
        "sequence_number": pa.int32(),
        "order_index": pa.int64(),
        "game_id": pa.int32(),
        "period_number": pa.int32(),
        "clock_display_value": pa.large_string(),
        "type_text": pa.large_string(),
        "scoring_play": pa.bool_(),
        "score_value": pa.int32(),
        "team_id": pa.int32(),
        "home_team_id": pa.int32(),
        "away_team_id": pa.int32(),
        "season": pa.int32(),
        "season_type": pa.int32(),
        "game_spread": pa.float64(),
        "home_score": pa.int32(),
        "text": pa.large_string(),
    }
    if drop:
        types.pop(drop)
    table = pa.table({name: pa.array([r[name] for r in rows], type=t) for name, t in types.items()})
    return _parquet(table)


def _parquet(table: pa.Table) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


def tiny_parquet(marker: int = 1) -> bytes:
    return _parquet(pa.table({"game_id": pa.array([marker, marker + 1], type=pa.int32())}))


# --------------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------------


def allow_research(
    paths: ArchivePaths, seasons: list[int] | None = None, **overrides: object
) -> None:
    fields: dict[str, object] = {
        "provider": "espn",
        "use": "research",
        "status": "allowed",
        "seasons": seasons or [2025],
        "basis": "Fixture basis: private research needs no permission per data-use statement",
        "reviewer": "Fixture Reviewer",
        "reviewed_on": "2026-12-22",
    }
    fields.update(overrides)
    record_rights(paths.rights, RightsRecord(**fields))  # type: ignore[arg-type]


@pytest.fixture
def paths(private_root: Path) -> ArchivePaths:
    return ArchivePaths(private_root)


@pytest.fixture
def season_files() -> dict[str, bytes]:
    games = fictional_games()
    return {"schedule": schedule_bytes(games), "plays": plays_bytes(games)}


@pytest.fixture
def github(season_files: dict[str, bytes]) -> FakeTransport:
    transport = FakeTransport()
    for role, data in season_files.items():
        publish(transport, role, data)
    return transport


def record(paths: ArchivePaths, transport: FakeTransport, clock: object, **kwargs: object):
    client = HttpClient(transport, clock)  # type: ignore[arg-type]
    return fetch_locked(
        "espn",
        2025,
        mode="record",
        paths=paths,
        client=client,
        clock=clock,
        **kwargs,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------------------------
# Identifiers
# --------------------------------------------------------------------------------------------


def test_namespaced_ids_are_text_and_never_rounded() -> None:
    assert namespaced_id("espn", 401736326) == "espn-401736326"
    assert namespaced_id("stats", "0022500001") == "stats-0022500001"
    for bad in (401736326.0, True, -5, "a/b", "", "x" * 49, None):
        with pytest.raises(ProviderError):
            namespaced_id("espn", bad)
    with pytest.raises(ProviderError):
        namespaced_id("kaggle", 1)


# --------------------------------------------------------------------------------------------
# Release metadata and asset matching
# --------------------------------------------------------------------------------------------


def test_resolve_matches_the_exact_asset_name_only(frozen_clock) -> None:
    data = tiny_parquet()
    tag = "espn_wnba_pbp"
    decoys = [
        asset_payload(
            tag,
            "play_by_play_2025.parquet.bak",
            data,
            asset_id=1,
            browser_download_url=f"{DOWNLOAD_ROOT}{tag}/play_by_play_2025.parquet.bak",
        ),
        asset_payload(
            tag,
            "play_by_play_20251.parquet",
            data,
            asset_id=2,
            browser_download_url=f"{DOWNLOAD_ROOT}{tag}/play_by_play_20251.parquet",
        ),
        asset_payload(tag, "play_by_play_2025.parquet", data, asset_id=3),
    ]
    transport = FakeTransport()
    transport.add(
        f"{API_ROOT}/repos/sportsdataverse/sportsdataverse-data/releases/tags/{tag}",
        json_entry({"id": 55, "tag_name": tag, "assets": decoys}),
    )
    asset = resolve_asset(HttpClient(transport, frozen_clock), "espn", "plays", 2025)
    assert (asset.asset_id, asset.release_id, asset.size) == (3, 55, len(data))
    assert asset.published_sha256 == sha(data)
    assert asset.download_url == PRESETS[("espn", "plays")].url(2025)


def test_resolve_pages_through_assets_when_absent_from_release(frozen_clock) -> None:
    data = tiny_parquet()
    tag = "espn_wnba_pbp"
    base = f"{API_ROOT}/repos/sportsdataverse/sportsdataverse-data/releases"
    other = asset_payload(
        tag,
        "play_by_play_2024.parquet",
        data,
        asset_id=9,
        browser_download_url=f"{DOWNLOAD_ROOT}{tag}/play_by_play_2024.parquet",
    )
    transport = FakeTransport()
    transport.add(f"{base}/tags/{tag}", json_entry({"id": 55, "tag_name": tag, "assets": [other]}))
    transport.add(f"{base}/55/assets?per_page=100&page=1", json_entry([other]))
    transport.add(
        f"{base}/55/assets?per_page=100&page=2",
        json_entry([asset_payload(tag, "play_by_play_2025.parquet", data, asset_id=10)]),
    )
    asset = resolve_asset(HttpClient(transport, frozen_clock), "espn", "plays", 2025)
    assert asset.asset_id == 10
    assert [u for u, _ in transport.requests][-1].endswith("page=2")


def test_missing_asset_is_unavailable(frozen_clock) -> None:
    tag = "espn_wnba_pbp"
    base = f"{API_ROOT}/repos/sportsdataverse/sportsdataverse-data/releases"
    transport = FakeTransport()
    transport.add(f"{base}/tags/{tag}", json_entry({"id": 55, "tag_name": tag, "assets": []}))
    transport.add(f"{base}/55/assets?per_page=100&page=1", json_entry([]))
    with pytest.raises(SourceUnavailableError, match="not in release"):
        resolve_asset(HttpClient(transport, frozen_clock), "espn", "plays", 2025)


@pytest.mark.parametrize(
    ("override", "error", "message"),
    [
        (
            {"browser_download_url": "https://github.com/someone/else/releases/download/x/y"},
            IntegrityError,
            "route",
        ),
        ({"digest": "md5:abc"}, IntegrityError, "SHA-256"),
        ({"digest": "sha256:xyz"}, IntegrityError, "malformed"),
        ({"state": "new"}, SourceUnavailableError, "not ready"),
        ({"size": -1}, IntegrityError, "invalid id or size"),
        ({"id": True}, IntegrityError, "invalid id or size"),
    ],
)
def test_unexpected_asset_metadata_is_refused(frozen_clock, override, error, message) -> None:
    tag = "espn_wnba_pbp"
    payload = asset_payload(tag, "play_by_play_2025.parquet", tiny_parquet(), asset_id=3)
    payload.update(override)
    transport = FakeTransport()
    transport.add(
        f"{API_ROOT}/repos/sportsdataverse/sportsdataverse-data/releases/tags/{tag}",
        json_entry({"id": 55, "tag_name": tag, "assets": [payload]}),
    )
    with pytest.raises(error, match=message):
        resolve_asset(HttpClient(transport, frozen_clock), "espn", "plays", 2025)


def test_non_json_release_response_is_refused(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(
        f"{API_ROOT}/repos/sportsdataverse/sportsdataverse-data/releases/tags/espn_wnba_pbp",
        (200, {"content-type": "text/html"}, b"<html>login</html>"),
    )
    with pytest.raises(IntegrityError, match="expected JSON"):
        resolve_asset(HttpClient(transport, frozen_clock), "espn", "plays", 2025)


def test_requests_carry_no_credentials(paths, github, frozen_clock) -> None:
    allow_research(paths)
    record(paths, github, frozen_clock)
    assert github.requests
    for url, headers in github.requests:
        lowered = {k.lower() for k in headers}
        assert "authorization" not in lowered
        assert "cookie" not in lowered
        assert headers["User-Agent"].startswith("gameday-archive/")
        assert ("X-GitHub-Api-Version" in headers) == url.startswith(API_ROOT)


# --------------------------------------------------------------------------------------------
# HTTP behaviour
# --------------------------------------------------------------------------------------------

URL = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download/t/f.parquet"


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example.com/file.parquet",
        "http://release-assets.githubusercontent.com/file.parquet",
        "https://user:pw" + "@release-assets.githubusercontent.com/file.parquet",
        "https://release-assets.githubusercontent.com:8443/file.parquet",
        "file:///etc/passwd",
    ],
)
def test_untrusted_redirects_are_refused(frozen_clock, location) -> None:
    transport = FakeTransport()
    transport.add(URL, (302, {"location": location}, b""))
    with pytest.raises(IntegrityError, match="refusing"):
        HttpClient(transport, frozen_clock).get(URL, "application/octet-stream")
    assert len(transport.requests) == 1


def test_untrusted_starting_url_is_never_requested(frozen_clock) -> None:
    transport = FakeTransport()
    with pytest.raises(IntegrityError, match="refusing"):
        HttpClient(transport, frozen_clock).get("https://example.com/x", "application/json")
    assert transport.requests == []


def test_too_many_redirects(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(URL, (302, {"location": URL}, b""))
    with pytest.raises(IntegrityError, match="redirects"):
        HttpClient(transport, frozen_clock).get(URL, "application/octet-stream")


def test_transient_errors_retry_with_backoff_then_succeed(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(URL, (503, {}, b""), (502, {}, b""), (200, {}, b"ok"))
    response = HttpClient(transport, frozen_clock).get(URL, "application/octet-stream")
    assert response.body.read() == b"ok"
    assert frozen_clock.sleeps == [2.0, 4.0]


def test_transient_errors_stop_after_two_retries(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(URL, (503, {}, b""))
    with pytest.raises(SourceUnavailableError, match="after 3 attempts"):
        HttpClient(transport, frozen_clock).get(URL, "application/octet-stream")
    assert frozen_clock.sleeps == [2.0, 4.0]
    assert len(transport.requests) == 3


def test_connection_failures_retry(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(
        URL,
        TransientNetworkError("reset"),
        TransientNetworkError("reset"),
        (200, {}, b"ok"),
    )
    assert HttpClient(transport, frozen_clock).get(URL, "x").body.read() == b"ok"
    assert frozen_clock.sleeps == [2.0, 4.0]


def test_retry_after_is_honoured(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(URL, (429, {"retry-after": "7"}, b""), (200, {}, b"ok"))
    HttpClient(transport, frozen_clock).get(URL, "x")
    assert frozen_clock.sleeps == [7.0]


def test_retry_after_http_date_is_honoured(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(
        URL, (503, {"retry-after": "Tue, 22 Dec 2026 12:00:09 GMT"}, b""), (200, {}, b"ok")
    )
    HttpClient(transport, frozen_clock).get(URL, "x")
    assert frozen_clock.sleeps == [9.0]


def test_long_retry_after_is_reported_not_slept(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(URL, (429, {"retry-after": "3600"}, b""))
    with pytest.raises(RateLimitedError, match="3600"):
        HttpClient(transport, frozen_clock).get(URL, "x")
    assert frozen_clock.sleeps == []


def test_rate_limit_exhaustion_reports_the_reset_time(frozen_clock) -> None:
    reset = int(datetime(2026, 12, 22, 13, 0, tzinfo=UTC).timestamp())
    transport = FakeTransport()
    transport.add(URL, (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}, b""))
    with pytest.raises(RateLimitedError, match="2026-12-22T13:00:00Z"):
        HttpClient(transport, frozen_clock).get(URL, "x")
    assert frozen_clock.sleeps == []


def test_not_found_is_unavailable(frozen_clock) -> None:
    with pytest.raises(SourceUnavailableError, match="not found"):
        HttpClient(FakeTransport(), frozen_clock).get(URL, "x")


def test_other_client_errors_are_unavailable(frozen_clock) -> None:
    transport = FakeTransport()
    transport.add(URL, (403, {"content-type": "application/json"}, b"{}"))
    with pytest.raises(SourceUnavailableError, match="HTTP 403"):
        HttpClient(transport, frozen_clock).get(URL, "x")


# --------------------------------------------------------------------------------------------
# Downloads
# --------------------------------------------------------------------------------------------


def _asset(transport: FakeTransport, data: bytes, frozen_clock, **kwargs: object):
    publish(transport, "plays", data, **kwargs)  # type: ignore[arg-type]
    return resolve_asset(HttpClient(transport, frozen_clock), "espn", "plays", 2025)


def test_download_promotes_a_verified_read_only_file(paths, frozen_clock) -> None:
    data = tiny_parquet()
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    cached = download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    assert cached.sha256 == sha(data)
    assert cached.path == paths.raw / sha(data) / "play_by_play_2025.parquet"
    assert cached.path.read_bytes() == data
    assert not cached.path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert list((paths.raw / ".staging").iterdir()) == []
    assert cached.summary.rows == 2


def test_cached_bytes_are_reused_without_downloading(paths, frozen_clock) -> None:
    data = tiny_parquet()
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    client = HttpClient(transport, frozen_clock)
    download_asset(client, asset, paths.raw)
    before = len(transport.requests)
    download_asset(client, asset, paths.raw)
    assert len(transport.requests) == before


def _assert_nothing_promoted(paths: ArchivePaths) -> None:
    promoted = [p for p in paths.raw.rglob("*") if p.is_file() and ".staging" not in p.parts]
    assert promoted == []
    assert list((paths.raw / ".staging").iterdir()) == []


def test_html_response_is_rejected(paths, frozen_clock) -> None:
    page = b"<!DOCTYPE html><html><body>Sign in</body></html>"
    transport = FakeTransport()
    asset = _asset(transport, page, frozen_clock)
    signed = next(u for u in transport.routes if u.startswith(ASSET_HOST))
    transport.add(signed, (200, {"content-type": "text/html; charset=utf-8"}, page))
    with pytest.raises(IntegrityError, match="web page"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    _assert_nothing_promoted(paths)


def test_html_body_with_binary_content_type_is_rejected(paths, frozen_clock) -> None:
    page = b"  <html><body>Rate limited</body></html>"
    transport = FakeTransport()
    asset = _asset(transport, page, frozen_clock)
    with pytest.raises(IntegrityError, match="web page"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    _assert_nothing_promoted(paths)


def test_bad_parquet_framing_is_rejected(paths, frozen_clock) -> None:
    data = b"PAR1" + b"\x00" * 64
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    with pytest.raises(IntegrityError, match="framing"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    _assert_nothing_promoted(paths)


def test_corrupt_parquet_metadata_is_rejected(paths, frozen_clock) -> None:
    good = tiny_parquet()
    data = good[:4] + b"\xff" * (len(good) - 12) + good[-8:]
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    with pytest.raises(IntegrityError, match="unreadable Parquet metadata"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    _assert_nothing_promoted(paths)


def test_declared_size_above_cap_is_refused_before_download(paths, frozen_clock) -> None:
    data = tiny_parquet()
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    count = len(transport.requests)
    with pytest.raises(IntegrityError, match="cap"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw, max_bytes=16)
    assert len(transport.requests) == count


def test_stream_beyond_cap_is_aborted(paths, frozen_clock) -> None:
    data = tiny_parquet()
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    signed = next(u for u in transport.routes if u.startswith(ASSET_HOST))
    transport.add(signed, (200, {"content-type": "application/octet-stream"}, data + data))
    with pytest.raises(IntegrityError, match="exceeded"):
        download_asset(
            HttpClient(transport, frozen_clock), asset, paths.raw, max_bytes=len(data) + 10
        )
    _assert_nothing_promoted(paths)


def test_published_digest_mismatch_is_rejected(paths, frozen_clock) -> None:
    data = tiny_parquet(1)
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    signed = next(u for u in transport.routes if u.startswith(ASSET_HOST))
    swapped = tiny_parquet(3)
    assert len(swapped) == len(data)
    transport.add(signed, (200, {"content-length": str(len(swapped))}, swapped))
    with pytest.raises(IntegrityError, match="published digest"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    _assert_nothing_promoted(paths)


def test_size_mismatch_against_release_metadata_is_rejected(paths, frozen_clock) -> None:
    data = tiny_parquet()
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock, digest=False)
    signed = next(u for u in transport.routes if u.startswith(ASSET_HOST))
    transport.add(signed, (200, {}, data[:-1]))
    with pytest.raises(IntegrityError, match="release lists"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    transport.add(signed, (200, {"content-length": str(len(data) + 1)}, data))
    with pytest.raises(IntegrityError, match="Content-Length"):
        download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)


def test_interrupted_download_is_retried(paths, frozen_clock) -> None:
    data = tiny_parquet()
    transport = FakeTransport()
    asset = _asset(transport, data, frozen_clock)
    signed = next(u for u in transport.routes if u.startswith(ASSET_HOST))

    class Broken(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise TimeoutError("read timed out")

    transport.add(
        signed,
        lambda url: Response(200, {}, Broken(data), url),
        (200, {"content-length": str(len(data))}, data),
    )
    cached = download_asset(HttpClient(transport, frozen_clock), asset, paths.raw)
    assert cached.sha256 == sha(data)
    assert frozen_clock.sleeps == [2.0]


# --------------------------------------------------------------------------------------------
# Rights
# --------------------------------------------------------------------------------------------


def test_parse_seasons() -> None:
    assert parse_seasons("2025", "espn") == [2025]
    assert parse_seasons("2019-2021,2025", "espn") == [2019, 2020, 2021, 2025]
    assert parse_seasons(" 2023 , 2023 ", "espn") == [2023]
    for bad in ("2025-2019", "25", "2001", "2019-2027", "abc", "", "2019;2020"):
        with pytest.raises(InvalidRequestError):
            parse_seasons(bad, "espn")
    assert parse_seasons("1997", "stats") == [1997]


def test_fetch_requires_a_recorded_research_basis(paths, github, frozen_clock) -> None:
    with pytest.raises(NotApprovedError, match="no recorded basis"):
        record(paths, github, frozen_clock)
    assert github.requests == []
    assert not paths.lock.exists()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"status": "prohibited"}, "prohibited"),
        ({"status": "unknown"}, "no recorded basis"),
        ({"seasons": [2024]}, "outside the recorded"),
        ({"expires_on": "2026-12-01"}, "expired"),
    ],
)
def test_rights_that_do_not_allow_block_fetch(paths, github, frozen_clock, overrides, message):
    allow_research(paths, **overrides)
    with pytest.raises(NotApprovedError, match=message):
        record(paths, github, frozen_clock)
    assert github.requests == []


def test_rights_are_per_provider_and_use(paths) -> None:
    allow_research(paths)
    allow_research(paths, use="display", status="prohibited")
    assert (
        require_rights(paths.rights, "espn", "research", 2025, date(2026, 12, 22)).status
        == "allowed"
    )
    with pytest.raises(NotApprovedError):
        require_rights(paths.rights, "espn", "display", 2025, date(2026, 12, 22))
    with pytest.raises(NotApprovedError):
        require_rights(paths.rights, "stats", "research", 2025, date(2026, 12, 22))


def test_invalid_rights_record_is_rejected(paths) -> None:
    with pytest.raises(ValueError, match="sorted and unique"):
        allow_research(paths, seasons=[2025, 2024])
    with pytest.raises(ValueError, match="basis"):
        allow_research(paths, basis="ok")
    paths.rights.write_text('{"rights_version": 1, "records": [{"provider": "espn"}]}')
    with pytest.raises(IntegrityError, match="rights file"):
        require_rights(paths.rights, "espn", "research", 2025, date(2026, 12, 22))


# --------------------------------------------------------------------------------------------
# Lock, cache and locked modes
# --------------------------------------------------------------------------------------------


def test_record_lock_writes_stable_routes_and_digests(paths, github, frozen_clock, season_files):
    allow_research(paths)
    outcomes = record(paths, github, frozen_clock)
    assert [(o.role, o.status) for o in outcomes] == [
        ("schedule", "downloaded"),
        ("plays", "downloaded"),
    ]
    text = paths.lock.read_text()
    assert "release-assets" not in text
    assert "sig=" not in text
    lock = read_lock(paths.lock)
    plays = lock[("espn", 2025, "plays")]
    assert plays.sha256 == sha(season_files["plays"])
    assert plays.published_sha256 == plays.sha256
    assert plays.requested_url == PRESETS[("espn", "plays")].url(2025)
    assert plays.fetched_utc == "2026-12-22T12:00:00Z"
    assert plays.permitted_use.startswith("research: Fixture basis")
    assert plays.license_url.endswith("DATA-USE.md")
    assert plays.rows == pq.read_metadata(io.BytesIO(season_files["plays"])).num_rows
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n", "canonical"


def test_offline_verification_uses_no_network(paths, github, frozen_clock) -> None:
    allow_research(paths)
    record(paths, github, frozen_clock)
    outcomes = fetch_locked("espn", 2025, mode="offline", paths=paths, clock=frozen_clock)
    assert [o.status for o in outcomes] == ["verified", "verified"]


def test_offline_detects_tampered_bytes(paths, github, frozen_clock) -> None:
    allow_research(paths)
    outcomes = record(paths, github, frozen_clock)
    target = outcomes[1].path
    target.chmod(0o644)
    target.write_bytes(target.read_bytes()[:-1] + b"X")
    with pytest.raises(IntegrityError, match=r"SHA-256|size|framing"):
        fetch_locked("espn", 2025, mode="offline", paths=paths, clock=frozen_clock)


def test_offline_reports_missing_cache_as_unavailable(paths, github, frozen_clock) -> None:
    allow_research(paths)
    outcomes = record(paths, github, frozen_clock)
    outcomes[0].path.unlink()
    with pytest.raises(SourceUnavailableError, match="not in the local cache"):
        fetch_locked("espn", 2025, mode="offline", paths=paths, clock=frozen_clock)


def test_offline_without_lock_is_unavailable(paths, frozen_clock) -> None:
    allow_research(paths)
    with pytest.raises(SourceUnavailableError, match="record-lock"):
        fetch_locked("espn", 2025, mode="offline", paths=paths, clock=frozen_clock)


def test_schema_drift_against_the_lock_is_detected(paths, github, frozen_clock) -> None:
    allow_research(paths)
    record(paths, github, frozen_clock)
    lock = read_lock(paths.lock)
    entry = lock[("espn", 2025, "plays")]
    lock[entry.key] = entry.model_copy(update={"schema_fingerprint": "0" * 64})
    write_lock(paths.lock, lock.values())
    with pytest.raises(IntegrityError, match="schema fingerprint"):
        fetch_locked("espn", 2025, mode="offline", paths=paths, clock=frozen_clock)


def test_rerecording_an_unchanged_asset_leaves_the_lock_alone(paths, github, frozen_clock):
    allow_research(paths)
    record(paths, github, frozen_clock)
    before = paths.lock.read_bytes()
    frozen_clock.advance(3600)
    outcomes = record(paths, github, frozen_clock)
    assert [o.status for o in outcomes] == ["cached", "cached"]
    assert paths.lock.read_bytes() == before


def test_record_lock_restores_missing_cache_from_identical_upstream(paths, github, frozen_clock):
    allow_research(paths)
    first = record(paths, github, frozen_clock)
    first[1].path.unlink()
    outcomes = record(paths, github, frozen_clock)
    assert [o.status for o in outcomes] == ["cached", "restored"]


def test_changed_upstream_is_refused_without_accept_change(
    paths, github, frozen_clock, season_files
):
    allow_research(paths)
    record(paths, github, frozen_clock)
    before = paths.lock.read_bytes()
    changed = plays_bytes(fictional_games()[:2])
    publish(github, "plays", changed, asset_id=303, updated="2026-12-21T08:00:00Z", signature="s2")
    with pytest.raises(IntegrityError, match="changed upstream") as excinfo:
        record(paths, github, frozen_clock)
    assert "asset id: 202 -> 303" in str(excinfo.value)
    assert paths.lock.read_bytes() == before


def test_accept_change_replaces_the_entry_and_keeps_history(paths, github, frozen_clock):
    allow_research(paths)
    record(paths, github, frozen_clock)
    old = read_lock(paths.lock)[("espn", 2025, "plays")]
    changed = plays_bytes(fictional_games()[:2])
    publish(github, "plays", changed, asset_id=303, updated="2026-12-21T08:00:00Z", signature="s2")
    outcomes = record(paths, github, frozen_clock, accept_change=True)
    assert outcomes[1].status == "changed"
    assert read_lock(paths.lock)[("espn", 2025, "plays")].sha256 == sha(changed)
    history = [json.loads(line) for line in paths.history.read_text().splitlines()]
    assert history[0]["entry"]["sha256"] == old.sha256
    assert (paths.raw / old.sha256 / old.filename).is_file(), "old bytes stay in the cache"


def test_locked_mode_serves_last_good_bytes_when_upstream_changes(paths, github, frozen_clock):
    allow_research(paths)
    record(paths, github, frozen_clock)
    before = paths.lock.read_bytes()
    changed = plays_bytes(fictional_games()[:2])
    publish(github, "plays", changed, asset_id=303, updated="2026-12-21T08:00:00Z", signature="s2")
    client = HttpClient(github, frozen_clock)
    outcomes = fetch_locked(
        "espn", 2025, mode="locked", paths=paths, client=client, clock=frozen_clock
    )
    assert [o.status for o in outcomes] == ["verified", "verified"]
    assert outcomes[1].notes
    assert "locked bytes kept" in outcomes[1].notes[0]
    assert paths.lock.read_bytes() == before


def test_locked_mode_cannot_reproduce_missing_bytes_after_upstream_change(
    paths, github, frozen_clock
):
    allow_research(paths)
    first = record(paths, github, frozen_clock)
    first[1].path.unlink()
    publish(github, "plays", plays_bytes(fictional_games()[:2]), asset_id=303, signature="s2")
    client = HttpClient(github, frozen_clock)
    with pytest.raises(SourceUnavailableError, match="cannot be reproduced"):
        fetch_locked("espn", 2025, mode="locked", paths=paths, client=client, clock=frozen_clock)


def test_locked_mode_restores_missing_bytes_from_unchanged_upstream(paths, github, frozen_clock):
    allow_research(paths)
    first = record(paths, github, frozen_clock)
    first[0].path.unlink()
    client = HttpClient(github, frozen_clock)
    outcomes = fetch_locked(
        "espn", 2025, mode="locked", paths=paths, client=client, clock=frozen_clock
    )
    assert [o.status for o in outcomes] == ["restored", "verified"]


def test_damaged_lock_file_is_an_integrity_error(paths, frozen_clock) -> None:
    allow_research(paths)
    paths.lock.write_text('{"lock_version": 1, "entries": [{"provider": "espn", "extra": 1}]}')
    with pytest.raises(IntegrityError, match="lock file"):
        fetch_locked("espn", 2025, mode="offline", paths=paths, clock=frozen_clock)


def test_lock_entry_rejects_non_preset_routes(paths, github, frozen_clock) -> None:
    allow_research(paths)
    record(paths, github, frozen_clock)
    document = json.loads(paths.lock.read_text())
    document["entries"][0]["requested_url"] = f"{ASSET_HOST}/x?sig=expiring"
    paths.lock.write_text(json.dumps(document))
    with pytest.raises(IntegrityError, match="lock file"):
        read_lock(paths.lock)


# --------------------------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------------------------


def test_parse_linescores_accepts_the_observed_legacy_shape() -> None:
    text = (
        "[{'value': 21.0, 'displayValue': '21', 'period': 1}\n"
        " {'value': 17.0, 'displayValue': '17', 'period': 2}\n"
        " {'value': 24.0, 'displayValue': '24', 'period': 3}\n"
        " {'value': 24.0, 'displayValue': '24', 'period': 4}]"
    )
    assert parse_linescores(text) == (21, 17, 24, 24)
    assert parse_linescores("[{'value': 9.0, 'displayValue': '9', 'period': 1}]") == (9,)
    assert parse_linescores("[]") == ()


def test_parse_linescores_accepts_the_other_verified_seasons() -> None:
    float_periods = (
        "[{'value': 20.0, 'displayValue': '20', 'period': 1.0}\n"
        " {'value': 14.0, 'displayValue': '14', 'period': 2.0}]"
    )
    assert parse_linescores(float_periods) == (20, 14)
    positional = "[{'value': 17.0} {'value': 22.0} {'value': 21.0} {'value': 20.0}]"
    assert parse_linescores(positional) == (17, 22, 21, 20)
    wrapped = "[{'value': 17.0} {'value': 22.0} {'value': 19.0} {'value': 20.0}\n {'value': 11.0}]"
    assert parse_linescores(wrapped) == (17, 22, 19, 20, 11)


def test_parse_linescores_accepts_strict_json() -> None:
    text = '[{"value": 20, "displayValue": "20", "period": 1}, {"value": 18.0, "period": 2}]'
    assert parse_linescores(text) == (20, 18)


@pytest.mark.parametrize(
    "text",
    [
        "__import__('os').system('echo hi')",
        "[{'value': 21.0, 'displayValue': '20', 'period': 1}]",
        "[{'value': 21.0, 'displayValue': '21', 'period': 2}]",
        "[{'value': 21.5, 'displayValue': '21', 'period': 1}]",
        "[{'value': 21.0, 'displayValue': '21', 'period': 1.5}]",
        "[{'value': 21.0}, {'value': 20.0}]",
        "[{'value': 21.0}{'value': 20.0}]",
        "[{'value': 921.0}]",
        "[{'value': 21.0, 'displayValue': '21', 'period': 1}, "
        "{'value': 3.0, 'displayValue': '3', 'period': 2}]",
        '[{"value": -1, "period": 1}]',
        '[{"value": 10, "period": 1}, {"value": 10, "period": 3}]',
        "[" + "{'value': 1.0, 'displayValue': '1', 'period': 1}\n" * 400 + "]",
        None,
        21,
    ],
)
def test_parse_linescores_rejects_anything_unverified(text: object) -> None:
    with pytest.raises(LinescoreError):
        parse_linescores(text)


@pytest.mark.parametrize(
    ("text", "form", "millis"),
    [
        ("10:00", "M:SS", 600_000),
        ("9:08", "M:SS", 548_000),
        ("0:59.9", "M:SS.f", 59_900),
        ("1:00.25", "M:SS.f", 60_250),
        ("0:3.1", "0:S.f", 3_100),
        ("0:0.0", "0:S.f", 0),
        ("5:00", "M:SS", 300_000),
    ],
)
def test_classify_clock_uses_exact_integer_milliseconds(text: str, form: str, millis: int) -> None:
    assert classify_clock(text) == (form, millis)


@pytest.mark.parametrize(
    "text", ["1:60", "0:3", "3.1", "-0:01", "1:5.0", "PT08M12.00S", "", None, 548]
)
def test_classify_clock_rejects_unverified_grammar(text: object) -> None:
    assert classify_clock(text) is None


# --------------------------------------------------------------------------------------------
# Profiling
# --------------------------------------------------------------------------------------------


def test_profile_reports_the_observed_hazards(paths, github, frozen_clock) -> None:
    allow_research(paths)
    record(paths, github, frozen_clock)
    count = len(github.requests)
    profile = profile_season("espn", 2025, paths=paths, clock=frozen_clock)
    assert len(github.requests) == count, "profiling never touches the network"
    assert profile.drift == ()
    schedule, plays, rec = (profile.metrics[k] for k in ("schedule", "plays", "reconciliation"))

    assert schedule["games"] == 4
    assert schedule["regular_season_scope_games"] == 2
    assert schedule["excluded_from_scope_within_regular_type"] == {"ALLSTAR": 1}
    assert schedule["regular_season_scope_overtime_games"] == 1
    assert schedule["linescores_parsed"] == 4
    assert schedule["linescore_sums_match_totals"] == 4

    assert plays["duplicate_game_play_id_rows"] == 0
    assert plays["game_play_number_contiguous_games"] == 4
    assert plays["order_checks"]["game_play_number"] == {"clean": 4}
    assert plays["clock_rows_by_form"]["0:S.f"] >= 1
    assert plays["clock_unparsed_examples"] == []
    assert plays["same_clock_groups_scoring_both_sides"] == 2
    assert plays["games_with_opposite_side_order_disagreement"] == ["1003"]
    assert plays["scope_games_with_opposite_side_order_disagreement"] == ["1003"]
    assert plays["scoring_sequence_differs_gpn_vs_order_index"] == ["1003"]
    assert plays["games_with_extra_end_game_rows"] == ["1003"]
    assert plays["excluded_columns_present"]["betting"] == ["game_spread"]
    assert "text" in plays["excluded_columns_present"]["narrative and coordinates"]

    assert rec["joined_games"] == 4
    assert rec["final_totals_exact"] == 4
    assert rec["period_increments_exact"] == 4
    assert rec["end_period_rows_equal_periods"] == 4
    assert rec["scope_games_exact"] == 2

    sample = profile.metrics["sample"]
    assert sample["game_id"] == "1001"
    assert len(sample["rows"]) == 6
    assert set(sample["rows"][0]) <= {
        "game_play_number",
        "order_index",
        "period_number",
        "clock_display_value",
        "type_text",
        "scoring_play",
        "score_value",
    }
    assert any("type_abbreviation" in f for f in profile.findings)
    assert any("0:S.f" in f for f in profile.findings)
    assert plays["kinds_with_control_characters"] == [repr("Bad Pass\nTurnover")]
    assert any("control characters" in f for f in profile.findings)
    json.dumps(profile.metrics)  # metrics must stay JSON-serializable


def test_profile_reports_drift_and_cli_exits_4(paths, frozen_clock) -> None:
    games = fictional_games()
    transport = FakeTransport()
    publish(transport, "schedule", schedule_bytes(games))
    publish(transport, "plays", plays_bytes(games, drop="scoring_play"))
    allow_research(paths)
    record(paths, transport, frozen_clock)
    out, err = io.StringIO(), io.StringIO()
    code = main(
        [
            "--private-dir",
            str(paths.private_dir),
            "inspect",
            "--provider",
            "espn",
            "--season",
            "2025",
        ],
        clock=frozen_clock,
        out=out,
        err=err,
    )
    assert code == 4
    assert "required column scoring_play is missing" in out.getvalue()
    assert (paths.profiles / "espn_2025.json").is_file(), "findings are saved before stopping"


# --------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------


def run(paths: ArchivePaths, *args: str, transport=None, clock=None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["--private-dir", str(paths.private_dir), *args],
        transport=transport,
        clock=clock,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize(
    "args",
    [
        ["fetch", "--provider", "kaggle", "--season", "2025", "--record-lock"],
        ["fetch", "--provider", "espn", "--season", "1990", "--record-lock"],
        ["fetch", "--provider", "espn", "--season", "2025"],
        ["fetch", "--provider", "espn", "--season", "2025", "--record-lock", "--locked"],
        ["fetch", "--provider", "espn", "--season", "2025", "--record-lock", "--offline"],
        ["fetch", "--provider", "espn", "--season", "2025", "--locked", "--accept-change"],
        ["fetch", "--provider", "espn", "--season", "twenty", "--locked"],
        ["inspect", "--provider", "espn", "--season", "2025", "--show-period", "x:1"],
        ["rights", "--provider", "espn", "--use", "research"],
        [
            "rights",
            "--provider",
            "espn",
            "--use",
            "research",
            "--status",
            "allowed",
            "--seasons",
            "2025-2019",
            "--basis",
            "long enough basis",
            "--reviewer",
            "R",
        ],
        ["unknown-command"],
    ],
)
def test_cli_rejects_invalid_input_with_exit_2(paths, frozen_clock, args) -> None:
    code, _out, _err = run(paths, *args, transport=FakeTransport(), clock=frozen_clock)
    assert code == 2


def test_cli_fetch_without_rights_exits_3(paths, github, frozen_clock) -> None:
    code, _out, err = run(
        paths,
        "fetch",
        "--provider",
        "espn",
        "--season",
        "2025",
        "--record-lock",
        transport=github,
        clock=frozen_clock,
    )
    assert code == 3
    assert "python -m gameday.cli rights" in err


def test_cli_end_to_end_rights_fetch_verify_inspect(paths, github, frozen_clock, season_files):
    code, out, _ = run(
        paths,
        "rights",
        "--provider",
        "espn",
        "--use",
        "research",
        "--status",
        "allowed",
        "--seasons",
        "2025",
        "--basis",
        "Private research permitted by the data-use statement",
        "--reviewer",
        "Fixture Reviewer",
        clock=frozen_clock,
    )
    assert code == 0
    assert "recorded espn research = allowed" in out
    code, out, _ = run(paths, "rights", "--show", clock=frozen_clock)
    assert code == 0
    assert "reviewed 2026-12-22" in out

    code, out, _ = run(
        paths,
        "fetch",
        "--provider",
        "espn",
        "--season",
        "2025",
        "--record-lock",
        transport=github,
        clock=frozen_clock,
    )
    assert code == 0
    assert sha(season_files["plays"]) in out
    assert "published digest matches" in out
    assert "credit: Data: SportsDataverse" in out

    offline = FakeTransport()
    code, out, _ = run(
        paths,
        "fetch",
        "--provider",
        "espn",
        "--season",
        "2025",
        "--locked",
        "--offline",
        transport=offline,
        clock=frozen_clock,
    )
    assert code == 0
    assert out.count("verified") == 2
    assert offline.requests == []

    code, out, _ = run(
        paths,
        "inspect",
        "--provider",
        "espn",
        "--season",
        "2025",
        "--show-period",
        "1003:4",
        clock=frozen_clock,
    )
    assert code == 0
    assert "regular-season scope (type 2, STD) 2 games" in out
    assert "game 1003 period 4" in out
    assert "Free Throw - Technical" in out
    assert " = " in out
    assert "profile saved" in out
    code, out, _ = run(
        paths,
        "inspect",
        "--provider",
        "espn",
        "--season",
        "2025",
        "--show-period",
        "1001:1",
        clock=frozen_clock,
    )
    assert code == 0
    assert "Bad Pass Turnover" in out, "listing normalises embedded newlines"


def test_cli_tampered_cache_exits_4(paths, github, frozen_clock) -> None:
    allow_research(paths)
    outcomes = record(paths, github, frozen_clock)
    outcomes[0].path.chmod(0o644)
    outcomes[0].path.write_bytes(b"PAR1" + b"0" * 40 + b"PAR1")
    code, _out, err = run(
        paths,
        "fetch",
        "--provider",
        "espn",
        "--season",
        "2025",
        "--locked",
        "--offline",
        clock=frozen_clock,
    )
    assert code == 4
    assert "error:" in err


# --------------------------------------------------------------------------------------------
# Private historical evidence (deselected in CI; BLOCKED when inputs are absent)
# --------------------------------------------------------------------------------------------

# Digests of the 2025 ESPN files as read on 2026-12-22.
VERIFIED_2025 = {
    "plays": "0fc93f8ec39e0b3bde173cd8fed76fdc48aacde52303e867d53543aaecdf7717",
    "schedule": "c7cc5144a0d4bd84ddd22576930e178a47f81d9570802b2b23823e63ad9a333a",
}


@pytest.mark.historical
def test_private_lock_verifies_and_profiles(historical_inputs: Path) -> None:
    paths = ArchivePaths(historical_inputs)
    lock = read_lock(paths.lock)
    assert lock, "the private lock lists no assets"
    seasons = sorted({(provider, season) for provider, season, _role in lock})
    for provider, season in seasons:
        outcomes = fetch_locked(provider, season, mode="offline", paths=paths)
        assert {o.role for o in outcomes} == {"schedule", "plays"}
    if ("espn", 2025) not in seasons:
        pytest.skip("BLOCKED: no locked ESPN 2025 files to profile")
    profile = profile_season("espn", 2025, paths=paths)
    assert profile.drift == ()
    rec = profile.metrics["reconciliation"]
    assert rec["scope_games_with_plays"] > 0
    digests = {f.role: f.sha256 for f in profile.files}
    if digests == VERIFIED_2025:
        schedule, plays = profile.metrics["schedule"], profile.metrics["plays"]
        assert schedule["games"] == 312
        assert schedule["regular_season_scope_games"] == 286
        assert schedule["excluded_from_scope_within_regular_type"] == {"ALLSTAR": 1, "CC": 1}
        assert plays["rows"] == 121_342
        assert plays["games_with_opposite_side_order_disagreement"] == ["401736262"]
        assert rec["final_totals_exact"] == 312
        assert rec["period_increments_exact"] == 312
