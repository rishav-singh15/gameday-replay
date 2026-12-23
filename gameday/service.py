"""The one programmatic contract behind both the dashboard and the HTTP API.

Invariants:
- No web framework, pandas, Arrow or model import, so either front end can run alone.
- Every call names the snapshot it expects. A different active snapshot is an error, never a
  silent upgrade in the middle of a replay.
- Reads are bounded by the requested cursor. Pagination and range checks never look beyond it,
  and no message reveals how long a game is or how it ended.
- Results are the same for everybody. A visitor's own answers exist only in their session.
- The ``*_document`` methods are the public JSON shapes, version 1. Both front ends show these
  exact dictionaries, so they cannot drift apart. Domain objects are never serialized whole.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import Protocol

from gameday import content, replay, reports
from gameday.domain import (
    MAX_EVENTS,
    RULES_VERSION,
    Event,
    Phase,
    Pick,
    PickStatus,
    Resolution,
    Signal,
)
from gameday.preview import Form, Preview, Story, one_decimal, rank_key, story
from gameday.replay import Projection, ReplaySession
from gameday.store import BundleDescriptor, GameRow

Document = dict[str, object]

__all__ = [
    "MAX_EVENT_PAGE",
    "MAX_GAME_PAGE",
    "CatalogPage",
    "CursorRangeError",
    "Document",
    "EventPage",
    "GameNotFoundError",
    "PreviewView",
    "ReportView",
    "Service",
    "ServiceError",
    "SnapshotChangedError",
]

MAX_GAME_PAGE = 25
MAX_EVENT_PAGE = 100
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ServiceError(Exception):
    """A request that cannot be served. ``code`` is stable and ``args[0]`` is safe to show."""

    code = "INVALID_REQUEST"


class GameNotFoundError(ServiceError):
    code = "GAME_NOT_FOUND"


class SnapshotChangedError(ServiceError):
    code = "SNAPSHOT_CHANGED"


class CursorRangeError(ServiceError):
    code = "CURSOR_OUT_OF_RANGE"


class Reader(Protocol):
    """Bounded read access to one verified snapshot."""

    def list_games(self) -> tuple[GameRow, ...]: ...

    def get_preview(self, game_id: str) -> tuple[str, Preview] | None: ...

    def read_range(self, game_id: str, after: int, through: int) -> tuple[Event, ...]: ...


@dataclass(frozen=True, slots=True)
class CatalogPage:
    items: tuple[GameRow, ...]
    next_offset: int | None


@dataclass(frozen=True, slots=True)
class PreviewView:
    game: GameRow
    cutoff_utc: str
    preview: Preview
    story: Story


@dataclass(frozen=True, slots=True)
class EventPage:
    items: tuple[Event, ...]
    next_after: int | None


@dataclass(frozen=True, slots=True)
class ReportView:
    report: reports.Report
    recap: content.Draft


class Service:
    """Read-only operations over one snapshot. Holds no visitor state and no connection."""

    def __init__(self, reader: Reader, descriptor: BundleDescriptor) -> None:
        self._reader = reader
        self.descriptor = descriptor

    @property
    def snapshot(self) -> str:
        return self.descriptor.snapshot

    @property
    def mode(self) -> str:
        return self.descriptor.mode

    # -- catalog ---------------------------------------------------------------------------

    @cached_property
    def _ranked(self) -> tuple[GameRow, ...]:
        """Approved games in the pregame matchup order. Immutable, so safe to keep."""
        approved = set(self.descriptor.games)
        games = [game for game in self._reader.list_games() if game.id in approved]

        def key(game: GameRow) -> tuple[object, ...]:
            stored = self._reader.get_preview(game.id)
            if stored is None:
                raise ServiceError("A game has no preview.")
            return rank_key(stored[1], game.tip_utc, game.id)

        return tuple(sorted(games, key=key))

    @cached_property
    def _by_id(self) -> dict[str, GameRow]:
        return {game.id: game for game in self._ranked}

    def _check(self, version: str) -> None:
        if version != self.snapshot:
            raise SnapshotChangedError("This snapshot is no longer active. Reload the catalog.")

    def game(self, game_id: str, version: str) -> GameRow:
        self._check(version)
        found = self._by_id.get(game_id) if _ID.fullmatch(game_id) else None
        if found is None:
            raise GameNotFoundError("That game is not in this catalog.")
        return found

    def catalog(self, version: str, offset: int = 0, limit: int = 10) -> CatalogPage:
        self._check(version)
        if offset < 0 or not 1 <= limit <= MAX_GAME_PAGE:
            raise ServiceError("Use an offset of 0 or more and a limit from 1 to 25.")
        items = self._ranked[offset : offset + limit]
        following = offset + len(items)
        return CatalogPage(items, following if items and following < len(self._ranked) else None)

    # -- before tip ------------------------------------------------------------------------

    def get_preview(self, game_id: str, version: str) -> PreviewView:
        game = self.game(game_id, version)
        stored = self._reader.get_preview(game_id)
        if stored is None:
            raise GameNotFoundError("That game has no preview.")
        cutoff, preview = stored
        return PreviewView(game, cutoff, preview, story(preview, game.home.name, game.away.name))

    # -- replay ----------------------------------------------------------------------------

    def project(self, game_id: str, version: str, cursor: int) -> Projection:
        """State, signal and question ledger after exactly ``cursor`` events."""
        self.game(game_id, version)
        if not 0 <= cursor <= MAX_EVENTS:
            raise CursorRangeError("That cursor is outside this recording.")
        events = self._reader.read_range(game_id, 0, cursor)
        if len(events) != cursor:
            raise CursorRangeError("That cursor is outside this recording.")
        return replay.fold(replay.initial(self.snapshot, game_id), events)

    def prefix(self, game_id: str, version: str, cursor: int) -> tuple[Event, ...]:
        """Events ``1..cursor``, for restoring a session. Bounded like :meth:`project`."""
        self.game(game_id, version)
        return self._reader.read_range(game_id, 0, min(max(cursor, 0), MAX_EVENTS))

    def next_event(self, game_id: str, after: int) -> Event | None:
        """The single event after a cursor, or None at the end of the recording."""
        if after >= MAX_EVENTS:
            return None
        rows = self._reader.read_range(game_id, after, after + 1)
        return rows[0] if rows else None

    def next_batch(
        self, session: ReplaySession, *, epoch: int, cursor: int, budget: int, now: float
    ) -> ReplaySession:
        """Advance a session by at most ``budget`` events, reading one event at a time."""
        self._check(session.snapshot)
        return replay.advance(
            session, self.next_event, epoch=epoch, cursor=cursor, batch=budget, now=now
        )

    def tick(self, session: ReplaySession, now: float) -> ReplaySession:
        self._check(session.snapshot)
        return replay.tick(session, self.next_event, now)

    def event_page(
        self, game_id: str, version: str, *, after: int, at: int, limit: int
    ) -> EventPage:
        """Rows in ``(after, at]``. The cursor must exist; nothing after it is queried."""
        self.game(game_id, version)
        if not 0 <= at <= MAX_EVENTS or not 0 <= after <= at:
            raise CursorRangeError("Use 0 ≤ after ≤ at inside this recording.")
        if not 1 <= limit <= MAX_EVENT_PAGE:
            raise ServiceError("Use a limit from 1 to 100.")
        if at > 0 and not self._reader.read_range(game_id, at - 1, at):
            raise CursorRangeError("That cursor is outside this recording.")
        items = self._reader.read_range(game_id, after, min(at, after + limit))
        last = items[-1].seq if items else at
        return EventPage(items, last if last < at else None)

    # -- after the final -------------------------------------------------------------------

    def report(self, projection: Projection) -> ReportView:
        """Report and recap for a terminal projection of this snapshot."""
        self._check(projection.snapshot)
        if projection.state.phase != Phase.FINAL:
            raise reports.ReportLockedError("Continue the replay to see the report.")
        game = self.game(projection.state.game_id, projection.snapshot)
        report = reports.summarize(projection)
        return ReportView(report, content.render_recap(report, game.home.name, game.away.name))

    def probe(self) -> None:
        """Prove that storage still answers. Raises the reader's error if it does not."""
        if not self._reader.read_range(self.descriptor.games[0], 0, 1):
            raise ServiceError("The first game has no events.")

    # -- public documents, version 1 -------------------------------------------------------

    def health_document(self) -> Document:
        return {
            "status": "ok",
            "snapshot": self.snapshot,
            "rules": RULES_VERSION,
            "mode": self.mode,
        }

    def games_document(self, offset: int = 0, limit: int = 10) -> Document:
        """The catalog names the active snapshot, so it is the only call without a version."""
        page = self.catalog(self.snapshot, offset, limit)
        return {
            "snapshot": self.snapshot,
            "items": [
                {
                    "id": game.id,
                    "league": game.league,
                    "season": game.season,
                    "tip_utc": game.tip_utc,
                    "home": game.home.name,
                    "away": game.away.name,
                }
                for game in page.items
            ],
            "next_offset": page.next_offset,
        }

    def preview_document(self, game_id: str, version: str) -> Document:
        view = self.get_preview(game_id, version)
        return {
            "snapshot": self.snapshot,
            "game_id": game_id,
            "cutoff_utc": view.cutoff_utc,
            "home": _form_document(view.preview.home),
            "away": _form_document(view.preview.away),
            "meetings": view.preview.pair.n if view.preview.pair is not None else 0,
            "story": view.story.text if view.story.facts else None,
            "facts": list(view.story.facts),
        }

    def state_document(self, game_id: str, version: str, at: int) -> Document:
        projection = self.project(game_id, version, at)
        state = projection.state
        return {
            "snapshot": self.snapshot,
            "game_id": game_id,
            "cursor": state.cursor,
            "period": state.period,
            "left_ms": state.left_ms,
            "h": state.h,
            "a": state.a,
            "phase": state.phase.value,
            "signal": _signal_document(projection.signal),
        }

    def events_document(
        self, game_id: str, version: str, *, at: int, after: int = 0, limit: int = 25
    ) -> Document:
        page = self.event_page(game_id, version, after=after, at=at, limit=limit)
        return {
            "snapshot": self.snapshot,
            "game_id": game_id,
            "cursor": at,
            "items": [
                {
                    "seq": event.seq,
                    "period": event.period,
                    "left_ms": event.left_ms,
                    "kind": event.kind.value,
                    "side": event.side.value if event.side is not None else None,
                    "points": event.points,
                }
                for event in page.items
            ],
            "next_after": page.next_after,
        }

    def picks_document(self, game_id: str, version: str, at: int) -> Document:
        projection = self.project(game_id, version, at)
        return {
            "snapshot": self.snapshot,
            "game_id": game_id,
            "cursor": at,
            "items": [
                _pick_document(pick, resolution)
                for pick, resolution in zip(projection.picks, projection.resolutions, strict=True)
            ],
        }

    def report_document(self, game_id: str, version: str, at: int) -> Document:
        view = self.report(self.project(game_id, version, at))
        report = view.report
        run = report.longest_run
        return {
            "snapshot": self.snapshot,
            "game_id": game_id,
            "cursor": at,
            "h": report.h,
            "a": report.a,
            "periods": [list(period) for period in report.periods],
            "changes": report.changes,
            "longest_run": {
                "side": run.side.value,
                "points": run.points,
                "from_seq": run.from_seq,
                "to_seq": run.to_seq,
            },
            "highlights": [mark.seq for mark in report.highlights],
            "recap": view.recap.text,
            "facts": list(report.fact_seqs),
        }


