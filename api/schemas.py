"""Wire types of HTTP API version 1: strict on the way in and on the way out.

Invariants:
- Query values are canonical decimal text (``0``, ``18``, ``1500``). Signs, spaces, leading
  zeros, fractions and overflow are refused before a number exists.
- Response models forbid unknown fields and conversions. The service's documents must match
  them exactly, so a new field cannot reach the public contract by accident.
- Every field is required. A value that can be missing is null, never absent.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from gameday.domain import MAX_EVENTS, Kind, Phase, PickStatus, PickType, ReasonCode, Side
from gameday.service import MAX_EVENT_PAGE, MAX_GAME_PAGE

__all__ = [
    "CursorQuery",
    "ErrorCode",
    "ErrorDocument",
    "EventsDocument",
    "EventsQuery",
    "GameId",
    "GamesDocument",
    "GamesQuery",
    "HealthDocument",
    "NoQuery",
    "PicksDocument",
    "PreviewDocument",
    "ReportDocument",
    "StateDocument",
    "VersionQuery",
]

ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
WHOLE_NUMBER = "Write a whole number with digits only, such as 18"
_CANONICAL = re.compile(r"0|[1-9][0-9]{0,5}")


# --------------------------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------------------------


def _canonical_integer(value: object) -> object:
    """Turn canonical decimal text into an int. Defaults are already ints."""
    if isinstance(value, str):
        if not _CANONICAL.fullmatch(value):
            raise ValueError(WHOLE_NUMBER)
        return int(value)
    return value


Number = Annotated[int, BeforeValidator(_canonical_integer, json_schema_input_type=int)]
GameId = Annotated[str, Field(pattern=ID_PATTERN, examples=["syn-1"])]
Version = Annotated[
    str,
    Field(
        pattern=ID_PATTERN,
        examples=["demo1"],
        description="The active snapshot, as named by /v1/health and /v1/games.",
    ),
]
At = Annotated[
    Number,
    Field(
        ge=0,
        le=MAX_EVENTS,
        examples=[18],
        description="Inclusive cursor: how many events have been revealed. 0 is before tip.",
    ),
]


class Query(BaseModel):
    """Unknown parameters are errors, so a typo cannot be ignored silently."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class NoQuery(Query):
    """This path takes no parameters."""


class GamesQuery(Query):
    offset: Annotated[Number, Field(ge=0, le=100_000)] = 0
    limit: Annotated[Number, Field(ge=1, le=MAX_GAME_PAGE)] = 10


class VersionQuery(Query):
    v: Version


class CursorQuery(VersionQuery):
    at: At


class EventsQuery(CursorQuery):
    after: Annotated[
        Number, Field(ge=0, le=MAX_EVENTS, description="Return events after this one, up to `at`.")
    ] = 0
    limit: Annotated[Number, Field(ge=1, le=MAX_EVENT_PAGE)] = 25


# --------------------------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------------------------


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# The service writes plain codes. Accepting them here gives each code list its own schema.
SideCode = Annotated[Side, Field(strict=False)]
KindCode = Annotated[Kind, Field(strict=False)]
PhaseCode = Annotated[Phase, Field(strict=False)]
PickTypeCode = Annotated[PickType, Field(strict=False)]
StatusCode = Annotated[PickStatus, Field(strict=False)]
Reason = Annotated[ReasonCode, Field(strict=False)]
Option = Literal["H", "A", "N"]
Whole = Annotated[int, Field(ge=0)]


class HealthDocument(Wire):
    status: Literal["ok"]
    snapshot: str
    rules: str
    mode: Literal["synthetic", "historical"]


class GameItem(Wire):
    id: str
    league: str
    season: int
    tip_utc: str
    home: str
    away: str


class GamesDocument(Wire):
    snapshot: str
    items: list[GameItem]
    next_offset: Whole | None


class FormItem(Wire):
    """Recent games before the cutoff. Averages are null below three games."""

    n: Whole
    wins: Whole
    ppg: float | None
    allowed: float | None


class PreviewDocument(Wire):
    snapshot: str
    game_id: str
    cutoff_utc: str
    home: FormItem
    away: FormItem
    meetings: Whole
    story: str | None
    facts: list[str]


class SignalItem(Wire):
    delta120: Annotated[int, Field(description="Home minus away points in the last 120 seconds.")]
    run: Annotated[int, Field(description="Unanswered points, positive for home.")]
    lead_changed: bool
    excitement: Annotated[int, Field(ge=0, le=100, description="Editorial weighting, 0 to 100.")]
    reason: str
    evidence: list[int]


class StateDocument(Wire):
    snapshot: str
    game_id: str
    cursor: Whole
    period: Whole
    left_ms: Whole
    h: Whole
    a: Whole
    phase: PhaseCode
    signal: SignalItem | None


class EventItem(Wire):
    seq: Whole
    period: Whole
    left_ms: Whole
    kind: KindCode
    side: SideCode | None
    points: Whole


class EventsDocument(Wire):
    snapshot: str
    game_id: str
    cursor: Whole
    items: list[EventItem]
    next_after: Whole | None


class PickItem(Wire):
    id: str
    type: PickTypeCode
    question: str
    options: list[Option]
    opened: Whole
    period: Whole
    left_ms: Whole
    trigger: list[int]
    locked: Whole | None
    status: StatusCode
    settled: Whole | None
    outcome: Option | None
    reason: Reason | None
    evidence: list[int]


class PicksDocument(Wire):
    snapshot: str
    game_id: str
    cursor: Whole
    items: list[PickItem]


class RunItem(Wire):
    side: SideCode
    points: Whole
    from_seq: Whole
    to_seq: Whole


class ReportDocument(Wire):
    snapshot: str
    game_id: str
    cursor: Whole
    h: Whole
    a: Whole
    periods: list[Annotated[list[int], Field(min_length=2, max_length=2)]]
    changes: Whole
    longest_run: RunItem
    highlights: list[int]
    recap: str
    facts: list[int]


class ErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    CURSOR_OUT_OF_RANGE = "CURSOR_OUT_OF_RANGE"
    GAME_NOT_FOUND = "GAME_NOT_FOUND"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    SNAPSHOT_CHANGED = "SNAPSHOT_CHANGED"
    REPORT_LOCKED = "REPORT_LOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    UNAVAILABLE = "UNAVAILABLE"
    INTERNAL = "INTERNAL"


class ErrorBody(Wire):
    code: Annotated[ErrorCode, Field(strict=False)]
    message: str
    request_id: str


class ErrorDocument(Wire):
    error: ErrorBody
