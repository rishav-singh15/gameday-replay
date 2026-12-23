"""HTTP API contract: examples, strictness, errors, limits and agreement with the dashboard."""

from __future__ import annotations

import ast
import io
import json
import logging
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from api import schemas
from api.main import SOURCE_LINK, Bundle, TokenBucket, create_app
from gameday.build import descriptor_path
from gameday.config import REPO_ROOT, Settings
from gameday.domain import PickStatus, ReasonCode
from gameday.service import Service
from gameday.store import SnapshotError, SnapshotStore

GUIDE = (REPO_ROOT / "docs" / "api.md").read_text(encoding="utf-8")
STATE = "/v1/games/syn-1/state"
PATHS = (
    "/v1/health",
    "/v1/games",
    "/v1/games/syn-1/preview?v=demo1",
    "/v1/games/syn-1/state?v=demo1&at=18",
    "/v1/games/syn-1/events?v=demo1&at=18",
    "/v1/games/syn-1/picks?v=demo1&at=18",
    "/v1/games/syn-1/report?v=demo1&at=410",
)


@pytest.fixture
def client(service: Service) -> Iterator[TestClient]:
    with TestClient(create_app(Settings(), get_service=lambda: service)) as opened:
        yield opened


def error(response: object, status: int, code: str) -> str:
    """Check the shared envelope and return its message."""
    assert response.status_code == status, response.text
    body = response.json()
    assert list(body) == ["error"]
    assert set(body["error"]) == {"code", "message", "request_id"}
    assert body["error"]["code"] == code
    assert re.fullmatch(r"req-[0-9a-f]{12}", body["error"]["request_id"])
    assert response.headers["cache-control"] == "no-store"
    return body["error"]["message"]


# --------------------------------------------------------------------------------------------
# Contract
# --------------------------------------------------------------------------------------------


def documented_examples() -> list[tuple[str, object]]:
    pairs = re.findall(r"`GET (/v1/\S+)`\n\n```json\n(.+?)\n```", GUIDE, flags=re.DOTALL)
    return [(path, json.loads(body)) for path, body in pairs]


def test_the_guide_covers_every_path() -> None:
    covered = {
        re.sub(r"/syn-1/", "/{g}/", urlsplit(path).path) for path, _ in documented_examples()
    }
    assert covered == set(create_app(Settings()).openapi()["paths"])


@pytest.mark.parametrize(("path", "body"), documented_examples())
def test_documented_examples_are_the_real_responses(
    client: TestClient, path: str, body: object
) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == body
    assert list(response.json()) == list(body)  # type: ignore[call-overload]
    assert response.headers["x-gameday-mode"] == "synthetic"
    assert response.headers["cache-control"] == "no-store"
    assert "link" not in response.headers


def test_the_guide_walkthrough_runs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    program = re.search(r"```python\n(.+?)\n```", GUIDE, flags=re.DOTALL)
    assert program is not None
    seen: list[str] = []

    def urlopen(url: str) -> io.BytesIO:
        seen.append(url.removeprefix("http://127.0.0.1:8000"))
        return io.BytesIO(client.get(seen[-1]).content)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    exec(compile(ast.parse(program[1]), "docs/api.md", "exec"), {})  # noqa: S102 - our own page
    printed = capsys.readouterr().out
    assert "Who wins, including overtime?" in printed
    assert "[18, 21]" in printed
    assert "Harbor finished ahead 78–74." in printed
    cursors = [int(m[1]) for url in seen if (m := re.search(r"/state\?.*at=(\d+)", url))]
    assert cursors == list(range(411))


def test_openapi_names_required_parameters_and_shared_errors() -> None:
    document = create_app(Settings()).openapi()
    parameters = {
        path: {
            (p["name"], p["in"], p["required"], p["schema"].get("default"))
            for p in item["get"].get("parameters", [])
        }
        for path, item in document["paths"].items()
    }
    game, version, at = ("g", "path", True, None), ("v", "query", True, None), (
        "at", "query", True, None,
    )  # fmt: skip
    assert parameters == {
        "/v1/health": set(),
        "/v1/games": {("offset", "query", False, 0), ("limit", "query", False, 10)},
        "/v1/games/{g}/preview": {game, version},
        "/v1/games/{g}/state": {game, version, at},
        "/v1/games/{g}/events": {
            game, version, at, ("after", "query", False, 0), ("limit", "query", False, 25),
        },
        "/v1/games/{g}/picks": {game, version, at},
        "/v1/games/{g}/report": {game, version, at},
    }  # fmt: skip
    for item in document["paths"].values():
        assert list(item) == ["get"]
        for status, response in item["get"]["responses"].items():
            reference = response["content"]["application/json"]["schema"]["$ref"]
            if status != "200":
                assert reference == "#/components/schemas/ErrorDocument"
    listed = document["components"]["schemas"]
    assert set(listed["PickStatus"]["enum"]) == {status.value for status in PickStatus}
    assert set(listed["ReasonCode"]["enum"]) == {reason.value for reason in ReasonCode}
    assert "HTTPValidationError" not in listed
    for schema in listed.values():
        if schema.get("type") == "object":
            assert set(schema["required"]) == set(schema["properties"])


