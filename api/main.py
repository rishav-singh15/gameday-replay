"""The HTTP process: startup checks, error envelope, traffic limit and one log line per request.

    uv run --frozen --extra api python -m uvicorn api.main:app --host 127.0.0.1 --port 8000

Invariants:
- Only GET exists. There are no bodies, cookies, sessions, accounts or CORS headers.
- The process refuses to start on a bundle whose mode, hashes or permissions disagree. If the
  data disappears later, every route answers 503 and nothing is guessed.
- Every error uses one JSON shape. Messages never contain a later score, a game's length, a file
  path or the visitor's input. Details stay in the server log under the same request id.
- Logs hold the route pattern, status and duration. They hold no address, header or query.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import traceback
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from math import ceil
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.routes import router
from api.schemas import ErrorCode
from gameday import __version__
from gameday.config import Settings
from gameday.reports import ReportLockedError
from gameday.service import (
    CursorRangeError,
    GameNotFoundError,
    Service,
    ServiceError,
    SnapshotChangedError,
)
from gameday.store import SnapshotError, open_bundle

__all__ = ["Bundle", "TokenBucket", "app", "create_app"]

RATE_PER_SECOND = 10.0
BURST = 20
MAX_QUERY_BYTES = 256
SOURCE_LINK = (
    '<https://sportsdataverse.org/>; rel="via"; title="SportsDataverse", '
    '<https://creativecommons.org/licenses/by/4.0/>; rel="license"'
)
SERVICE_STATUS = {
    GameNotFoundError: 404,
    SnapshotChangedError: 409,
    CursorRangeError: 422,
    ServiceError: 422,
}
DESCRIPTION = """
Reproduce any moment of a recorded game. Every answer depends only on the snapshot `v` and the
cursor `at`, the number of events revealed so far.

