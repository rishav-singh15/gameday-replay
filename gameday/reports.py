"""Postgame facts, unlocked only by a verified final.

Invariants:
- A report is computed from the terminal projection alone, so it uses exactly the same events
  and signal values that the viewer has already seen.
- Highlights are chosen in hindsight and say so. They never influence when a question opened.
- A highlight is a moment with a high heuristic score. It is not called a cause or a turning
  point proven by data.
- Claims without support are absent, not zero: no comeback line when the winner never trailed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from gameday.domain import REGULATION_PERIODS, Phase, Side
from gameday.replay import Projection, ScoreMark

__all__ = [
    "ActivePeriod",
    "Report",
    "ReportLockedError",
    "RunFact",
    "select_highlights",
    "summarize",
]

HIGHLIGHT_COUNT = 3
HIGHLIGHT_GAP_MS = 60_000


class ReportLockedError(ValueError):
    """The game has not reached a verified final in this projection."""


@dataclass(frozen=True, slots=True)
class RunFact:
    side: Side
    points: int
    from_seq: int
    to_seq: int


@dataclass(frozen=True, slots=True)
class ActivePeriod:
    """The period with the highest mean excitement over its scoring rows."""

    period: int
    mean: float
    rows: int


@dataclass(frozen=True, slots=True)
class Report:
    game_id: str
    snapshot: str
    cursor: int
    h: int
    a: int
    winner: Side
    margin: int
    periods: tuple[tuple[int, int], ...]
    overtimes: int
    changes: int
    ties: int
    longest_run: RunFact
    recovery_h: int
    recovery_a: int
    comeback: int
    last_tied: ScoreMark | None
    closest: ScoreMark
    highlights: tuple[ScoreMark, ...]
    active: ActivePeriod
    period_end_seq: int
    final_seq: int

    @property
    def fact_seqs(self) -> tuple[int, ...]:
        """Events that support the public recap: the longest run and the terminal rows."""
        return tuple(
            sorted(
                {
                    self.longest_run.from_seq,
                    self.longest_run.to_seq,
                    self.period_end_seq,
                    self.final_seq,
                }
            )
        )


def _longest_run(marks: Sequence[ScoreMark]) -> RunFact:
    """Most unanswered points. The earliest run wins a tie."""
    best: RunFact | None = None
    start = 0
    for index, mark in enumerate(marks):
        if index == 0 or mark.side != marks[index - 1].side:
            start = index
        points = abs(mark.run)
        if best is None or points > best.points:
            best = RunFact(mark.side, points, marks[start].seq, mark.seq)
    if best is None:
        raise ReportLockedError("a report needs at least one score")
    return best


def _largest_recovery(marks: Sequence[ScoreMark], side: Side) -> int:
    """Biggest reduction of any earlier deficit, down to level at most."""
    deepest = best = 0
    for mark in marks:
        deficit = max(0, (mark.a - mark.h) * side.sign)
        deepest = max(deepest, deficit)
        best = max(best, deepest - deficit)
    return best


def select_highlights(marks: Sequence[ScoreMark]) -> tuple[ScoreMark, ...]:
    """Up to three highest excitement values at least 60 playing seconds apart, in game order."""
    chosen: list[ScoreMark] = []
    for mark in sorted(marks, key=lambda m: (-m.excitement, m.seq)):
        if all(abs(mark.elapsed - other.elapsed) >= HIGHLIGHT_GAP_MS for other in chosen):
            chosen.append(mark)
        if len(chosen) == HIGHLIGHT_COUNT:
            break
    return tuple(sorted(chosen, key=lambda m: m.seq))


def _active_period(marks: Sequence[ScoreMark]) -> ActivePeriod:
    by_period: dict[int, list[int]] = {}
    for mark in marks:
        by_period.setdefault(mark.period, []).append(mark.excitement)
    period, values = max(
        by_period.items(), key=lambda item: (sum(item[1]) / len(item[1]), -item[0])
    )
    return ActivePeriod(period, sum(values) / len(values), len(values))


def summarize(projection: Projection) -> Report:
    """Build the report, or refuse if the game is not verifiably over."""
    state = projection.state
    if state.phase != Phase.FINAL or not projection.periods or state.h == state.a:
        raise ReportLockedError("Continue the replay to see the report.")
    marks = projection.marks
    winner = Side.H if state.h > state.a else Side.A
    periods = []
    h = a = 0
    for mark in projection.periods:
        periods.append((mark.h - h, mark.a - a))
        h, a = mark.h, mark.a
    tied = [mark for mark in marks if mark.h == mark.a]
    closest = min(marks, key=lambda m: (abs(m.h - m.a), -m.seq))
    return Report(
        game_id=state.game_id,
        snapshot=projection.snapshot,
        cursor=state.cursor,
        h=state.h,
        a=state.a,
        winner=winner,
        margin=abs(state.margin),
        periods=tuple(periods),
        overtimes=max(0, len(periods) - REGULATION_PERIODS),
        changes=state.changes,
        ties=state.ties,
        longest_run=_longest_run(marks),
        recovery_h=_largest_recovery(marks, Side.H),
        recovery_a=_largest_recovery(marks, Side.A),
        comeback=state.deficit_h if winner == Side.H else state.deficit_a,
        last_tied=tied[-1] if tied else None,
        closest=closest,
        highlights=select_highlights(marks),
        active=_active_period(marks),
        period_end_seq=projection.periods[-1].seq,
        final_seq=state.cursor,
    )
