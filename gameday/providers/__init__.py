"""Typed boundary between provider adapters and the shared normalizer.

Invariants:
- Adapters convert naming and typing only. They never order, deduplicate, score or apply
  basketball rules; the shared normalizer does that, the same way for every provider.
- :class:`Reference` values are private truth for the auditor. They must never reach the replay
  reducer, a pick selector, a model feature or anything shown before a game's end.
- Identifiers are text. Integer source IDs become provider-namespaced strings such as
  ``espn-401736326``; floats and booleans are refused so a play ID can never be rounded.
- Everything here is immutable and free of I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from gameday.domain import Kind

__all__ = [
    "PROVIDERS",
    "ROLES",
    "Candidate",
    "FieldProfile",
    "FileProfile",
    "GameMeta",
    "Profile",
    "Provider",
    "ProviderError",
    "Reference",
    "namespaced_id",
]

PROVIDERS: tuple[str, ...] = ("espn", "stats")
ROLES: tuple[str, ...] = ("schedule", "plays")

_RAW_ID = re.compile(r"[A-Za-z0-9_-]{1,48}")


class ProviderError(Exception):
    """A provider row or identifier cannot be represented faithfully."""


def namespaced_id(provider: str, raw: object) -> str:
    """Return ``"{provider}-{raw}"`` for an integer or safe text identifier.

    Leading zeros in text are preserved. Floats, booleans and anything outside
    ``[A-Za-z0-9_-]`` are rejected, so the result always matches the public ID pattern
    ``^[A-Za-z0-9_-]{1,64}$``.
    """
    if provider not in PROVIDERS:
        raise ProviderError(f"unknown provider {provider!r}")
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        raise ProviderError(f"identifier must be int or str, got {type(raw).__name__}")
    if isinstance(raw, int):
        if raw < 0:
            raise ProviderError("identifier must not be negative")
        text = str(raw)
    else:
        text = raw
    if not _RAW_ID.fullmatch(text):
        raise ProviderError("identifier must be 1-48 characters of letters, digits, _ or -")
    return f"{provider}-{text}"


@dataclass(frozen=True, slots=True)
class FieldProfile:
    """Observed type and missingness of one column."""

    name: str
    arrow_type: str
    null_count: int
    null_fraction: float


@dataclass(frozen=True, slots=True)
class FileProfile:
    """Identity and schema of one verified source file."""

    role: str
    filename: str
    sha256: str
    size: int
    rows: int
    row_groups: int
    schema_fingerprint: str
    fields: tuple[FieldProfile, ...]


@dataclass(frozen=True, slots=True)
class Profile:
    """What a provider's files actually contain, saved before any mapping is changed.

    ``metrics`` holds JSON-serializable counts; ``findings`` holds short observations a person
    should read; ``drift`` lists required columns that are missing or have an unexpected type.
    """

    provider: str
    season: int
    files: tuple[FileProfile, ...]
    metrics: Mapping[str, object]
    findings: tuple[str, ...]
    drift: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GameMeta:
    """Schedule facts known before tip. Contains no result.

    ``regular`` is the adapter's reading of the provider's competition codes: true only for a
    standard regular-season game. ``tip_utc`` is None when the source time is missing or
    flagged as unreliable.
    """

    game_id: str
    provider_game_id: str
    league: str
    season: int
    season_type: int
    game_type: str
    regular: bool
    tip_utc: str | None
    home_id: str
    away_id: str
    home_name: str
    away_name: str
    home_short: str
    away_short: str
    neutral: bool


@dataclass(frozen=True, slots=True)
class Reference:
    """Private outcome evidence used only for admission, audit, labels and earlier-game form.

    Period tuples are empty when the source line could not be parsed in a verified shape.
    """

    game_id: str
    completed: bool
    status: str
    home_periods: tuple[int, ...]
    away_periods: tuple[int, ...]
    home_total: int
    away_total: int


@dataclass(frozen=True, slots=True)
class Candidate:
    """One provider play with neutral names and Python types; no order or validity implied.

    ``provider_order`` is the provider's running order chosen as canonical for that source
    (ESPN ``order_index``). ``alt_order`` is independent ordering evidence kept for audit
    (ESPN ``game_play_number``). ``clock_text`` is verbatim; the normalizer parses it.
    ``kind`` is None when the source text is not in the adapter's reviewed vocabulary.
    ``points_rule`` names a documented repair applied by the adapter, for example
    ``FREE_THROW_VALUE`` when a made free throw is published with a zero value.
    ``home_label``/``away_label`` are the team IDs printed on the play row itself.
    """

    game_id: str
    source_key: str
    provider_order: int
    alt_order: int | None
    period: int
    clock_text: str
    kind: Kind | None
    kind_text: str
    team_id: str | None
    scoring: bool
    points: int
    points_rule: str | None = None
    home_label: str | None = None
    away_label: str | None = None
    athlete_id: str | None = None
    wallclock: str | None = None


@runtime_checkable
class Provider(Protocol):
    """Contract every source adapter implements (ESPN and the fictional fixture; Stats only if
    the fallback is activated)."""

    name: str

    def inspect(self, paths: Mapping[str, Path]) -> Profile:
        """Profile the provider's files without changing them."""
        ...

    def games(self) -> Iterable[tuple[GameMeta, Reference]]:
        """Yield pregame metadata with its private reference outcome."""
        ...

    def plays(self, game_id: str) -> Iterable[Candidate]:
        """Yield one game's plays in source file order."""
        ...
