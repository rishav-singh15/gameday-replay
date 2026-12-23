"""Provider-neutral ordering and typing: candidates in, canonical events out.

Invariants:
- Order comes only from the provider's running order after it is proved unique and contiguous.
  A clock is never used to sort, and a second order is used only to detect disagreement.
- Nothing is guessed. A row that cannot be represented faithfully becomes a :class:`Problem`,
  and any problem quarantines the whole game (decision D-012).
- Identical repeats of one source identity collapse and are counted. Conflicting repeats fail.
- Raw "End Period" and "End Game" rows are evidence, not plays. One canonical ``END_PERIOD``
  closes each period after its last play; the ``FINAL`` sentinel is added only by
  :func:`with_final`, which the builder calls after the audit admits the game.
- This module never sees reference scores. The auditor compares; the normalizer does not peek.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise

from gameday.domain import (
    MAX_EVENTS,
    MAX_PERIODS,
    DomainError,
    Event,
    Kind,
    Side,
    period_length_ms,
)
from gameday.providers import Candidate

__all__ = [
    "ClockError",
    "Marker",
    "NormalizedGame",
    "PeriodEnd",
    "Problem",
    "ProblemCode",
    "classify_clock",
    "end_markers",
    "ordered_events",
    "parse_clock",
    "with_final",
]

DERIVED_PREFIX = "gd-"


class ClockError(ValueError):
    """A clock is not in a verified grammar or is outside its period."""


class ProblemCode(StrEnum):
    """Stable quarantine codes. Schedule codes first, then play codes, then reconciliation."""

    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    NOT_COMPLETED = "NOT_COMPLETED"
    BAD_TIP = "BAD_TIP"
    SAME_TEAM = "SAME_TEAM"
    DUPLICATE_GAME = "DUPLICATE_GAME"
    REFERENCE_MISSING = "REFERENCE_MISSING"
    REFERENCE_INCONSISTENT = "REFERENCE_INCONSISTENT"
    NO_PLAYS = "NO_PLAYS"
    TOO_MANY_EVENTS = "TOO_MANY_EVENTS"
    SIDE_LABEL_CONFLICT = "SIDE_LABEL_CONFLICT"
    CONFLICTING_DUPLICATE = "CONFLICTING_DUPLICATE"
    ORDER_DUPLICATE = "ORDER_DUPLICATE"
    ORDER_GAP = "ORDER_GAP"
    ORDER_AMBIGUOUS = "ORDER_AMBIGUOUS"
    BAD_PERIOD = "BAD_PERIOD"
    BAD_CLOCK = "BAD_CLOCK"
    PERIOD_REVERSAL = "PERIOD_REVERSAL"
    PERIOD_GAP = "PERIOD_GAP"
    CLOCK_REVERSAL = "CLOCK_REVERSAL"
    KIND_CONFLICT = "KIND_CONFLICT"
    BAD_POINTS = "BAD_POINTS"
    UNMAPPED_SCORER = "UNMAPPED_SCORER"
    BAD_MARKER = "BAD_MARKER"
    SCORE_AFTER_END = "SCORE_AFTER_END"
    MISSING_PERIOD_END = "MISSING_PERIOD_END"
    PERIOD_COUNT = "PERIOD_COUNT"
    PERIOD_TOTAL = "PERIOD_TOTAL"
    FINAL_TOTAL = "FINAL_TOTAL"
    TIE_RULE = "TIE_RULE"
    SEQUENCE = "SEQUENCE"


@dataclass(frozen=True, slots=True)
class Problem:
    """One reason to quarantine a game, with source keys a person can look up."""

    code: ProblemCode
    detail: str
    source_keys: tuple[str, ...] = ()


class Marker(StrEnum):
    """How a period's end was established."""

    RAW = "raw"  # the provider published an end-of-period row at 0:00
    NEXT_PERIOD = "next_period"  # no row, but a later period has plays
    FINAL_STATUS = "final_status"  # no row in the last period; needs a completed status


@dataclass(frozen=True, slots=True)
class PeriodEnd:
    period: int
    seq: int
    marker: Marker


@dataclass(frozen=True, slots=True)
class NormalizedGame:
    """Canonical events without the ``FINAL`` sentinel, or the problems that prevent them."""

    game_id: str
    events: tuple[Event, ...]
    problems: tuple[Problem, ...]
    period_ends: tuple[PeriodEnd, ...] = ()
    raw_final_rows: int = 0
    counts: Mapping[str, int] = field(default_factory=dict)


