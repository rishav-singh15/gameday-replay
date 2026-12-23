"""Independent admission: does a normalized game agree with its reference, exactly?

Invariants:
- This is the only module that sees canonical events and reference outcomes together. It
  returns a verdict and evidence; it never edits events or feeds a result back into them.
- A game is admitted only when it is in scope, completed, ordered without ambiguity, closed in
  every period, and equal to the reference in every period and in both totals.
- Every rejection keeps its reasons. Counts of rejected games are published by code; the full
  records stay in the private audit log.
- Agreement with a schedule from the same publisher checks the mapping. It cannot prove that no
  play is missing, so featured games still need a separate game book.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from gameday.domain import REGULATION_PERIODS, Event, Kind, Side
from gameday.normalize import (
    Marker,
    NormalizedGame,
    Problem,
    ProblemCode,
)
from gameday.providers import GameMeta, Reference

__all__ = [
    "AuditRecord",
    "admission",
    "check_order",
    "check_periods",
    "check_schedule",
    "period_totals",
    "reference_problems",
]


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """Everything needed to understand one game's verdict. Private: contains results."""

    game_id: str
    provider_game_id: str
    game_type: str
    tip_utc: str | None
    admitted: bool
    problems: tuple[Problem, ...]
    reference_status: str
    reference_home: tuple[int, ...]
    reference_away: tuple[int, ...]
    reference_total: tuple[int, int]
    computed_home: tuple[int, ...] = ()
    computed_away: tuple[int, ...] = ()
    period_end_markers: tuple[str, ...] = ()
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(problem.code.value for problem in self.problems)

    def to_json(self) -> dict[str, object]:
        """Serializable form for ``audit.jsonl``."""
        return {
            "game_id": self.game_id,
            "provider_game_id": self.provider_game_id,
            "game_type": self.game_type,
            "tip_utc": self.tip_utc,
            "admitted": self.admitted,
            "problems": [
                {"code": p.code.value, "detail": p.detail, "source_keys": list(p.source_keys)}
                for p in self.problems
            ],
            "reference": {
                "status": self.reference_status,
                "home": list(self.reference_home),
                "away": list(self.reference_away),
                "total": list(self.reference_total),
            },
            "computed": {"home": list(self.computed_home), "away": list(self.computed_away)},
            "period_end_markers": list(self.period_end_markers),
            "counts": dict(sorted(self.counts.items())),
        }


def reference_problems(reference: Reference) -> list[Problem]:
    """Can this reference be trusted at all? Used for replay admission and for earlier form."""
    problems = []
    if not reference.completed:
        problems.append(
            Problem(ProblemCode.NOT_COMPLETED, f"schedule status is {reference.status}")
        )
        return problems
    home, away = reference.home_periods, reference.away_periods
    if not home or not away:
        problems.append(
            Problem(ProblemCode.REFERENCE_MISSING, "period scores are missing or unverified")
        )
    elif len(home) != len(away) or len(home) < REGULATION_PERIODS:
        problems.append(
            Problem(ProblemCode.REFERENCE_INCONSISTENT, "period score lists have odd lengths")
        )
    elif sum(home) != reference.home_total or sum(away) != reference.away_total:
        problems.append(
            Problem(ProblemCode.REFERENCE_INCONSISTENT, "period scores do not add up to the total")
        )
    elif reference.home_total == reference.away_total:
        problems.append(Problem(ProblemCode.REFERENCE_INCONSISTENT, "the final score is tied"))
    return problems


def check_schedule(meta: GameMeta) -> list[Problem]:
    """Scope and identity checks that need no play data."""
    problems = []
    if not meta.regular:
        problems.append(
            Problem(
                ProblemCode.OUT_OF_SCOPE,
                f"season_type {meta.season_type}, game type {meta.game_type}",
            )
        )
    if meta.tip_utc is None:
        problems.append(Problem(ProblemCode.BAD_TIP, "no reliable tip time"))
    if meta.home_id == meta.away_id or meta.home_short == meta.away_short:
        problems.append(Problem(ProblemCode.SAME_TEAM, "the two sides are not distinct"))
    return problems


