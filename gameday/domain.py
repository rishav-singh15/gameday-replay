"""Immutable basketball values shared by every layer.

Invariants:
- No I/O, no framework and no third-party imports, so the reducer and the API stay small.
- Records are frozen. A change is a new value, never a mutation.
- Playing time is integer milliseconds. ``seq`` is the only ordering key; clocks may repeat.
- Points come only from ``SCORE`` events: exactly 1, 2 or 3 for exactly one side.
- ``END_PERIOD`` and ``FINAL`` sit at 0:00 and never score. ``FINAL`` is a sentinel that the
  offline builder adds after the last verified period, never a provider row.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "MAX_EVENTS",
    "NEITHER",
    "REGULATION_MS",
    "REGULATION_PERIODS",
    "RULES_VERSION",
    "SCHEMA_VERSION",
    "TEMPLATE_VERSION",
    "DomainError",
    "Event",
    "Flag",
    "Kind",
    "Phase",
    "Pick",
    "PickStatus",
    "PickType",
    "ReasonCode",
    "Resolution",
    "Response",
    "Side",
    "Signal",
    "State",
    "clock_label",
    "elapsed_ms",
    "number_word",
    "period_label",
    "period_length_ms",
]

RULES_VERSION = "r1"
SCHEMA_VERSION = 1
TEMPLATE_VERSION = "c1"
MAX_EVENTS = 1500
MAX_PERIODS = 14
REGULATION_PERIODS = 4
REGULATION_MS = 2_400_000
QUARTER_MS = 600_000
OVERTIME_MS = 300_000
NEITHER = "N"


class DomainError(ValueError):
    """A value breaks a basketball or ordering invariant."""


class Side(StrEnum):
    """Home or away. Codes are stable; team names are added only for display."""

    H = "H"
    A = "A"

    @property
    def other(self) -> Side:
        return Side.A if self == Side.H else Side.H

    @property
    def sign(self) -> int:
        """Home is the positive direction for margins and runs."""
        return 1 if self == Side.H else -1


class Kind(StrEnum):
    SCORE = "SCORE"
    MISS = "MISS"
    REBOUND = "REBOUND"
    TURNOVER = "TURNOVER"
    FOUL = "FOUL"
    SUB = "SUB"
    TIMEOUT = "TIMEOUT"
    OTHER = "OTHER"
    END_PERIOD = "END_PERIOD"
    FINAL = "FINAL"


class Phase(StrEnum):
    PRE = "PRE"
    GAME = "GAME"
    FINAL = "FINAL"
    INVALID = "INVALID"


class Flag(StrEnum):
    """Signal reasons in priority order, then the two reasons that are not signals."""

    RECOVERY = "RECOVERY"
    LEAD_CHANGE = "LEAD_CHANGE"
    RUN = "RUN"
    EXCITEMENT = "EXCITEMENT"
    SCORING_UPDATE = "SCORING_UPDATE"
    PREGAME = "PREGAME"


class PickType(StrEnum):
    WIN = "WIN"
    NEXT = "NEXT"


class PickStatus(StrEnum):
    OPEN = "OPEN"
    LOCKED = "LOCKED"
    SETTLED = "SETTLED"
    VOID = "VOID"


class ReasonCode(StrEnum):
    """Why a pick settled or was voided."""

    FIRST_SCORE = "FIRST_SCORE"
    PERIOD_EMPTY = "PERIOD_EMPTY"
    FINAL_WINNER = "FINAL_WINNER"
    INCOMPLETE = "INCOMPLETE"
    AMBIGUOUS = "AMBIGUOUS"
    CORRECTED = "CORRECTED"


# --------------------------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------------------------


def period_length_ms(period: int) -> int:
    """Four quarters of ten minutes, then five-minute overtime periods."""
    if period < 1:
        raise DomainError("periods start at 1")
    return QUARTER_MS if period <= REGULATION_PERIODS else OVERTIME_MS


def elapsed_ms(period: int, left_ms: int) -> int:
    """Playing time since tip. Q4 0:00 and OT1 5:00 are both 2,400,000 ms."""
    length = period_length_ms(period)
    if not 0 <= left_ms <= length:
        raise DomainError(f"clock {left_ms} ms is outside period {period}")
    before = QUARTER_MS * min(period - 1, REGULATION_PERIODS) + OVERTIME_MS * max(period - 5, 0)
    return before + length - left_ms


def period_label(period: int) -> str:
    """Q1 to Q4, then OT1, OT2 and so on."""
    return f"Q{period}" if period <= REGULATION_PERIODS else f"OT{period - REGULATION_PERIODS}"


def clock_label(left_ms: int) -> str:
    """Game-clock text: M:SS from one minute up, 0:SS.t below one minute."""
    if left_ms < 0:
        raise DomainError("clock cannot be negative")
    minutes, rest = divmod(left_ms, 60_000)
    if minutes:
        return f"{minutes}:{rest // 1000:02d}"
    return f"0:{rest // 1000:02d}.{rest % 1000 // 100}"


_WORDS = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty",
)  # fmt: skip


def number_word(value: int) -> str:
    """Words up to twenty, digits beyond."""
    return _WORDS[value] if 0 <= value < len(_WORDS) else str(value)


# --------------------------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Event:
    """One canonical row. ``(game_id, seq)`` identifies it inside a snapshot."""

    game_id: str
    seq: int
    source_key: str
    period: int
    left_ms: int
    kind: Kind
    side: Side | None = None
    points: int = 0
    player: str | None = None
    observed_utc: str | None = None

    def __post_init__(self) -> None:
        if self.seq < 1:
            raise DomainError("seq starts at 1")
        if not 1 <= self.period <= MAX_PERIODS:
            raise DomainError(f"unsupported period {self.period}")
        if not 0 <= self.left_ms <= period_length_ms(self.period):
            raise DomainError(f"event {self.seq}: clock is outside its period")
        if self.kind == Kind.SCORE:
            if self.side is None or self.points not in (1, 2, 3):
                raise DomainError(f"event {self.seq}: a score needs one side and 1-3 points")
        elif self.points != 0:
            raise DomainError(f"event {self.seq}: only a score may carry points")
        if self.kind in (Kind.END_PERIOD, Kind.FINAL) and self.left_ms != 0:
            raise DomainError(f"event {self.seq}: a period can only end at 0:00")

    @property
    def elapsed(self) -> int:
        return elapsed_ms(self.period, self.left_ms)


@dataclass(frozen=True, slots=True)
class State:
    """The scoreboard after applying events ``1..cursor``."""

    game_id: str
    cursor: int = 0
    period: int = 1
    left_ms: int = QUARTER_MS
    h: int = 0
    a: int = 0
    phase: Phase = Phase.PRE
    leader: Side | None = None
    run: int = 0
    changes: int = 0
    ties: int = 0
    deficit_h: int = 0
    deficit_a: int = 0
    recent: tuple[Event, ...] = ()

    @property
    def margin(self) -> int:
        """Home minus away."""
        return self.h - self.a

    @property
    def elapsed(self) -> int:
        return elapsed_ms(self.period, self.left_ms)


@dataclass(frozen=True, slots=True)
class Signal:
    """Interpretable description of recent scoring at one cursor.

    ``delta120``, ``run`` and ``margin`` are home-positive. ``excitement`` is an editorial
    0-100 heuristic. It is not a probability, a measure of viewers or a cause of anything.
    """

    seq: int
    delta120: int
    run: int
    lead_changed: bool
    recovery: int
    excitement: int
    flags: tuple[Flag, ...]
    evidence: tuple[int, ...]
    explanation: str
    margin: int
    scoring_rows: int
    elapsed: int

    @property
    def coverage_ms(self) -> int:
        """How much of the two-minute window has actually been played."""
        return min(self.elapsed, 120_000)


@dataclass(frozen=True, slots=True)
class Pick:
    """One question. Its identity and wording never change inside a snapshot."""

    id: str
    type: PickType
    question: str
    note: str
    options: tuple[str, ...]
    opened: int
    period: int
    left_ms: int
    h: int
    a: int
    trigger: tuple[int, ...]
    reason_code: Flag
    reason: str
    rules_v: str = RULES_VERSION


@dataclass(frozen=True, slots=True)
class Response:
    """A visitor's own decision. Lives only in that visitor's session. ``code`` None is a skip."""

    epoch: int
    pick_id: str
    code: str | None
    lock_cursor: int
    elapsed_ms: int

    def __post_init__(self) -> None:
        if self.elapsed_ms < 0:
            raise DomainError("response time cannot be negative")


@dataclass(frozen=True, slots=True)
class Resolution:
    """The basketball outcome of a pick, identical for every visitor.

    ``checked_from``/``checked_to`` bound the events that were examined after the lock.
    """

    pick_id: str
    status: PickStatus
    lock_cursor: int | None = None
    settled_cursor: int | None = None
    answer: str | None = None
    reason_code: ReasonCode | None = None
    evidence: tuple[int, ...] = ()
    detail: str = ""
    settled_period: int | None = None
    settled_left_ms: int | None = None
    points: int = 0
    h: int | None = None
    a: int | None = None
    checked_from: int | None = None
    checked_to: int | None = None