# --------------------------------------------------------------------------------------------
# Clocks
# --------------------------------------------------------------------------------------------

_CLOCK_FORMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("M:SS", re.compile(r"(?P<m>\d{1,2}):(?P<s>[0-5]\d)")),
    ("M:SS.f", re.compile(r"(?P<m>\d{1,2}):(?P<s>[0-5]\d)\.(?P<f>\d{1,3})")),
    ("0:S.f", re.compile(r"(?P<m>0):(?P<s>\d)\.(?P<f>\d{1,3})")),
)
_ISO_FORM = re.compile(r"PT(?P<m>\d{1,2})M(?P<s>[0-5]\d)(?:\.(?P<f>\d{1,3}))?S")


def _millis(match: re.Match[str]) -> int:
    fraction = match.group("f") if "f" in match.re.groupindex else None
    seconds = Decimal(match.group("s")) + (Decimal(f"0.{fraction}") if fraction else 0)
    return int(Decimal(match.group("m")) * 60_000 + seconds * 1000)


def classify_clock(text: object) -> tuple[str, int] | None:
    """Return (form, milliseconds remaining) for an observed ESPN clock, else ``None``.

    ESPN 2019-2025 writes ``M:SS`` from one minute up, ``0:SS.f`` from ten seconds, and an
    unpadded ``0:S.f`` below ten seconds. Arithmetic is decimal, never floating point.
    """
    if not isinstance(text, str):
        return None
    for form, pattern in _CLOCK_FORMS:
        match = pattern.fullmatch(text)
        if match is not None:
            return form, _millis(match)
    return None


def parse_clock(text: object, period: int, *, iso: bool = False) -> int:
    """Milliseconds left in ``period``. ``iso`` selects the WNBA Stats ``PT08M12.00S`` form."""
    if iso:
        match = _ISO_FORM.fullmatch(text) if isinstance(text, str) else None
        millis = _millis(match) if match is not None else None
    else:
        parsed = classify_clock(text)
        millis = parsed[1] if parsed is not None else None
    if millis is None:
        raise ClockError(f"clock {str(text)[:20]!r} is not in a verified form")
    if millis > period_length_ms(period):
        raise ClockError(f"clock {text!r} exceeds period {period}")
    return millis


# --------------------------------------------------------------------------------------------
# Ordering
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Row:
    source: Candidate
    left_ms: int
    side: Side | None


class _Problems:
    """Collects problems, keeping at most a few examples per code."""

    def __init__(self) -> None:
        self._items: dict[ProblemCode, Problem] = {}
        self._keys: dict[ProblemCode, list[str]] = defaultdict(list)

    def add(self, code: ProblemCode, detail: str, *keys: str) -> None:
        if code not in self._items:
            self._items[code] = Problem(code, detail)
        kept = self._keys[code]
        kept.extend(key for key in keys if len(kept) < 6)

    def __bool__(self) -> bool:
        return bool(self._items)

    def result(self) -> tuple[Problem, ...]:
        return tuple(
            replace(problem, source_keys=tuple(self._keys[code]))
            for code, problem in self._items.items()
        )


def _collapse(candidates: Iterable[Candidate], problems: _Problems) -> tuple[list[Candidate], int]:
    """Collapse exact repeats of one source identity; report conflicting repeats."""
    seen: dict[str, Candidate] = {}
    collapsed = 0
    for row in candidates:
        first = seen.get(row.source_key)
        if first is None:
            seen[row.source_key] = row
        elif first == row:
            collapsed += 1
        else:
            problems.add(
                ProblemCode.CONFLICTING_DUPLICATE,
                "one source identity appears with different content",
                row.source_key,
            )
    return list(seen.values()), collapsed


def _check_running_order(rows: Sequence[Candidate], problems: _Problems) -> None:
    """The canonical order must be unique and contiguous. Same for the audit order if present."""
    orders: list[tuple[str, list[int]]] = [("canonical", [r.provider_order for r in rows])]
    if all(r.alt_order is not None for r in rows):
        orders.append(("audit", [r.alt_order for r in rows if r.alt_order is not None]))
    for label, values in orders:
        ordered = sorted(values)
        for before, after in pairwise(ordered):
            if after == before:
                problems.add(ProblemCode.ORDER_DUPLICATE, f"{label} order repeats {after}")
            elif after != before + 1:
                problems.add(ProblemCode.ORDER_GAP, f"{label} order jumps from {before} to {after}")


