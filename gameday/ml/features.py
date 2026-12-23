"""Features of one moment, computed only from the plays up to that moment.

Invariants:
- A sample is the first play at or after each elapsed regulation minute, inside that minute.
  Whether a play is a sample depends on the plays before it, never on the plays after it.
- Period markers, the final and overtime are never sampled.
- No label, game id, clock of a later play, row count, odds or outside probability is a feature.
  Labels live in another structure and are joined only during fitting.
- This module needs no third-party package, so training and later inference share it.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from gameday.domain import REGULATION_MS, REGULATION_PERIODS, Event, Kind, Phase
from gameday.preview import Preview
from gameday.replay import Projection, initial, reduce_event

__all__ = ["FEATURES", "MINUTES", "Sample", "as_of_features", "sample_minutes"]

FEATURES = (
    "margin",
    "time_left",
    "margin_over_time",
    "delta120",
    "run",
    "form_margin",
    "form_missing",
    "neutral",
)
MINUTES = range(1, 40)
RUN_CLIP = 12
_MARKERS = (Kind.END_PERIOD, Kind.FINAL)


@dataclass(frozen=True, slots=True)
class Sample:
    """One moment of one game. ``values`` follow :data:`FEATURES`; none of them is a label."""

    game_id: str
    seq: int
    minute: int
    period: int
    left_ms: int
    margin: int
    values: tuple[float, ...]

    @property
    def seconds_left(self) -> float:
        """Regulation seconds left at this play."""
        quarters = REGULATION_PERIODS - self.period
        return (quarters * (REGULATION_MS // REGULATION_PERIODS) + self.left_ms) / 1000


def as_of_features(projection: Projection, preview: Preview, *, neutral: bool) -> tuple[float, ...]:
    """The feature vector after the latest play of ``projection``.

    ``form_margin`` is the difference between the sides' mean margins over up to five earlier
    games. It is 0 with ``form_missing`` = 1 when either side has fewer than three.
    """
    state, signal = projection.state, projection.signal
    if signal is None or state.phase != Phase.GAME or state.period > REGULATION_PERIODS:
        raise ValueError("features exist only during regulation")
    left = (REGULATION_MS - state.elapsed) / 1000
    home, away = preview.home.mean_margin, preview.away.mean_margin
    missing = home is None or away is None
    return (
        float(state.margin),
        left / (REGULATION_MS / 1000),
        state.margin / math.sqrt(1 + left / 60),
        float(signal.delta120),
        float(max(-RUN_CLIP, min(RUN_CLIP, state.run))),
        0.0 if home is None or away is None else float(home - away),
        float(missing),
        float(neutral),
    )


def sample_minutes(
    snapshot: str, game_id: str, events: Iterable[Event], preview: Preview, *, neutral: bool
) -> list[Sample]:
    """Every eligible moment of a prefix, in order. A longer prefix only appends samples."""
    samples: list[Sample] = []
    projection = initial(snapshot, game_id)
    reached = 0
    for event in events:
        projection = reduce_event(projection, event)
        state = projection.state
        if state.phase != Phase.GAME or state.period > REGULATION_PERIODS:
            break
        minute = state.elapsed // 60_000
        if event.kind in _MARKERS or minute <= reached or minute not in MINUTES:
            continue
        reached = minute
        samples.append(
            Sample(
                game_id=game_id,
                seq=event.seq,
                minute=minute,
                period=state.period,
                left_ms=state.left_ms,
                margin=state.margin,
                values=as_of_features(projection, preview, neutral=neutral),
            )
        )
    return samples
