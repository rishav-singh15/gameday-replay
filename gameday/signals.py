"""Scoring momentum and the excitement heuristic, rules r1.

Invariants:
- Works from a running :class:`Track` and one event at a time, so nothing here can look ahead.
- All arithmetic is integer. The excitement score is rounded once, half up.
- Home is the positive direction. A "run" is unanswered points, not possessions.
- Flags are raised only on scoring rows. Every raw flag is kept for statistics; the display
  list is debounced separately and never rewritten later.
- The excitement score is an editorial weighting. It is not a probability, a cause, or a
  measurement of anybody watching.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from gameday.domain import (
    REGULATION_MS,
    Event,
    Flag,
    Kind,
    Side,
    Signal,
    clock_label,
    number_word,
)

__all__ = [
    "EXCITE_HIGH",
    "HIGHLIGHT_GAP_MS",
    "RUN_POINTS",
    "WINDOW_MS",
    "Component",
    "ScoreRow",
    "Track",
    "Trail",
    "admit_highlight",
    "components",
    "detect",
    "excitement",
    "explain",
    "update_window",
]

WINDOW_MS = 120_000
RUN_POINTS = 6
EXCITE_HIGH = 65
EXCITE_REARM = 50
RECOVERY_DEFICIT = 8
RECOVERY_GAIN = 6
RECOVERY_WITHIN = 3
HIGHLIGHT_GAP_MS = 45_000

CLOSE_WEIGHT, RUN_WEIGHT, LEAD_WEIGHT, TIME_WEIGHT, ACTIVITY_WEIGHT = 35, 25, 20, 15, 5
CLOSE_SPAN, RUN_SPAN, ACTIVITY_SPAN = 10, 8, 6


@dataclass(frozen=True, slots=True)
class ScoreRow:
    """A scoring row inside the two-minute window. ``signed`` points are home-positive."""

    seq: int
    at: int
    signed: int


@dataclass(frozen=True, slots=True)
class Trail:
    """One side's current, or most recently erased, deficit.

    ``peak`` is the deepest deficit since that side last had a nonnegative margin and
    ``low_seq`` the latest row at that depth. A new episode starts when the side falls behind
    again from level or ahead, which also re-arms the recovery flag.
    """

    peak: int = 0
    low_seq: int = 0
    flagged: bool = False


@dataclass(frozen=True, slots=True)
class Track:
    """Everything the signal rules need to remember between events."""

    h: int = 0
    a: int = 0
    leader: int = 0
    run: int = 0
    run_seqs: tuple[int, ...] = ()
    window: tuple[ScoreRow, ...] = ()
    changes: int = 0
    ties: int = 0
    trail_h: Trail = Trail()
    trail_a: Trail = Trail()
    max_deficit_h: int = 0
    max_deficit_a: int = 0
    armed: bool = True
    last_highlight: int | None = None


@dataclass(frozen=True, slots=True)
class Component:
    """One weighted part of the excitement score, for display."""

    label: str
    weight: int
    points: float
    raw: str


def _sign(value: int) -> int:
    return (value > 0) - (value < 0)


def excitement(margin: int, run: int, lead_changed: bool, at: int, scoring_rows: int) -> int:
    """35C + 25R + 20B + 15T + 5J, rounded half up, in exact integer arithmetic.

    C closeness of the score, R size of the run, B this row changed the lead, T share of
    regulation played, J scoring rows in the window.
    """
    unit = REGULATION_MS  # common denominator: divisible by 10, 8 and 6
    total = (
        CLOSE_WEIGHT * max(0, CLOSE_SPAN - abs(margin)) * (unit // CLOSE_SPAN)
        + RUN_WEIGHT * min(RUN_SPAN, abs(run)) * (unit // RUN_SPAN)
        + LEAD_WEIGHT * int(lead_changed) * unit
        + TIME_WEIGHT * min(at, unit)
        + ACTIVITY_WEIGHT * min(ACTIVITY_SPAN, scoring_rows) * (unit // ACTIVITY_SPAN)
    )
    return (2 * total + unit) // (2 * unit)


def components(signal: Signal) -> tuple[Component, ...]:
    """The five weighted parts behind ``signal.excitement``, with their raw values."""
    closeness = max(0, CLOSE_SPAN - abs(signal.margin)) / CLOSE_SPAN
    run = min(RUN_SPAN, abs(signal.run)) / RUN_SPAN
    time = min(signal.elapsed, REGULATION_MS) / REGULATION_MS
    activity = min(ACTIVITY_SPAN, signal.scoring_rows) / ACTIVITY_SPAN
    minutes = clock_label(signal.elapsed).split(".")[0]
    return (
        Component(
            "Closeness", CLOSE_WEIGHT, CLOSE_WEIGHT * closeness, f"margin {signal.margin:+d}"
        ),
        Component("Run", RUN_WEIGHT, RUN_WEIGHT * run, f"{abs(signal.run)} unanswered"),
        Component(
            "Lead change",
            LEAD_WEIGHT,
            float(LEAD_WEIGHT * signal.lead_changed),
            "yes" if signal.lead_changed else "no",
        ),
        Component("Time played", TIME_WEIGHT, TIME_WEIGHT * time, f"{minutes} elapsed"),
        Component(
            "Recent scores",
            ACTIVITY_WEIGHT,
            ACTIVITY_WEIGHT * activity,
            f"{signal.scoring_rows} in two minutes",
        ),
    )


def _advance_trail(trail: Trail, before: int, after: int, seq: int) -> Trail:
    """Move one side's deficit from ``before`` to ``after`` (both nonnegative)."""
    if after == 0:
        return trail
    if before == 0:
        return Trail(peak=after, low_seq=seq)
    if after >= trail.peak:
        return replace(trail, peak=after, low_seq=seq)
    return trail


