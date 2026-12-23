"""The ordered reducer and the per-visitor session built on top of it.

Invariants:
- :func:`reduce_event` is pure. ``Projection`` after k events depends only on those k events and
  the snapshot name, so the dashboard, the API and a restored session always agree.
- Per event the order is fixed: verify, close earlier offers, update the score, settle locked
  questions, derive signals, then maybe open a question. An event cannot settle the question it
  opens.
- A session is one immutable value. A transition either returns a complete new value or raises
  :class:`ReplayError`; an interrupted rerun therefore cannot leave a half-applied step.
- Missing or contradictory events invalidate the replay and void unresolved questions. The last
  trusted score stays visible, but no result is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from gameday import picks, settlement, signals
from gameday.domain import (
    REGULATION_PERIODS,
    Event,
    Kind,
    Phase,
    Pick,
    PickStatus,
    PickType,
    ReasonCode,
    Resolution,
    Response,
    Side,
    Signal,
    State,
)
from gameday.signals import Track

__all__ = [
    "TICK_SECONDS",
    "Checkpoint",
    "Mode",
    "NextEvent",
    "PeriodMark",
    "Projection",
    "ReplayError",
    "ReplaySession",
    "ScoreMark",
    "Speed",
    "advance",
    "answer",
    "checkpoint",
    "finish_stream",
    "fold",
    "has_next_question",
    "initial",
    "new_session",
    "pause",
    "reduce_event",
    "restart",
    "restore",
    "resume",
    "set_speed",
    "start",
    "step",
    "tick",
]

TICK_SECONDS = 0.5
# A browser timer fires a few milliseconds early or late. Without this slack every early call
# would be ignored and the replay would run at half speed.
EARLY_SECONDS = 0.1
RECENT_EVENTS = 6


class ReplayError(ValueError):
    """A control was used at the wrong moment. The message is safe to show."""


@dataclass(frozen=True, slots=True)
class ScoreMark:
    """One revealed score with its signal values, used for charts and the final report."""

    seq: int
    period: int
    left_ms: int
    elapsed: int
    side: Side
    points: int
    h: int
    a: int
    run: int
    excitement: int
    lead_changed: bool
    reason: str


@dataclass(frozen=True, slots=True)
class PeriodMark:
    period: int
    seq: int
    h: int
    a: int


@dataclass(frozen=True, slots=True)
class Projection:
    """Everything that is known after applying events ``1..cursor`` of one game."""

    snapshot: str
    state: State
    track: Track
    signal: Signal | None
    picks: tuple[Pick, ...]
    resolutions: tuple[Resolution, ...]
    highlights: tuple[Signal, ...] = ()
    marks: tuple[ScoreMark, ...] = ()
    periods: tuple[PeriodMark, ...] = ()
    flag_counts: tuple[tuple[str, int], ...] = ()
    problem: str | None = None

    @property
    def cursor(self) -> int:
        return self.state.cursor

    @property
    def pending(self) -> Pick | None:
        """The question that is open at this exact cursor, if any."""
        for pick, resolution in zip(self.picks, self.resolutions, strict=True):
            if resolution.status == PickStatus.OPEN:
                return pick
        return None

    def resolution(self, pick_id: str) -> Resolution:
        for resolution in self.resolutions:
            if resolution.pick_id == pick_id:
                return resolution
        raise KeyError(pick_id)


def initial(snapshot: str, game_id: str) -> Projection:
    """Cursor 0: pregame, no signal, and only the winner question open."""
    winner = picks.winner_pick(snapshot, game_id)
    return Projection(
        snapshot=snapshot,
        state=State(game_id=game_id),
        track=Track(),
        signal=None,
        picks=(winner,),
        resolutions=(settlement.open_resolution(winner),),
    )


# --------------------------------------------------------------------------------------------
# Reducer
# --------------------------------------------------------------------------------------------


def _verify(projection: Projection, event: Event) -> tuple[ReasonCode, str] | None:
    """Explain why ``event`` cannot follow this projection, or return None."""
    state = projection.state
    closed = projection.periods[-1].period if projection.periods else 0
    if event.game_id != state.game_id:
        return ReasonCode.AMBIGUOUS, "An event from another game appeared."
    if event.seq != state.cursor + 1:
        return ReasonCode.INCOMPLETE, f"Event {state.cursor + 1} is missing."
    if event.kind == Kind.FINAL:
        if closed != state.period or event.period != state.period or closed < REGULATION_PERIODS:
            return ReasonCode.INCOMPLETE, "The game ended before its last period was closed."
        if state.h == state.a:
            return ReasonCode.INCOMPLETE, "The recording ends level, so there is no result."
        return None
    if event.period == closed + 1 and closed == state.period:
        if closed >= REGULATION_PERIODS and state.h != state.a:
            return ReasonCode.AMBIGUOUS, "Overtime started although the score was not level."
        return None
    if event.period == closed:
        return ReasonCode.AMBIGUOUS, "A play follows the end of its period."
    if event.period != state.period:
        return ReasonCode.INCOMPLETE, "A period started before the previous one was closed."
    if event.left_ms > state.left_ms:
        return ReasonCode.AMBIGUOUS, "The clock moved backwards."
    return None


def _invalidate(projection: Projection, reason: ReasonCode, problem: str) -> Projection:
    resolutions = tuple(
        settlement.void(settlement.lock_unanswered(pick, resolution), reason, problem)
        for pick, resolution in zip(projection.picks, projection.resolutions, strict=True)
    )
    return replace(
        projection,
        state=replace(projection.state, phase=Phase.INVALID),
        resolutions=resolutions,
        problem=problem,
    )


def finish_stream(projection: Projection) -> Projection:
    """The source has no more events. That is an error unless FINAL was already reached."""
    if projection.state.phase in (Phase.FINAL, Phase.INVALID):
        return projection
    return _invalidate(
        projection, ReasonCode.INCOMPLETE, "The recording stops before a verified final."
    )


def reduce_event(projection: Projection, event: Event) -> Projection:
    """Apply one event and return the next projection. Never mutates and never reads ahead."""
    if projection.state.phase in (Phase.FINAL, Phase.INVALID):
        raise ReplayError("The replay has already ended.")
    problem = _verify(projection, event)
    if problem is not None:
        return _invalidate(projection, *problem)

    resolutions = [
        settlement.lock_unanswered(pick, resolution)
        for pick, resolution in zip(projection.picks, projection.resolutions, strict=True)
    ]
    track, lead_changed = signals.update_window(projection.track, event)
    leader = Side.H if track.leader > 0 else Side.A if track.leader < 0 else None
    state = State(
        game_id=projection.state.game_id,
        cursor=event.seq,
        period=event.period,
        left_ms=event.left_ms,
        h=track.h,
        a=track.a,
        phase=Phase.FINAL if event.kind == Kind.FINAL else Phase.GAME,
        leader=leader,
        run=track.run,
        changes=track.changes,
        ties=track.ties,
        deficit_h=track.max_deficit_h,
        deficit_a=track.max_deficit_a,
        recent=(*projection.state.recent, event)[-RECENT_EVENTS:],
    )
    periods = projection.periods
    if event.kind == Kind.END_PERIOD:
        periods = (*periods, PeriodMark(event.period, event.seq, state.h, state.a))
    period_end = periods[-1].seq if periods else None
    resolutions = [
        settlement.resolve(pick, resolution, event, state, period_end)
        for pick, resolution in zip(projection.picks, resolutions, strict=True)
    ]

    track, signal = signals.detect(projection.track, track, event, lead_changed)
    track, shown = signals.admit_highlight(track, signal)
    offered = picks.candidates(projection.snapshot, state, event, signal, projection.picks)
    questions = projection.picks
    if offered is not None:
        questions = (*questions, offered)
        resolutions.append(settlement.open_resolution(offered))

    marks = projection.marks
    if event.kind == Kind.SCORE and event.side is not None:
        mark = ScoreMark(
            seq=event.seq,
            period=event.period,
            left_ms=event.left_ms,
            elapsed=event.elapsed,
            side=event.side,
            points=event.points,
            h=state.h,
            a=state.a,
            run=track.run,
            excitement=signal.excitement,
            lead_changed=lead_changed,
            reason=signal.explanation,
        )
        marks = (*marks, mark)
    counts = dict(projection.flag_counts)
    for flag in signal.flags:
        counts[flag.value] = counts.get(flag.value, 0) + 1
    return Projection(
        snapshot=projection.snapshot,
        state=state,
        track=track,
        signal=signal,
        picks=questions,
        resolutions=tuple(resolutions),
        highlights=(*projection.highlights, signal) if shown else projection.highlights,
        marks=marks,
        periods=periods,
        flag_counts=tuple(sorted(counts.items())),
    )


def fold(projection: Projection, events: Iterable[Event]) -> Projection:
    """Reduce events in order, stopping at the first integrity failure."""
    for event in events:
        projection = reduce_event(projection, event)
        if projection.state.phase == Phase.INVALID:
            break
    return projection


# --------------------------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------------------------


class Mode(StrEnum):
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    AWAITING = "AWAITING"
    DONE = "DONE"
    INVALID = "INVALID"


class Speed(StrEnum):
    """Events per half-second tick."""

    SLOW = "Slow"
    STANDARD = "Standard"
    EXPRESS = "Express"

    @property
    def batch(self) -> int:
        return {"Slow": 1, "Standard": 5, "Express": 15}[self.value]


NextEvent = Callable[[str, int], Event | None]
"""``next_event(game_id, after)`` returns the single event after a cursor, or None at the end."""


@dataclass(frozen=True, slots=True)
class ReplaySession:
    """One visitor's replay of one game. ``epoch`` changes on every restart or new game."""

    epoch: int
    projection: Projection
    mode: Mode = Mode.READY
    speed: Speed = Speed.STANDARD
    responses: tuple[Response, ...] = ()
    next_due: float | None = None
    opened_at: float | None = None
    revision: int = 0

    @property
    def snapshot(self) -> str:
        return self.projection.snapshot

    @property
    def game_id(self) -> str:
        return self.projection.state.game_id

    @property
    def cursor(self) -> int:
        return self.projection.cursor

    @property
    def pending(self) -> Pick | None:
        """The question asked at this exact cursor, answered or not."""
        return self.projection.pending

    @property
    def open_question(self) -> Pick | None:
        """The question this visitor still has to answer or skip."""
        pick = self.projection.pending
        return pick if pick is not None and self.response(pick.id) is None else None

    @property
    def tally(self) -> settlement.Tally:
        return settlement.tally(self.responses, self.projection.resolutions, self.epoch)

    def response(self, pick_id: str) -> Response | None:
        for item in self.responses:
            if item.pick_id == pick_id and item.epoch == self.epoch:
                return item
        return None


