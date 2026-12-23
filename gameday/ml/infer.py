"""Optional probability from a checked coefficient file, with arithmetic only.

Invariants:
- A model is a small JSON file of numbers. No pickle, code or remote file is ever loaded.
- Any doubt gives None: a missing or altered file, another league, a season the model was partly
  fitted on, an unsupported moment or a number that is not finite. There is no 50% fallback.
- A probability belongs to the last sampled play. It is returned with that play's position.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gameday.domain import Event
from gameday.ml.features import FEATURES, sample_minutes
from gameday.preview import Preview
from gameday.store import GameRow

__all__ = [
    "LogisticModel",
    "Prediction",
    "content_hash",
    "load_checked",
    "predict",
    "probability",
    "write_model",
]

MAX_BYTES = 64 * 1024
Finite = Field(allow_inf_nan=False)


class LogisticModel(BaseModel):
    """Everything needed to reproduce a probability, and where it came from."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    model_v: Literal["wp1"]
    target: Literal["home_win"]
    league: str = Field(min_length=2, max_length=16)
    features: list[str] = Field(min_length=1, max_length=len(FEATURES))
    means: list[float]
    scales: list[float]
    coefficients: list[float]
    intercept: float = Finite
    slope: float = Finite
    offset: float = Finite
    fitted_seasons: list[int] = Field(min_length=1)
    calibrated_season: int
    valid_from_season: int
    seed: int
    versions: dict[str, str]
    data_sha256: dict[str, str]
    report: dict[str, float]
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    def usable(self) -> bool:
        """Internal consistency that types alone do not express."""
        size = len(self.features)
        numbers = [*self.means, *self.scales, *self.coefficients]
        return (
            len(set(self.features)) == size
            and set(self.features) <= set(FEATURES)
            and [len(self.means), len(self.scales), len(self.coefficients)] == [size] * 3
            and all(math.isfinite(number) for number in numbers)
            and all(scale > 0 for scale in self.scales)
            and self.valid_from_season > max([self.calibrated_season, *self.fitted_seasons])
        )


@dataclass(frozen=True, slots=True)
class Prediction:
    """An estimated chance of a home win after one specific play."""

    home_win: float
    seq: int
    period: int
    left_ms: int


def content_hash(document: dict[str, object]) -> str:
    """Digest of a model document without its own digest field."""
    body = {key: value for key, value in document.items() if key != "content_sha256"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def write_model(path: Path, document: dict[str, object]) -> LogisticModel:
    """Validate, seal and save a model document."""
    body = LogisticModel.model_validate({**document, "content_sha256": "0" * 64}).model_dump()
    model = LogisticModel.model_validate({**body, "content_sha256": content_hash(body)})
    if not model.usable():
        raise ValueError("the model document is not consistent")
    path.write_text(
        json.dumps(model.model_dump(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return model


def load_checked(path: Path) -> LogisticModel | None:
    """The model, or None if the file is missing, altered or inconsistent."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
        model = LogisticModel.model_validate(document)
        intact = model.content_sha256 == content_hash(document)
    except (OSError, ValueError, TypeError, ValidationError):
        return None
    return model if intact and model.usable() else None


def probability(model: LogisticModel, values: Sequence[float]) -> float | None:
    """Calibrated chance of a home win for one full feature vector."""
    by_name = dict(zip(FEATURES, values, strict=True))
    if not all(math.isfinite(value) for value in values):
        return None
    logit = model.intercept
    for name, mean, scale, weight in zip(
        model.features, model.means, model.scales, model.coefficients, strict=True
    ):
        # A missing form difference stays at zero after centring, as it did in training.
        absent = name == "form_margin" and by_name["form_missing"] == 1.0
        logit += 0.0 if absent else weight * (by_name[name] - mean) / scale
    logit = model.slope * logit + model.offset
    if not math.isfinite(logit):
        return None
    return 1 / (1 + math.exp(-logit)) if logit >= 0 else math.exp(logit) / (1 + math.exp(logit))


def predict(
    snapshot: str,
    game: GameRow,
    prefix: Sequence[Event],
    preview: Preview,
    model: LogisticModel | None,
) -> Prediction | None:
    """Probability at the latest sampled play of ``prefix``, or None when it does not apply."""
    if model is None or game.league != model.league or game.season < model.valid_from_season:
        return None
    samples = sample_minutes(snapshot, game.id, prefix, preview, neutral=game.neutral)
    if not samples:
        return None
    latest = samples[-1]
    value = probability(model, latest.values)
    if value is None:
        return None
    return Prediction(value, latest.seq, latest.period, latest.left_ms)