def update_window(track: Track, event: Event) -> tuple[Track, bool]:
    """Fold one event into the track. Returns the new track and whether the lead changed.

    The window keeps scores with ``now - 120 s < time <= now``: a score exactly 120 seconds old
    has left it. Periods share one elapsed clock, so a break does not clear a run or the window.
    """
    now = event.elapsed
    window = tuple(row for row in track.window if row.at > now - WINDOW_MS)
    if event.kind != Kind.SCORE or event.side is None:
        return replace(track, window=window), False

    signed = event.points * event.side.sign
    before = track.h - track.a
    h = track.h + (event.points if event.side == Side.H else 0)
    a = track.a + (event.points if event.side == Side.A else 0)
    margin = h - a
    same_side = _sign(track.run) == event.side.sign
    lead = _sign(margin)
    changed = lead != 0 and track.leader != 0 and lead != track.leader
    return (
        Track(
            h=h,
            a=a,
            leader=lead or track.leader,
            run=track.run + signed if same_side else signed,
            run_seqs=(*track.run_seqs, event.seq) if same_side else (event.seq,),
            window=(*window, ScoreRow(event.seq, now, signed)),
            changes=track.changes + int(changed),
            ties=track.ties + int(margin == 0),
            trail_h=_advance_trail(track.trail_h, max(0, -before), max(0, -margin), event.seq),
            trail_a=_advance_trail(track.trail_a, max(0, before), max(0, margin), event.seq),
            max_deficit_h=max(track.max_deficit_h, -margin),
            max_deficit_a=max(track.max_deficit_a, margin),
            armed=track.armed,
            last_highlight=track.last_highlight,
        ),
        changed,
    )