def test_responses_that_grow_a_field_are_refused(service: Service) -> None:
    document = {**service.health_document(), "extra": 1}
    with pytest.raises(ValueError, match="Extra inputs"):
        schemas.HealthDocument.model_validate(document)
    with pytest.raises(ValueError, match="valid integer"):
        schemas.GamesDocument.model_validate({"snapshot": "s", "items": [], "next_offset": "1"})


# --------------------------------------------------------------------------------------------
# Strict requests
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["", " 18", "+18", "-1", "018", "18.0", "1e1", "0x12", "१८", "18a", "9999999", "null"]
)
def test_cursors_must_be_canonical(client: TestClient, value: str) -> None:
    response = client.get(STATE, params={"v": "demo1", "at": value})
    message = error(response, 422, "INVALID_REQUEST")
    assert message == "at must be a whole number written with digits only, such as 18."


@pytest.mark.parametrize(
    ("path", "message"),
    [
        (f"{STATE}?v=demo1", "at is required."),
        (f"{STATE}?at=1", "v is required."),
        (f"{STATE}?v=demo1&at=1501", "at must be 1500 or less."),
        (f"{STATE}?v=demo1&at=1&at=2", "Give each parameter once."),
        (f"{STATE}?v=demo1&at=1&At=2", "This path does not take one of those parameters."),
        ("/v1/health?verbose=1", "This path does not take one of those parameters."),
        ("/v1/games?limit=0", "limit must be 1 or more."),
        ("/v1/games?limit=26", "limit must be 25 or less."),
        ("/v1/games/syn-1/events?v=demo1&at=5&limit=101", "limit must be 100 or less."),
        (f"{STATE}?v=a%20b&at=1", "v takes 1 to 64 letters, digits, hyphens or underscores."),
        ("/v1/games/a%2Eb/state?v=demo1&at=1",
         "g takes 1 to 64 letters, digits, hyphens or underscores."),
        (f"/v1/games/{'x' * 65}/state?v=demo1&at=1",
         "g takes 1 to 64 letters, digits, hyphens or underscores."),
        (f"{STATE}?v=demo1&at=1&x={'y' * 300}", "That query is too long."),
    ],
)  # fmt: skip
def test_bad_requests_name_the_rule(client: TestClient, path: str, message: str) -> None:
    assert error(client.get(path), 422, "INVALID_REQUEST") == message


def test_errors_never_echo_input(client: TestClient) -> None:
    marker = "zzUNSAFEzz"
    for path in (
        f"{STATE}?v={marker}%3Cb%3E&at=1",
        f"{STATE}?v=demo1&at={marker}",
        f"{STATE}?v=demo1&at=1&{marker}=1",
        f"/v1/games/{marker}/state?v=demo1&at=1",
        f"/v1/{marker}",
    ):
        response = client.get(path)
        assert response.status_code in (404, 422)
        assert marker not in response.text


def test_unknown_games_versions_and_cursors(client: TestClient) -> None:
    error(client.get("/v1/games/syn-9/state?v=demo1&at=1"), 404, "GAME_NOT_FOUND")
    error(client.get(f"{STATE}?v=demo0&at=1"), 409, "SNAPSHOT_CHANGED")
    for name in ("state", "picks", "events", "report"):
        beyond = client.get(f"/v1/games/syn-1/{name}?v=demo1&at=411")
        far = client.get(f"/v1/games/syn-1/{name}?v=demo1&at=1500")
        first, second = (error(r, 422, "CURSOR_OUT_OF_RANGE") for r in (beyond, far))
        assert first == second
        assert not re.search(r"\d", first)