def _form_document(form: Form) -> Document:
    """Averages are null below three games, never a number with hidden support."""
    return {
        "n": form.n,
        "wins": form.wins,
        "ppg": one_decimal(form.points_for, form.n) if form.supported else None,
        "allowed": one_decimal(form.points_against, form.n) if form.supported else None,
    }


def _signal_document(signal: Signal | None) -> Document | None:
    if signal is None:
        return None
    return {
        "delta120": signal.delta120,
        "run": signal.run,
        "lead_changed": signal.lead_changed,
        "excitement": signal.excitement,
        "reason": signal.explanation,
        "evidence": list(signal.evidence),
    }


def _pick_document(pick: Pick, resolution: Resolution) -> Document:
    settled = resolution.status == PickStatus.SETTLED
    return {
        "id": pick.id,
        "type": pick.type.value,
        "question": pick.question,
        "options": list(pick.options),
        "opened": pick.opened,
        "period": pick.period,
        "left_ms": pick.left_ms,
        "trigger": list(pick.trigger),
        "locked": resolution.lock_cursor,
        "status": resolution.status.value,
        "settled": resolution.settled_cursor if settled else None,
        "outcome": resolution.answer,
        "reason": resolution.reason_code.value if resolution.reason_code is not None else None,
        "evidence": list(resolution.evidence),
    }