def new_session(
    snapshot: str, game_id: str, *, epoch: int, speed: Speed = Speed.STANDARD, now: float = 0.0
) -> ReplaySession:
    return ReplaySession(
        epoch=epoch, projection=initial(snapshot, game_id), speed=speed, opened_at=now
    )


def restart(session: ReplaySession, now: float) -> ReplaySession:
    """Same game from cursor 0 with a new epoch, no answers and no points."""
    return new_session(
        session.snapshot, session.game_id, epoch=session.epoch + 1, speed=session.speed, now=now
    )


def _changed(session: ReplaySession, **values: object) -> ReplaySession:
    return replace(session, revision=session.revision + 1, **values)  # type: ignore[arg-type]


def _expect(session: ReplaySession, epoch: int, cursor: int) -> None:
    if session.epoch != epoch or session.cursor != cursor:
        raise ReplayError("The replay has already moved on. Nothing was changed.")


def start(session: ReplaySession, choice: str | None, now: float) -> ReplaySession:
    """Lock the winner answer, or record an explicit skip, and begin playing."""
    if session.mode != Mode.READY or session.pending is None:
        raise ReplayError("This replay has already started.")
    responses = picks.lock(
        session.responses,
        session.pending,
        choice,
        epoch=session.epoch,
        cursor=0,
        elapsed_ms=_since(session.opened_at, now),
    )
    return _changed(session, mode=Mode.RUNNING, responses=responses, next_due=now, opened_at=None)