def test_the_report_stays_locked_until_the_last_event(client: TestClient) -> None:
    for cursor in (0, 18, 409):
        response = client.get(f"/v1/games/syn-1/report?v=demo1&at={cursor}")
        assert error(response, 409, "REPORT_LOCKED") == "Continue the replay to see the report."


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_only_get_exists(client: TestClient, method: str) -> None:
    for path in PATHS:
        response = client.request(method, path)
        assert response.status_code == 405
        assert response.headers["allow"] == "GET"
        if method != "HEAD":
            error(response, 405, "METHOD_NOT_ALLOWED")


def test_unknown_paths_and_browser_origins(client: TestClient) -> None:
    for path in ("/", "/v1", "/v1/games/", "/v2/games", "/redoc"):
        error(client.get(path), 404, "NOT_FOUND")
    crossed = client.get("/v1/health", headers={"Origin": "https://example.org"})
    assert crossed.status_code == 200
    assert not [name for name in crossed.headers if name.startswith("access-control")]
    assert "set-cookie" not in crossed.headers


# --------------------------------------------------------------------------------------------
# Paging and parity
# --------------------------------------------------------------------------------------------


def test_event_pages_join_up_and_stop_at_the_cursor(client: TestClient) -> None:
    seen, after = [], 0
    while True:
        page = client.get(
            "/v1/games/syn-1/events", params={"v": "demo1", "at": 230, "after": after, "limit": 100}
        ).json()
        seen += [item["seq"] for item in page["items"]]
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert seen == list(range(1, 231))
    empty = client.get("/v1/games/syn-1/events?v=demo1&at=0").json()
    assert empty["items"] == []
    assert empty["next_after"] is None
    last = client.get("/v1/games/syn-1/events?v=demo1&at=410&after=409").json()
    assert [item["kind"] for item in last["items"]] == ["FINAL"]
    assert last["next_after"] is None


def test_game_pages_cover_the_catalog_once(client: TestClient) -> None:
    first = client.get("/v1/games?limit=1").json()
    second = client.get(f"/v1/games?limit=1&offset={first['next_offset']}").json()
    assert [first["items"][0]["id"], second["items"][0]["id"]] == ["syn-1", "syn-2"]
    assert second["next_offset"] is None
    assert client.get("/v1/games?offset=2").json()["items"] == []


@pytest.mark.parametrize("game", ["syn-1", "syn-2"])
def test_both_front_ends_answer_alike(client: TestClient, service: Service, game: str) -> None:
    """The dashboard shows the service's documents, so equal documents mean equal front ends."""
    for cursor in range(0, 401, 25):
        query = f"v=demo1&at={cursor}"
        assert client.get(f"/v1/games/{game}/state?{query}").json() == service.state_document(
            game, "demo1", cursor
        )
        assert client.get(f"/v1/games/{game}/picks?{query}").json() == service.picks_document(
            game, "demo1", cursor
        )


# --------------------------------------------------------------------------------------------
# Availability, limits and logs
# --------------------------------------------------------------------------------------------


def _copy_bundle(tmp_path: Path) -> Path:
    copy = tmp_path / "demo.sqlite"
    shutil.copy(REPO_ROOT / "data" / "demo.sqlite", copy)
    shutil.copy(REPO_ROOT / "data" / "demo.json", descriptor_path(copy))
    return copy


class _Paths:
    """The parts of ``Settings`` that a bundle needs, pointed at a temporary copy."""

    def __init__(self, database: Path, mode: str = "synthetic") -> None:
        self.bundle_db_path = database
        self.bundle_descriptor_path = descriptor_path(database)
        self.mode = Settings(mode=mode).mode


def test_missing_data_answers_503_and_recovers(tmp_path: Path) -> None:
    database = _copy_bundle(tmp_path)
    bundle = Bundle(_Paths(database), lambda: date(2026, 12, 23))  # type: ignore[arg-type]
    with TestClient(create_app(Settings(), get_service=bundle)) as client:
        assert client.get("/v1/health").status_code == 200
        away = database.rename(tmp_path / "moved")
        for path in PATHS:
            if path != "/v1/games":  # the catalog is already in memory and stays correct
                error(client.get(path), 503, "UNAVAILABLE")
        away.rename(database)
        assert client.get("/v1/health").status_code == 200


@pytest.mark.parametrize("damage", ["mode", "bytes", "channel"])
def test_startup_refuses_a_bundle_that_does_not_match(tmp_path: Path, damage: str) -> None:
    database = _copy_bundle(tmp_path)
    if damage == "bytes":
        with database.open("ab") as stream:
            stream.write(b"\x00")
    elif damage == "channel":
        sidecar = descriptor_path(database)
        document = json.loads(sidecar.read_text(encoding="utf-8"))
        document["allowed_channels"].remove("api")
        sidecar.write_text(json.dumps(document), encoding="utf-8")
    paths = _Paths(database, "historical" if damage == "mode" else "synthetic")
    bundle = Bundle(paths, lambda: date(2026, 12, 23))  # type: ignore[arg-type]
    with (
        pytest.raises(SnapshotError),
        TestClient(create_app(Settings(), get_service=bundle)),
    ):
        pass