def _opposite_side_disagreement(rows: Sequence[_Row]) -> tuple[list[str], int]:
    """Compare both provider orders where scoring rows share a clock.

    Returns source keys of groups where the two orders disagree about which team scored first,
    and the number of groups that merely reorder one team's own baskets.
    """
    groups: dict[tuple[int, int], list[_Row]] = defaultdict(list)
    for row in rows:
        if row.source.scoring:
            groups[(row.source.period, row.left_ms)].append(row)
    conflicts: list[str] = []
    same_side = 0
    for group in groups.values():
        if len(group) < 2 or any(r.source.alt_order is None for r in group):
            continue
        canonical = sorted(group, key=lambda r: r.source.provider_order)
        audit = sorted(group, key=lambda r: r.source.alt_order or 0)
        if [r.side for r in canonical] != [r.side for r in audit]:
            conflicts.extend(r.source.source_key for r in canonical)
        elif [r.source.source_key for r in canonical] != [r.source.source_key for r in audit]:
            same_side += 1
    return conflicts, same_side


def ordered_events(
    game_id: str,
    candidates: Iterable[Candidate],
    *,
    home_id: str,
    away_id: str,
    iso_clock: bool = False,
) -> NormalizedGame:
    """Validate and order one game's candidates into canonical events.

    Input order does not matter: a permuted stream gives identical events. The result has no
    ``FINAL`` row, because this function has no evidence that the game ended.
    """
    problems = _Problems()
    unique, collapsed = _collapse(candidates, problems)
    counts: Counter[str] = Counter({"collapsed_duplicates": collapsed})
    if not unique:
        problems.add(ProblemCode.NO_PLAYS, "the source has no plays for this game")
        return NormalizedGame(game_id, (), problems.result(), counts=dict(counts))
    if len(unique) > MAX_EVENTS:
        problems.add(ProblemCode.TOO_MANY_EVENTS, f"{len(unique)} rows exceed {MAX_EVENTS}")
        return NormalizedGame(game_id, (), problems.result(), counts=dict(counts))
    _check_running_order(unique, problems)

    rows: list[_Row] = []
    for source in sorted(unique, key=lambda c: (c.provider_order, c.source_key)):
        key = source.source_key
        if (source.home_label or home_id) != home_id or (source.away_label or away_id) != away_id:
            problems.add(
                ProblemCode.SIDE_LABEL_CONFLICT,
                "a play names different home or away teams than the schedule",
                key,
            )
        if not 1 <= source.period <= MAX_PERIODS:
            problems.add(ProblemCode.BAD_PERIOD, f"period {source.period} is unsupported", key)
            continue
        try:
            left_ms = parse_clock(source.clock_text, source.period, iso=iso_clock)
        except ClockError as exc:
            problems.add(ProblemCode.BAD_CLOCK, str(exc), key)
            continue
        side = (
            Side.H if source.team_id == home_id else Side.A if source.team_id == away_id else None
        )
        rows.append(_Row(source, left_ms, side))
        _check_scoring(source, side, problems)
        if source.kind is None:
            counts["unknown_kinds"] += 1
        if source.points_rule is not None:
            counts[f"rule_{source.points_rule}"] += 1

    for before, after in pairwise(rows):
        _check_step(before, after, problems)
    conflicts, same_side = _opposite_side_disagreement(rows)
    counts["same_side_reorders"] = same_side
    if conflicts:
        problems.add(
            ProblemCode.ORDER_AMBIGUOUS,
            "the two provider orders disagree about which team scored first at one clock",
            *conflicts,
        )

    events, period_ends = end_markers(game_id, rows, problems)
    raw_final_rows = sum(1 for r in rows if r.source.kind == Kind.FINAL)
    counts["raw_final_rows"] = raw_final_rows
    counts["derived_period_ends"] = sum(1 for p in period_ends if p.marker != Marker.RAW)
    if problems:
        return NormalizedGame(
            game_id, (), problems.result(), tuple(period_ends), raw_final_rows, dict(counts)
        )
    return NormalizedGame(
        game_id, tuple(events), (), tuple(period_ends), raw_final_rows, dict(counts)
    )