def detect(before: Track, track: Track, event: Event, lead_changed: bool) -> tuple[Track, Signal]:
    """Evaluate r1 on the state after ``event``. Updates the re-arm bookkeeping."""
    margin = track.h - track.a
    now = event.elapsed
    scored = event.kind == Kind.SCORE and event.side is not None
    score = excitement(margin, track.run, lead_changed, now, len(track.window))

    side = Side.H if track.run > 0 else Side.A
    trail = track.trail_h if side == Side.H else track.trail_a
    deficit = max(0, -margin * side.sign)
    recovery = trail.peak - deficit if track.run else 0

    flags: list[Flag] = []
    evidence: set[int] = {row.seq for row in track.window}
    if scored:
        contributing: set[int] = set()
        if (
            not trail.flagged
            and trail.peak >= RECOVERY_DEFICIT
            and recovery >= RECOVERY_GAIN
            and deficit <= RECOVERY_WITHIN
        ):
            flags.append(Flag.RECOVERY)
            contributing |= {trail.low_seq, event.seq}
            flagged = replace(trail, flagged=True)
            track = (
                replace(track, trail_h=flagged)
                if side == Side.H
                else replace(track, trail_a=flagged)
            )
        if lead_changed:
            flags.append(Flag.LEAD_CHANGE)
            contributing |= set(track.run_seqs)
        previous = abs(before.run) if _sign(before.run) == _sign(track.run) else 0
        if abs(track.run) >= RUN_POINTS > previous:
            flags.append(Flag.RUN)
            contributing |= set(track.run_seqs)
        if track.armed and score >= EXCITE_HIGH:
            flags.append(Flag.EXCITEMENT)
            contributing |= {row.seq for row in track.window}
            track = replace(track, armed=False)
        elif score < EXCITE_REARM:
            track = replace(track, armed=True)
        if flags:
            evidence = contributing

    signal = Signal(
        seq=event.seq,
        delta120=sum(row.signed for row in track.window),
        run=track.run,
        lead_changed=lead_changed,
        recovery=recovery,
        excitement=score,
        flags=tuple(flags),
        evidence=tuple(sorted(evidence)),
        explanation="",
        margin=margin,
        scoring_rows=len(track.window),
        elapsed=now,
    )
    return track, replace(signal, explanation=explain(signal, trail.peak, deficit))


def _standing(deficit: int, margin: int) -> str:
    if deficit:
        return f"now within {number_word(deficit)}"
    return "now level" if margin == 0 else "now ahead"


def explain(signal: Signal, peak: int = 0, deficit: int = 0) -> str:
    """One plain fragment without team names, built only from the signal's own values."""
    recovered = Flag.RECOVERY in signal.flags
    details = []
    if Flag.RUN in signal.flags:
        details.append(f"{number_word(abs(signal.run))} unanswered points")
    if Flag.LEAD_CHANGE in signal.flags and not recovered:
        details.append("a new lead")
    text = " and ".join(details)
    if recovered:
        standing = f"down {number_word(peak)}, {_standing(deficit, signal.margin)}"
        text = f"{standing}, with {text}" if text else standing
    if not text and Flag.EXCITEMENT in signal.flags:
        text = f"a close, busy stretch (excitement {signal.excitement})"
    if text:
        return text[0].upper() + text[1:]
    if signal.coverage_ms >= WINDOW_MS:
        span = "the last two minutes"
    else:
        span = f"the first {clock_label(signal.coverage_ms).split('.')[0]}"
    if not signal.scoring_rows:
        return f"No scoring in {span}"
    if signal.delta120 == 0:
        return f"Level scoring over {span}"
    leader = "Home" if signal.delta120 > 0 else "Away"
    return f"{leader} by {abs(signal.delta120)} over {span}"


def admit_highlight(track: Track, signal: Signal) -> tuple[Track, bool]:
    """Should a flagged row be shown? At most one per 45 playing seconds, keeping the first."""
    if not signal.flags:
        return track, False
    last = track.last_highlight
    if last is not None and signal.elapsed - last < HIGHLIGHT_GAP_MS:
        return track, False
    return replace(track, last_highlight=signal.elapsed), True
