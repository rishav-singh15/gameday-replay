"""The seven GET routes of version 1.

Invariants:
- A route validates its query, calls one service method and returns that document unchanged.
  The dashboard shows the same documents, so the two front ends cannot disagree.
- Handlers are synchronous. Each storage read opens its own short read-only connection.
- Nothing here knows how long a game is. A cursor that does not exist is simply out of range.
"""

from __future__ import annotations

from collections import Counter
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError

from api import schemas
from gameday.service import Document, Service

__all__ = ["router"]

_ERRORS = {
    404: "The game is not in this catalog.",
    409: "The snapshot changed, or the report is still locked.",
    422: "The request is not valid.",
    429: "Too many requests. Wait for the Retry-After seconds.",
    503: "The replay data is unavailable.",
}


def _errors(*codes: int) -> dict[int | str, dict[str, object]]:
    return {c: {"model": schemas.ErrorDocument, "description": _ERRORS[c]} for c in codes}


def no_duplicates(request: Request) -> None:
    """``?at=1&at=2`` has no single meaning, so it is refused instead of guessed."""
    counts = Counter(key for key, _ in request.query_params.multi_items())
    if any(count > 1 for count in counts.values()):
        raise RequestValidationError([{"type": "duplicate", "loc": ("query",), "msg": ""}])


def ready(request: Request) -> Service:
    """The verified service of this application."""
    return request.app.state.get_service()


Ready = Annotated[Service, Depends(ready)]
GameId = Annotated[
    str,
    Path(pattern=schemas.ID_PATTERN, description="A game id from /v1/games.", examples=["syn-1"]),
]
CATALOG, REPLAY = _errors(422, 429, 503), _errors(404, 409, 422, 429, 503)

router = APIRouter(prefix="/v1", dependencies=[Depends(no_duplicates)])


@router.get(
    "/health",
    response_model=schemas.HealthDocument,
    responses=_errors(422, 503),
    summary="Check that the active snapshot can be read",
    tags=["catalog"],
)
def health(_: Annotated[schemas.NoQuery, Query()], service: Ready) -> Document:
    service.probe()
    return service.health_document()


@router.get(
    "/games",
    response_model=schemas.GamesDocument,
    responses=CATALOG,
    summary="List approved games, most evenly matched first",
    tags=["catalog"],
)
def games(query: Annotated[schemas.GamesQuery, Query()], service: Ready) -> Document:
    return service.games_document(query.offset, query.limit)


@router.get(
    "/games/{g}/preview",
    response_model=schemas.PreviewDocument,
    responses=REPLAY,
    summary="Read what was known before tip",
    tags=["replay"],
)
def preview(g: GameId, query: Annotated[schemas.VersionQuery, Query()], service: Ready) -> Document:
    return service.preview_document(g, query.v)


@router.get(
    "/games/{g}/state",
    response_model=schemas.StateDocument,
    responses=REPLAY,
    summary="Read the score and scoring signal at a cursor",
    tags=["replay"],
)
def state(g: GameId, query: Annotated[schemas.CursorQuery, Query()], service: Ready) -> Document:
    return service.state_document(g, query.v, query.at)


@router.get(
    "/games/{g}/events",
    response_model=schemas.EventsDocument,
    responses=REPLAY,
    summary="Page through events up to a cursor",
    tags=["replay"],
)
def events(g: GameId, query: Annotated[schemas.EventsQuery, Query()], service: Ready) -> Document:
    return service.events_document(g, query.v, at=query.at, after=query.after, limit=query.limit)


@router.get(
    "/games/{g}/picks",
    response_model=schemas.PicksDocument,
    responses=REPLAY,
    summary="Read every question so far with its proof",
    tags=["replay"],
)
def picks(g: GameId, query: Annotated[schemas.CursorQuery, Query()], service: Ready) -> Document:
    return service.picks_document(g, query.v, query.at)


@router.get(
    "/games/{g}/report",
    response_model=schemas.ReportDocument,
    responses=REPLAY,
    summary="Read the recap once the cursor reaches the final",
    tags=["replay"],
)
def report(g: GameId, query: Annotated[schemas.CursorQuery, Query()], service: Ready) -> Document:
    return service.report_document(g, query.v, query.at)