def _check_scoring(source: Candidate, side: Side | None, problems: _Problems) -> None:
    key = source.source_key
    if source.scoring:
        if source.kind != Kind.SCORE:
            problems.add(
                ProblemCode.KIND_CONFLICT,
                f"{source.kind_text[:40]!r} is marked as a score but is not a shot or free throw",
                key,
            )
        if source.points not in (1, 2, 3):
            problems.add(ProblemCode.BAD_POINTS, f"a score is worth {source.points}", key)
        if side is None:
            problems.add(
                ProblemCode.UNMAPPED_SCORER, "a score belongs to neither scheduled team", key
            )
    elif source.kind == Kind.SCORE:
        problems.add(ProblemCode.KIND_CONFLICT, "a non-scoring row was mapped to SCORE", key)
    elif source.points != 0:
        problems.add(
            ProblemCode.BAD_POINTS, f"a non-scoring row carries {source.points} points", key
        )


def _check_step(before: _Row, after: _Row, problems: _Problems) -> None:
    key = after.source.source_key
    step = after.source.period - before.source.period
    if step < 0:
        problems.add(ProblemCode.PERIOD_REVERSAL, "a period starts again after a later one", key)
    elif step > 1:
        problems.add(ProblemCode.PERIOD_GAP, f"play jumps {step} periods", key)
    elif step == 0 and after.left_ms > before.left_ms:
        problems.add(
            ProblemCode.CLOCK_REVERSAL,
            f"the clock rises from {before.source.clock_text} to {after.source.clock_text}",
            key,
        )


def end_markers(
    game_id: str, rows: Sequence[_Row], problems: _Problems
) -> tuple[list[Event], list[PeriodEnd]]:
    """Build canonical events and close every period after its last play.

    A raw marker is accepted only at 0:00 with no later score in its period. Reviews and
    substitutions logged after the buzzer stay in the period, before the canonical marker. A
    period without a raw marker is closed provisionally and labelled, so the auditor can insist
    on independent totals before accepting it.
    """
    by_period: dict[int, list[_Row]] = defaultdict(list)
    for row in rows:
        by_period[row.source.period].append(row)
    if by_period and min(by_period) != 1:
        problems.add(ProblemCode.PERIOD_GAP, "the first recorded period is not Q1")

    events: list[Event] = []
    period_ends: list[PeriodEnd] = []
    last_period = max(by_period, default=0)
    for period in sorted(by_period):
        marker_key: str | None = None
        for row in by_period[period]:
            source = row.source
            if source.kind == Kind.END_PERIOD:
                if row.left_ms != 0:
                    problems.add(
                        ProblemCode.BAD_MARKER,
                        f"period {period} is marked ended at {source.clock_text}",
                        source.source_key,
                    )
                marker_key = marker_key or source.source_key
                continue
            if source.kind == Kind.FINAL:
                continue
            if marker_key is not None and source.scoring:
                problems.add(
                    ProblemCode.SCORE_AFTER_END,
                    f"a score follows the end marker of period {period}",
                    source.source_key,
                )
            event = _event(game_id, len(events) + 1, row, problems)
            if event is not None:
                events.append(event)
        marker = (
            Marker.RAW
            if marker_key is not None
            else Marker.NEXT_PERIOD
            if period < last_period
            else Marker.FINAL_STATUS
        )
        seq = len(events) + 1
        events.append(
            Event(
                game_id=game_id,
                seq=seq,
                source_key=marker_key or f"{DERIVED_PREFIX}end-p{period}",
                period=period,
                left_ms=0,
                kind=Kind.END_PERIOD,
            )
        )
        period_ends.append(PeriodEnd(period, seq, marker))
    return events, period_ends


def _event(game_id: str, seq: int, row: _Row, problems: _Problems) -> Event | None:
    source = row.source
    try:
        return Event(
            game_id=game_id,
            seq=seq,
            source_key=source.source_key,
            period=source.period,
            left_ms=row.left_ms,
            kind=source.kind if source.kind is not None else Kind.OTHER,
            side=row.side,
            points=source.points if source.scoring else 0,
        )
    except DomainError as exc:
        if not problems:  # otherwise the specific reason is already recorded
            problems.add(ProblemCode.SEQUENCE, str(exc), source.source_key)
        return None


def with_final(events: Sequence[Event]) -> tuple[Event, ...]:
    """Append the terminal sentinel. Call only after the audit has admitted the game."""
    if not events or events[-1].kind != Kind.END_PERIOD:
        raise DomainError("a game can only be closed after its last verified period")
    last = events[-1]
    sentinel = Event(
        game_id=last.game_id,
        seq=last.seq + 1,
        source_key=f"{DERIVED_PREFIX}final",
        period=last.period,
        left_ms=0,
        kind=Kind.FINAL,
    )
    return (*events, sentinel)