def _since(opened_at: float | None, now: float) -> int:
    return max(0, round((now - opened_at) * 1000)) if opened_at is not None else 0


def pause(session: ReplaySession) -> ReplaySession:
    """Keep the exact cursor. Pausing twice changes nothing."""
    if session.mode != Mode.RUNNING:
        return session
    return _changed(session, mode=Mode.PAUSED, next_due=None)


def resume(session: ReplaySession, now: float) -> ReplaySession:
    if session.mode == Mode.AWAITING:
        raise ReplayError("Answer or skip the question first.")
    if session.mode != Mode.PAUSED:
        return session
    return _changed(session, mode=Mode.RUNNING, next_due=now)


def set_speed(session: ReplaySession, speed: Speed) -> ReplaySession:
    return session if session.speed == speed else _changed(session, speed=speed)


def answer(
    session: ReplaySession,
    pick_id: str,
    code: str | None,
    *,
    epoch: int,
    cursor: int,
    now: float,
) -> ReplaySession:
    """Lock an answer or skip for the open question. The replay stays paused afterwards."""
    if session.epoch != epoch:
        raise ReplayError("This question belongs to an earlier replay.")
    previous = session.response(pick_id)
    if previous is not None:
        if previous.code == code:
            return session
        raise picks.PickError("Your answer is already locked for this question.")
    pending = session.pending
    if session.mode != Mode.AWAITING or pending is None or pending.id != pick_id:
        raise ReplayError("This question is no longer open.")
    _expect(session, epoch, cursor)
    responses = picks.lock(
        session.responses,
        pending,
        code,
        epoch=epoch,
        cursor=cursor,
        elapsed_ms=_since(session.opened_at, now),
    )
    return _changed(session, mode=Mode.PAUSED, responses=responses, opened_at=None)