def check_order(events: Sequence[Event]) -> list[Problem]:
    """Re-verify the canonical stream without trusting the normalizer that produced it."""
    problems = []
    if [event.seq for event in events] != list(range(1, len(events) + 1)):
        problems.append(Problem(ProblemCode.SEQUENCE, "event numbers are not 1..n"))
    if len({event.source_key for event in events}) != len(events):
        problems.append(Problem(ProblemCode.SEQUENCE, "a source key repeats"))
    for before, after in pairwise(events):
        if after.period == before.period:
            if after.left_ms > before.left_ms:
                problems.append(
                    Problem(ProblemCode.CLOCK_REVERSAL, "the clock rises", (after.source_key,))
                )
            if before.kind == Kind.END_PERIOD:
                problems.append(
                    Problem(
                        ProblemCode.SEQUENCE, "a play follows its period's end", (after.source_key,)
                    )
                )
        elif after.period != before.period + 1 or before.kind != Kind.END_PERIOD:
            problems.append(
                Problem(
                    ProblemCode.SEQUENCE,
                    "a period starts before the previous one is closed",
                    (after.source_key,),
                )
            )
    if events and events[-1].kind != Kind.END_PERIOD:
        problems.append(Problem(ProblemCode.MISSING_PERIOD_END, "the last period is not closed"))
    return problems


def period_totals(events: Iterable[Event]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Points by period for each side, from scoring rows only."""
    totals: dict[int, dict[Side, int]] = {}
    for event in events:
        bucket = totals.setdefault(event.period, {Side.H: 0, Side.A: 0})
        if event.kind == Kind.SCORE and event.side is not None:
            bucket[event.side] += event.points
    periods = sorted(totals)
    return (
        tuple(totals[p][Side.H] for p in periods),
        tuple(totals[p][Side.A] for p in periods),
    )


def check_periods(game: NormalizedGame, reference: Reference) -> list[Problem]:
    """Compare every period and both totals, then the rule that only a tie extends play."""
    home, away = period_totals(game.events)
    problems = []
    expected = len(reference.home_periods)
    if len(home) != expected:
        problems.append(
            Problem(
                ProblemCode.PERIOD_COUNT,
                f"plays cover {len(home)} periods, the reference has {expected}",
            )
        )
        return problems
    for index in range(expected):
        pair = (home[index], away[index])
        wanted = (reference.home_periods[index], reference.away_periods[index])
        if pair != wanted:
            problems.append(
                Problem(
                    ProblemCode.PERIOD_TOTAL,
                    f"period {index + 1} adds {pair[0]}-{pair[1]}, reference "
                    f"{wanted[0]}-{wanted[1]}",
                )
            )
    if (sum(home), sum(away)) != (reference.home_total, reference.away_total):
        problems.append(
            Problem(
                ProblemCode.FINAL_TOTAL,
                f"plays add to {sum(home)}-{sum(away)}, reference "
                f"{reference.home_total}-{reference.away_total}",
            )
        )
    for period in range(REGULATION_PERIODS, expected + 1):
        level = sum(home[:period]) == sum(away[:period])
        if level != (period < expected):
            problems.append(
                Problem(
                    ProblemCode.TIE_RULE,
                    f"after period {period} the score is {'level' if level else 'decided'} but "
                    f"play {'stops' if period == expected else 'continues'}",
                )
            )
    derived = [end.period for end in game.period_ends if end.marker != Marker.RAW]
    if derived and problems:
        problems.append(
            Problem(
                ProblemCode.MISSING_PERIOD_END,
                f"period(s) {derived} have no end marker and the totals do not confirm them",
            )
        )
    return problems


def admission(meta: GameMeta, reference: Reference, game: NormalizedGame) -> AuditRecord:
    """Admit or quarantine one game. All applicable reasons are recorded, not just the first."""
    problems = [*check_schedule(meta), *reference_problems(reference), *game.problems]
    home: tuple[int, ...] = ()
    away: tuple[int, ...] = ()
    if game.events:
        home, away = period_totals(game.events)
        problems.extend(check_order(game.events))
        if reference.home_periods and reference.away_periods:
            problems.extend(check_periods(game, reference))
    elif not game.problems:
        problems.append(Problem(ProblemCode.NO_PLAYS, "the source has no plays for this game"))
    return AuditRecord(
        game_id=meta.game_id,
        provider_game_id=meta.provider_game_id,
        game_type=meta.game_type,
        tip_utc=meta.tip_utc,
        admitted=not problems,
        problems=tuple(problems),
        reference_status=reference.status,
        reference_home=reference.home_periods,
        reference_away=reference.away_periods,
        reference_total=(reference.home_total, reference.away_total),
        computed_home=home,
        computed_away=away,
        period_end_markers=tuple(end.marker.value for end in game.period_ends),
        counts=dict(game.counts),
    )