def test_permission_is_checked_again_when_the_day_changes(tmp_path: Path) -> None:
    database = _copy_bundle(tmp_path)
    sidecar = descriptor_path(database)
    document = json.loads(sidecar.read_text(encoding="utf-8"))
    sidecar.write_text(json.dumps({**document, "expires_on": "2026-12-23"}), encoding="utf-8")
    today = [date(2026, 12, 23)]
    bundle = Bundle(_Paths(database), lambda: today[0])  # type: ignore[arg-type]
    with TestClient(create_app(Settings(), get_service=bundle)) as client:
        assert client.get("/v1/games").status_code == 200
        assert bundle() is bundle()
        today[0] = date(2026, 12, 24)
        error(client.get("/v1/games"), 503, "UNAVAILABLE")


def test_a_hosted_process_limits_everybody_together(service: Service) -> None:
    now = [100.0]
    application = create_app(Settings(port=8000), get_service=lambda: service, clock=lambda: now[0])
    with TestClient(application) as client:
        answers = [client.get("/v1/games") for _ in range(21)]
        assert [r.status_code for r in answers] == [200] * 20 + [429]
        assert error(answers[-1], 429, "RATE_LIMITED")
        assert answers[-1].headers["retry-after"] == "1"
        assert client.get("/v1/health").status_code == 200
        now[0] += 0.11
        assert client.get("/v1/games").status_code == 200
        assert client.get("/v1/games").status_code == 429


def test_a_local_process_is_not_limited(client: TestClient) -> None:
    assert {client.get("/v1/games").status_code for _ in range(40)} == {200}


def test_token_bucket_never_saves_more_than_its_burst() -> None:
    now = [0.0]
    bucket = TokenBucket(10.0, 2, lambda: now[0])
    now[0] = 1_000.0
    assert [bucket.take() for _ in range(3)] == [0.0, 0.0, pytest.approx(0.1)]


def test_a_historical_build_credits_its_source(service: Service) -> None:
    application = create_app(Settings(mode="historical"), get_service=lambda: service)
    with TestClient(application) as client:
        headers = client.get("/v1/health").headers
    assert headers["x-gameday-mode"] == "historical"
    assert headers["link"] == SOURCE_LINK


def test_an_unexpected_failure_is_contained_and_logged_without_values(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("private detail")

    handler = Capture()
    logger = logging.getLogger("gameday.api")
    logger.addHandler(handler)
    monkeypatch.setattr(SnapshotStore, "read_range", explode)
    try:
        response = client.get(f"{STATE}?v=demo1&at=18", headers={"X-Secret": "hunter2"})
    finally:
        logger.removeHandler(handler)
    message = error(response, 500, "INTERNAL")
    assert "private detail" not in message
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["route"] == "/v1/games/{g}/state"
    assert entry["status"] == 500
    assert entry["reason"] == "INTERNAL"
    assert re.fullmatch(r"RuntimeError at test_api\.py:\d+", entry["detail"])
    assert entry["request_id"] == response.json()["error"]["request_id"]
    assert set(entry) == {
        "severity", "build", "component", "route", "status", "reason", "detail", "ms",
        "request_id",
    }  # fmt: skip
    everything = " ".join(lines)
    for private in ("private detail", "hunter2", "testclient", "at=18", str(REPO_ROOT)):
        assert private not in everything


def test_the_api_runs_without_the_dashboard_and_data_libraries() -> None:
    """The container installs only FastAPI, Pydantic and Uvicorn."""
    program = """
import sys

class Refuse:
    blocked = ("pandas", "numpy", "pyarrow", "streamlit", "plotly", "sklearn", "scipy")
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in self.blocked:
            raise ModuleNotFoundError(f"blocked: {name}")

sys.meta_path.insert(0, Refuse())
from api.main import app
service = app.state.get_service()
assert service.report_document("syn-1", "demo1", 410)["h"] == 78
assert not [n for n in sys.modules if n.split(".")[0] in Refuse.blocked]
"""
    done = subprocess.run(  # noqa: S603 - fixed interpreter and program
        [sys.executable, "-c", program],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