def advance(
    session: ReplaySession,
    next_event: NextEvent,
    *,
    epoch: int,
    cursor: int,
    batch: int,
    now: float = 0.0,
) -> ReplaySession:
    """Consume at most ``batch`` events, stopping early at a question, the end or a failure.

    Events are requested one at a time, so nothing beyond the stopping point is ever read. A
    stale epoch or cursor is refused, which makes a repeated tick harmless.
    """
    _expect(session, epoch, cursor)
    if session.mode not in (Mode.RUNNING, Mode.PAUSED):
        raise ReplayError("The replay cannot advance right now.")
    if session.open_question is not None:
        raise ReplayError("Answer or skip the question first.")
    if batch < 1:
        raise ReplayError("Nothing to advance.")

    projection = session.projection
    mode = session.mode
    opened_at: float | None = None
    for _ in range(batch):
        event = next_event(session.game_id, projection.cursor)
        projection = finish_stream(projection) if event is None else reduce_event(projection, event)
        if projection.state.phase == Phase.INVALID:
            mode = Mode.INVALID
            break
        if projection.state.phase == Phase.FINAL:
            mode = Mode.DONE
            break
        if projection.pending is not None:
            mode, opened_at = Mode.AWAITING, now
            break
    return _changed(
        session,
        projection=projection,
        mode=mode,
        opened_at=opened_at,
        next_due=session.next_due if mode == Mode.RUNNING else None,
    )


def tick(session: ReplaySession, next_event: NextEvent, now: float) -> ReplaySession:
    """Timer callback. Does nothing unless running and due; never catches up in a burst."""
    if session.mode != Mode.RUNNING or session.next_due is None:
        return session
    if now < session.next_due - EARLY_SECONDS:
        return session
    moved = advance(
        session,
        next_event,
        epoch=session.epoch,
        cursor=session.cursor,
        batch=session.speed.batch,
        now=now,
    )
    return replace(moved, next_due=now + TICK_SECONDS) if moved.mode == Mode.RUNNING else moved


def step(
    session: ReplaySession, next_event: NextEvent, *, epoch: int, cursor: int, now: float
) -> ReplaySession:
    """From a pause, apply exactly one event and stay paused unless something stops the replay."""
    if session.mode != Mode.PAUSED:
        raise ReplayError("Pause the replay to step through it.")
    return advance(session, next_event, epoch=epoch, cursor=cursor, batch=1, now=now)


# --------------------------------------------------------------------------------------------
# Restoration
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """The smallest private record from which a session can be rebuilt and verified."""

    snapshot: str
    game_id: str
    epoch: int
    cursor: int
    mode: str
    speed: str
    pending_id: str | None
    responses: tuple[tuple[str, str | None, int, int], ...]


def checkpoint(session: ReplaySession) -> Checkpoint:
    return Checkpoint(
        snapshot=session.snapshot,
        game_id=session.game_id,
        epoch=session.epoch,
        cursor=session.cursor,
        mode=session.mode.value,
        speed=session.speed.value,
        pending_id=session.pending.id if session.pending is not None else None,
        responses=tuple(
            (r.pick_id, r.code, r.lock_cursor, r.elapsed_ms)
            for r in session.responses
            if r.epoch == session.epoch
        ),
    )


def restore(saved: Checkpoint, events: Sequence[Event], now: float) -> ReplaySession:
    """Rebuild a session from its checkpoint and the prefix ``1..cursor``.

    The prefix must reproduce the same pending question and accept every recorded answer at the
    cursor where it was locked. A running replay comes back paused.
    """
    if saved.mode == Mode.INVALID:
        raise ReplayError("The saved replay had ended because its recording was not reliable.")
    projection = fold(initial(saved.snapshot, saved.game_id), events)
    if projection.cursor != saved.cursor or projection.state.phase == Phase.INVALID:
        raise ReplayError("The saved replay does not match this recording.")
    pending = projection.pending
    if (pending.id if pending is not None else None) != saved.pending_id:
        raise ReplayError("The saved question does not match this recording.")
    by_id = {pick.id: pick for pick in projection.picks}
    responses: tuple[Response, ...] = ()
    for pick_id, code, lock_cursor, elapsed_ms in saved.responses:
        pick = by_id.get(pick_id)
        if pick is None:
            raise ReplayError("A saved answer does not match this recording.")
        responses = picks.lock(
            responses, pick, code, epoch=saved.epoch, cursor=lock_cursor, elapsed_ms=elapsed_ms
        )
    mode = Mode(saved.mode)
    if mode == Mode.RUNNING:
        mode = Mode.PAUSED
    return ReplaySession(
        epoch=saved.epoch,
        projection=projection,
        mode=mode,
        speed=Speed(saved.speed),
        responses=responses,
        opened_at=now if mode in (Mode.AWAITING, Mode.READY) else None,
    )


def has_next_question(projection: Projection) -> bool:
    """Whether a NEXT question can still appear. Uses only what has been revealed."""
    return not any(pick.type == PickType.NEXT for pick in projection.picks)
