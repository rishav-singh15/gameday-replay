"""Turn later events into outcomes, and outcomes into points.

Invariants:
- Settlement looks at one event at a time, always after the lock. The event that opened a
  question can never settle it.
- Every pick gets an outcome, whether or not a visitor answered. Personal answers are joined
  only when points are counted, so two visitors always see the same basketball result.
- Missing, contradictory or tied terminal evidence voids. A winner is never inferred.
- Points are derived from distinct settled picks. Nothing increments a counter, so a repeated
  click or page rerun cannot award them twice.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from gameday.domain import (
    NEITHER,
    Event,
    Kind,
    Pick,
    PickStatus,
    PickType,
    ReasonCode,
    Resolution,
    Response,
    Side,
    State,
    period_label,
)

__all__ = [
    "POINTS_PER_CORRECT",
    "Tally",
    "lock_unanswered",
    "open_resolution",
    "resolve",
    "session_points",
    "tally",
    "void",
]

POINTS_PER_CORRECT = 10


def open_resolution(pick: Pick) -> Resolution:
    """A question that has just been asked."""
    return Resolution(pick_id=pick.id, status=PickStatus.OPEN)


def lock_unanswered(pick: Pick, resolution: Resolution) -> Resolution:
    """Moving past an offer closes it at the cursor where it opened."""
    if resolution.status != PickStatus.OPEN:
        return resolution
    return replace(resolution, status=PickStatus.LOCKED, lock_cursor=pick.opened)


def void(resolution: Resolution, reason: ReasonCode, detail: str) -> Resolution:
    """Close a pick without an answer. Settled results are never overwritten."""
    if resolution.status in (PickStatus.SETTLED, PickStatus.VOID):
        return resolution
    return replace(resolution, status=PickStatus.VOID, reason_code=reason, detail=detail)


def resolve(
    pick: Pick, resolution: Resolution, event: Event, state: State, period_end: int | None
) -> Resolution:
    """Apply one later event to a locked pick. ``state`` is the score after ``event``.

    ``period_end`` is the cursor of the latest verified end of a period, used as evidence for
    the final result.
    """
    if resolution.status != PickStatus.LOCKED or event.seq <= pick.opened:
        return resolution
    seen = replace(resolution, checked_from=pick.opened + 1, checked_to=event.seq)
    if pick.type == PickType.NEXT:
        return _resolve_next(pick, seen, event, state)
    return _resolve_win(seen, event, state, period_end)


def _settle(
    resolution: Resolution,
    event: Event,
    state: State,
    answer: str,
    reason: ReasonCode,
    evidence: tuple[int, ...],
    detail: str,
) -> Resolution:
    return replace(
        resolution,
        status=PickStatus.SETTLED,
        settled_cursor=event.seq,
        answer=answer,
        reason_code=reason,
        evidence=evidence,
        detail=detail,
        settled_period=event.period,
        settled_left_ms=event.left_ms,
        points=event.points,
        h=state.h,
        a=state.a,
    )


def _resolve_next(pick: Pick, seen: Resolution, event: Event, state: State) -> Resolution:
    if event.period != pick.period:
        return void(seen, ReasonCode.INCOMPLETE, "The period changed without a verified end.")
    if event.kind == Kind.SCORE and event.side is not None:
        return _settle(
            seen,
            event,
            state,
            event.side.value,
            ReasonCode.FIRST_SCORE,
            (pick.opened, event.seq),
            f"First points after the question: {event.points}.",
        )
    if event.kind == Kind.END_PERIOD:
        return _settle(
            seen,
            event,
            state,
            NEITHER,
            ReasonCode.PERIOD_EMPTY,
            (pick.opened, event.seq),
            f"Nobody scored again before {period_label(event.period)} ended.",
        )
    if event.kind == Kind.FINAL:
        return void(seen, ReasonCode.INCOMPLETE, "The game ended without a verified period end.")
    return seen


def _resolve_win(
    seen: Resolution, event: Event, state: State, period_end: int | None
) -> Resolution:
    if event.kind != Kind.FINAL:
        return seen
    if state.h == state.a or period_end is None:
        return void(seen, ReasonCode.INCOMPLETE, "The final evidence does not name a winner.")
    winner = Side.H if state.h > state.a else Side.A
    return _settle(
        seen,
        event,
        state,
        winner.value,
        ReasonCode.FINAL_WINNER,
        (period_end, event.seq),
        f"Final score {state.h}–{state.a}.",
    )


@dataclass(frozen=True, slots=True)
class Tally:
    """A visitor's own record in one replay."""

    points: int
    correct: int
    graded: int
    answered: int
    skipped: int
    void: int
    pending: int
    eligible: int


def _responses_by_pick(responses: Iterable[Response], epoch: int) -> dict[str, Response]:
    return {r.pick_id: r for r in responses if r.epoch == epoch}


def tally(responses: Iterable[Response], resolutions: Iterable[Resolution], epoch: int) -> Tally:
    """Join answers to outcomes. Only valid, answered and settled picks are graded."""
    mine = _responses_by_pick(responses, epoch)
    unique = {resolution.pick_id: resolution for resolution in resolutions}
    correct = graded = answered = skipped = voided = pending = 0
    for key, resolution in unique.items():
        response = mine.get(key)
        settled = resolution.status == PickStatus.SETTLED
        voided += int(resolution.status == PickStatus.VOID)
        pending += int(resolution.status in (PickStatus.OPEN, PickStatus.LOCKED))
        if response is None or response.code is None:
            # Unanswered counts as skipped once the replay has moved past the question.
            skipped += int(response is not None or resolution.status != PickStatus.OPEN)
            continue
        answered += 1
        graded += int(settled)
        correct += int(settled and response.code == resolution.answer)
    return Tally(
        points=correct * POINTS_PER_CORRECT,
        correct=correct,
        graded=graded,
        answered=answered,
        skipped=skipped,
        void=voided,
        pending=pending,
        eligible=len(unique),
    )


def session_points(
    responses: Iterable[Response], resolutions: Iterable[Resolution], epoch: int
) -> int:
    """Ten points per distinct correct settled pick; everything else is worth nothing."""
    return tally(responses, resolutions, epoch).points
