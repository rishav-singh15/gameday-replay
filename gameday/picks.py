"""Question families, response windows and answer locking.

Invariants:
- Exactly two families: ``win`` before tip and one ``next`` score question per game.
- A question depends only on the events already revealed. The first eligible row is used, even
  when a more dramatic one comes later.
- A pick's identity is deterministic: ``{snapshot}.{game}.{rules}.{family}.{opened}``.
- An answer or skip is accepted once, at exactly the cursor where the question opened. The same
  request again is a no-op; a different one is refused.
- No difficulty, odds or probability is attached to a pick.
"""

from __future__ import annotations

import re

from gameday.domain import (
    NEITHER,
    QUARTER_MS,
    REGULATION_PERIODS,
    RULES_VERSION,
    Event,
    Flag,
    Kind,
    Pick,
    PickType,
    Response,
    Side,
    Signal,
    State,
)

__all__ = [
    "MIN_LEFT_MS",
    "NEXT_NOTE",
    "NEXT_QUESTION",
    "WIN_QUESTION",
    "PickError",
    "candidates",
    "choose",
    "lock",
    "pick_id",
    "winner_pick",
]

WIN_QUESTION = "Who wins, including overtime?"
WIN_NOTE = "Overtime counts. Optional: you can start without choosing."
NEXT_QUESTION = "Who scores the next point before this period ends?"
NEXT_NOTE = "Free throws count. Choose Neither if nobody scores again this period."
MIN_LEFT_MS = 90_000
FALLBACK_Q1_LEFT_MS = 360_000

_SIGNAL_PRIORITY = (Flag.RECOVERY, Flag.LEAD_CHANGE, Flag.RUN, Flag.EXCITEMENT)
_COMPONENT = re.compile(r"[A-Za-z0-9_-]{1,64}")


class PickError(ValueError):
    """An answer is not allowed. The message is safe to show to a visitor."""


def pick_id(snapshot: str, game_id: str, family: str, opened: int) -> str:
    """Stable identifier. Every component is limited to letters, digits, hyphen, underscore."""
    parts = (snapshot, game_id, RULES_VERSION, family, str(opened))
    if not all(_COMPONENT.fullmatch(part) for part in parts):
        raise PickError("pick identifiers may contain only letters, digits, - and _")
    return ".".join(parts)


def winner_pick(snapshot: str, game_id: str) -> Pick:
    """The pregame question, open at cursor 0 until the replay starts."""
    return Pick(
        id=pick_id(snapshot, game_id, "win", 0),
        type=PickType.WIN,
        question=WIN_QUESTION,
        note=WIN_NOTE,
        options=(Side.H.value, Side.A.value),
        opened=0,
        period=1,
        left_ms=QUARTER_MS,
        h=0,
        a=0,
        trigger=(),
        reason_code=Flag.PREGAME,
        reason="Before tip",
    )


def candidates(
    snapshot: str, state: State, event: Event, signal: Signal, existing: tuple[Pick, ...]
) -> Pick | None:
    """Return the ``next`` question if this scoring row is the first eligible one.

    Eligible means a scoring row in regulation with at least 90 seconds left in its period and
    no earlier ``next`` question. A signal flag opens it. Without one, the first eligible score
    at or below 6:00 in Q1, or any eligible score from Q2 on, opens a routine scoring update.
    """
    if any(pick.type == PickType.NEXT for pick in existing):
        return None
    if (
        event.kind != Kind.SCORE
        or event.period > REGULATION_PERIODS
        or event.left_ms < MIN_LEFT_MS
        or signal.seq != event.seq
    ):
        return None
    reason_code = next((flag for flag in _SIGNAL_PRIORITY if flag in signal.flags), None)
    if reason_code is not None:
        reason, trigger = signal.explanation, signal.evidence
    elif event.period > 1 or event.left_ms <= FALLBACK_Q1_LEFT_MS:
        reason_code = Flag.SCORING_UPDATE
        reason, trigger = f"Scoring update: {state.h}–{state.a}", (event.seq,)
    else:
        return None
    return Pick(
        id=pick_id(snapshot, state.game_id, "next", event.seq),
        type=PickType.NEXT,
        question=NEXT_QUESTION,
        note=NEXT_NOTE,
        options=(Side.H.value, Side.A.value, NEITHER),
        opened=event.seq,
        period=event.period,
        left_ms=event.left_ms,
        h=state.h,
        a=state.a,
        trigger=trigger,
        reason_code=reason_code,
        reason=reason,
    )


def choose(pick: Pick, code: str | None) -> str | None:
    """Validate an option code. ``None`` means an explicit skip."""
    if code is not None and code not in pick.options:
        raise PickError("That option is not part of this question.")
    return code


def lock(
    responses: tuple[Response, ...],
    pick: Pick,
    code: str | None,
    *,
    epoch: int,
    cursor: int,
    elapsed_ms: int,
) -> tuple[Response, ...]:
    """Record one immutable decision, or explain why it cannot be recorded."""
    choose(pick, code)
    for response in responses:
        if response.epoch == epoch and response.pick_id == pick.id:
            if response.code == code:
                return responses
            raise PickError("Your answer is already locked for this question.")
    if cursor != pick.opened:
        raise PickError("The replay has moved on, so this question is closed.")
    return (*responses, Response(epoch, pick.id, code, cursor, max(0, elapsed_ms)))