The API stores nothing about its callers. Clients keep their own cursor and answers. A historical
result can be looked up, so this is a demonstration and not a contest.
"""

_log = logging.getLogger("gameday.api")


# --------------------------------------------------------------------------------------------
# Verified data
# --------------------------------------------------------------------------------------------


class Bundle:
    """Opens the preset bundle once a day and hands out its immutable service."""

    def __init__(self, settings: Settings, today: Callable[[], date]) -> None:
        self._settings = settings
        self._today = today
        self._lock = threading.Lock()
        self._opened: tuple[date, Service] | None = None

    def __call__(self) -> Service:
        """The verified service. Checked again when the date changes, because rights expire."""
        today = self._today()
        with self._lock:
            if self._opened is None or self._opened[0] != today:
                store, descriptor = open_bundle(
                    self._settings.bundle_db_path,
                    self._settings.bundle_descriptor_path,
                    mode=self._settings.mode.value,
                    channel="api",
                    today=today,
                )
                self._opened = (today, Service(store, descriptor))
            return self._opened[1]


class TokenBucket:
    """One allowance for the whole process. It keeps no record of who is calling."""

    def __init__(self, rate: float, burst: int, clock: Callable[[], float]) -> None:
        self._rate, self._burst, self._clock = rate, burst, clock
        self._tokens, self._updated = float(burst), clock()
        self._lock = threading.Lock()

    def take(self) -> float:
        """Use one token. Returns 0, or the seconds to wait when none is left."""
        with self._lock:
            now = self._clock()
            earned = (now - self._updated) * self._rate
            self._tokens, self._updated = min(self._burst, self._tokens + earned), now
            if self._tokens >= 1:
                self._tokens -= 1
                return 0.0
            return (1 - self._tokens) / self._rate


# --------------------------------------------------------------------------------------------
# Boundary
# --------------------------------------------------------------------------------------------


def _error(
    scope: Scope, status: int, code: ErrorCode, message: str, detail: str | None = None
) -> JSONResponse:
    """The public envelope. ``detail`` goes to the log line of this request only."""
    body = {"code": code.value, "message": message, "request_id": scope["state"]["request_id"]}
    scope["state"] |= {"code": code.value, "detail": detail}
    return JSONResponse({"error": body}, status_code=status)


class Boundary:
    """Outermost layer: request id, limits, response headers and the log line."""

    def __init__(
        self, app: ASGIApp, *, bucket: TokenBucket | None, headers: dict[str, str]
    ) -> None:
        self._app, self._bucket = app, bucket
        self._headers = [
            (name.encode(), value.encode())
            for name, value in {"cache-control": "no-store", **headers}.items()
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started, status = time.perf_counter(), 0
        scope.setdefault("state", {})["request_id"] = f"req-{secrets.token_hex(6)}"

        async def record(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), *self._headers]
            await send(message)

        try:
            await (self._refuse(scope) or self._app)(scope, receive, record)
        except Exception as exc:
            if status:
                raise  # the response has started, so only the server can close it
            message, detail = "Something failed here. Nothing was changed.", _where(exc)
            failure = _error(scope, 500, ErrorCode.INTERNAL, message, detail)
            await failure(scope, receive, record)
        self._write_log(scope, status, time.perf_counter() - started)

    def _refuse(self, scope: Scope) -> JSONResponse | None:
        """Bounds that apply before any parsing or storage access."""
        if len(scope.get("query_string", b"")) > MAX_QUERY_BYTES:
            return _error(scope, 422, ErrorCode.INVALID_REQUEST, "That query is too long.")
        # The host's health probe must not be answered with 429 while visitors are busy.
        if self._bucket is None or scope["path"] == "/v1/health":
            return None
        wait = self._bucket.take()
        if not wait:
            return None
        response = _error(
            scope, 429, ErrorCode.RATE_LIMITED, "Too many requests. Wait a moment and try again."
        )
        response.headers["Retry-After"] = str(ceil(wait))
        return response

    @staticmethod
    def _write_log(scope: Scope, status: int, seconds: float) -> None:
        failed = status >= 500
        entry = {
            "severity": "ERROR" if failed else "INFO",
            "build": __version__,
            "component": "api",
            "route": getattr(scope.get("route"), "path", "unmatched"),
            "status": status,
            "reason": scope["state"].get("code"),
            "detail": scope["state"].get("detail"),
            "ms": round(seconds * 1000, 1),
            "request_id": scope["state"]["request_id"],
        }
        _log.log(logging.ERROR if failed else logging.INFO, json.dumps(entry))


def _where(exc: Exception) -> str:
    """Type, file name and line of a failure, without values or full paths."""
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    return f"{type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}"


def _explain(error: Mapping[str, Any]) -> str:
    """Name the parameter and the rule, without repeating what was sent."""
    kind, limits = error.get("type"), error.get("ctx", {})
    name = str((error.get("loc") or ("",))[-1])
    match kind:
        case "extra_forbidden":
            return "This path does not take one of those parameters."
        case "duplicate":
            return "Give each parameter once."
        case "missing":
            return f"{name} is required."
        case "value_error":
            return f"{name} must be a whole number written with digits only, such as 18."
        case "string_pattern_mismatch":
            return f"{name} takes 1 to 64 letters, digits, hyphens or underscores."
        case "greater_than_equal":
            return f"{name} must be {limits['ge']} or more."
        case "less_than_equal":
            return f"{name} must be {limits['le']} or less."
    return "Check the request parameters."


def _install_errors(application: FastAPI) -> None:
    @application.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        message = _explain(exc.errors()[0])
        return _error(request.scope, 422, ErrorCode.INVALID_REQUEST, message)

    @application.exception_handler(ServiceError)
    async def refused(request: Request, exc: ServiceError) -> JSONResponse:
        return _error(request.scope, SERVICE_STATUS[type(exc)], ErrorCode(exc.code), str(exc))

    @application.exception_handler(ReportLockedError)
    async def locked(request: Request, exc: ReportLockedError) -> JSONResponse:
        return _error(request.scope, 409, ErrorCode.REPORT_LOCKED, str(exc))

    @application.exception_handler(SnapshotError)
    async def unavailable(request: Request, exc: SnapshotError) -> JSONResponse:
        message = "The replay data is unavailable. Try again in a minute."
        return _error(request.scope, 503, ErrorCode.UNAVAILABLE, message, str(exc))

    @application.exception_handler(HTTPException)
    async def http(request: Request, exc: HTTPException) -> JSONResponse:
        code, message = {
            404: (ErrorCode.NOT_FOUND, "There is nothing at this path. See /docs."),
            405: (ErrorCode.METHOD_NOT_ALLOWED, "This API is read-only. Use GET."),
        }.get(exc.status_code, (ErrorCode.INVALID_REQUEST, "The request could not be handled."))
        response = _error(request.scope, exc.status_code, code, message)
        response.headers.update(exc.headers or {})
        return response


# --------------------------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None,
    *,
    get_service: Callable[[], Service] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """Build the application. ``get_service`` and ``clock`` exist for tests.

    The traffic limit applies when a host provides ``PORT``. A local run is not limited.
    """
    settings = settings if settings is not None else Settings.from_env()
    bundle = get_service if get_service is not None else Bundle(settings, _today)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        service = bundle()  # an altered, expired or mislabelled bundle stops the process here
        _log.info("serving snapshot %s (%s)", service.snapshot, service.mode)
        yield

    headers = {"x-gameday-mode": settings.mode.value}
    if settings.mode.value == "historical":
        headers["link"] = SOURCE_LINK
    application = FastAPI(
        title="GameDay replay API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        redoc_url=None,
        redirect_slashes=False,
        telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
    )
    application.state.get_service = bundle
    application.include_router(router)
    _install_errors(application)
    limited = settings.port is not None
    application.add_middleware(
        Boundary,
        bucket=TokenBucket(RATE_PER_SECOND, BURST, clock) if limited else None,
        headers=headers,
    )
    return application


def _today() -> date:
    return datetime.now(UTC).date()


def _configure_logging(level: str) -> None:
    """One line per request on standard error.

    The web server's own access line holds addresses and queries, so it is switched off.
    """
    logging.getLogger("uvicorn.access").disabled = True
    if not _log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        _log.addHandler(handler)
        _log.propagate = False
    _log.setLevel(level)


_settings = Settings.from_env()
_configure_logging(_settings.log_level)
app = create_app(_settings)
