"""ESPN WNBA adapter over SportsDataverse release files.

Invariants:
- Only the allowlisted columns below are read. Rebuilt scores, betting fields, possession and
  look-ahead columns, descriptions and coordinates never enter the process.
- The adapter renames, types and classifies. It does not order, deduplicate or total anything.
- Two source quirks are repaired by documented, counted rules and must still survive the audit's
  exact period reconciliation: 2019 publishes made free throws with a value of 0
  (``FREE_THROW_VALUE``), and a season whose regular games all share one venue is neutral even
  when the flag says otherwise (2020).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path

import pyarrow.parquet as pq

from gameday.domain import Kind
from gameday.providers import (
    Candidate,
    GameMeta,
    Profile,
    ProviderError,
    Reference,
    namespaced_id,
)
from gameday.providers.archive import (
    REGULAR_GAME_CODE,
    REGULAR_SEASON_TYPE,
    LinescoreError,
    parse_linescores,
    profile_files,
)

__all__ = ["EspnProvider", "classify_kind"]

LEAGUE = "WNBA"
FREE_THROW_VALUE = "FREE_THROW_VALUE"

SCHEDULE_COLUMNS = (
    "game_id",
    "season",
    "season_type",
    "type_abbreviation",
    "home_id",
    "away_id",
    "home_display_name",
    "away_display_name",
    "home_abbreviation",
    "away_abbreviation",
    "neutral_site",
    "time_valid",
    "game_date_time",
    "venue_id",
    "status_type_completed",
    "status_type_state",
    "status_type_name",
    "home_linescores",
    "away_linescores",
    "home_score",
    "away_score",
)
PLAY_COLUMNS = (
    "game_id",
    "id",
    "order_index",
    "game_play_number",
    "period_number",
    "clock_display_value",
    "type_text",
    "scoring_play",
    "score_value",
    "team_id",
    "home_team_id",
    "away_team_id",
)

# Reviewed vocabulary: every type_text seen in 2019-2025 releases, whitespace-normalised.
_SHOT = re.compile(r"(?:Shot|Layup|Dunk|Hook|Finger Roll)")
_EXACT: Mapping[str, Kind] = {
    "Defensive Rebound": Kind.REBOUND,
    "Offensive Rebound": Kind.REBOUND,
    "Substitution": Kind.SUB,
    "Full Timeout": Kind.TIMEOUT,
    "Short Timeout": Kind.TIMEOUT,
    "Official Timeout": Kind.TIMEOUT,
    "End Period": Kind.END_PERIOD,
    "End Game": Kind.FINAL,
    "Traveling": Kind.TURNOVER,
    "Offensive Charge": Kind.FOUL,
    "Defensive 3-Seconds Technical": Kind.FOUL,
    "Delay Technical": Kind.FOUL,
    "Too Many Players Technical": Kind.FOUL,
    "Flopping Technical": Kind.FOUL,
    "Excess Timeout Technical": Kind.FOUL,
    "Jumpball": Kind.OTHER,
    "Jump Ball": Kind.OTHER,
    "Delay of Game": Kind.OTHER,
    "Kicked Ball": Kind.OTHER,
    "Lane": Kind.OTHER,
    "Double Lane": Kind.OTHER,
    "Defensive Goaltending": Kind.OTHER,
    "Challenge": Kind.OTHER,
    "ejection": Kind.OTHER,
    "Not Available": Kind.OTHER,
    "No Timeout": Kind.OTHER,
    "No Turnover": Kind.OTHER,
    "No Foul": Kind.OTHER,
    "No Violation": Kind.OTHER,
}


def _clean(text: object) -> str:
    """Collapse whitespace; one 2019-2025 type contains a line break."""
    return " ".join(str(text).split())


def classify_kind(kind_text: str, scoring: bool) -> Kind | None:
    """Map a cleaned ``type_text`` to a canonical kind, or None when it is unknown.

    Shots and free throws are SCORE when made and MISS otherwise. A scoring flag on anything
    else is passed through as its own kind so the normalizer can report the contradiction.
    """
    exact = _EXACT.get(kind_text)
    if exact is not None:
        return exact
    if kind_text.startswith("Free Throw"):
        return Kind.SCORE if scoring else Kind.MISS
    if kind_text.endswith("Turnover"):
        return Kind.TURNOVER
    if "Foul" in kind_text:
        return Kind.FOUL
    if kind_text.startswith(("Ref-Initiated Review", "Coach's Challenge")):
        return Kind.OTHER
    if _SHOT.search(kind_text):
        return Kind.SCORE if scoring else Kind.MISS
    return None


def _utc_text(value: object) -> str | None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _team_id(raw: object) -> str:
    return namespaced_id("espn", f"t{raw}")


class EspnProvider:
    """One season of locked ESPN files. Files are read once and indexed by game."""

    name = "espn"

    def __init__(self, schedule: Path, plays: Path, season: int) -> None:
        self._schedule_path = schedule
        self._plays_path = plays
        self._season = season
        self._columns: dict[str, list[object]] | None = None
        self._rows: dict[str, list[int]] = {}

    def inspect(self, paths: Mapping[str, Path]) -> Profile:
        return profile_files(self.name, self._season, paths)

    def games(self) -> Iterable[tuple[GameMeta, Reference]]:
        table = pq.read_table(self._schedule_path, columns=list(SCHEDULE_COLUMNS))
        rows = table.to_pylist()
        regular = [r for r in rows if _is_regular(r)]
        single_venue = len(regular) > 1 and len({r["venue_id"] for r in regular}) == 1
        for row in rows:
            yield _meta(row, neutral_season=single_venue), _reference(row)

    def _load(self) -> dict[str, list[object]]:
        if self._columns is None:
            table = pq.read_table(self._plays_path, columns=list(PLAY_COLUMNS))
            self._columns = {name: table.column(name).to_pylist() for name in PLAY_COLUMNS}
            rows: dict[str, list[int]] = defaultdict(list)
            for index, raw in enumerate(self._columns["game_id"]):
                rows[namespaced_id(self.name, raw)].append(index)
            self._rows = dict(rows)
        return self._columns

    def plays(self, game_id: str) -> Iterable[Candidate]:
        columns = self._load()
        yield from self._candidates(game_id, columns)

    def play_game_ids(self) -> frozenset[str]:
        """Games that have at least one play, for orphan checks."""
        self._load()
        return frozenset(self._rows)

    def _candidates(self, game_id: str, columns: Mapping[str, list[object]]) -> Iterator[Candidate]:
        for i in self._rows.get(game_id, ()):
            kind_text = _clean(columns["type_text"][i])
            scoring = bool(columns["scoring_play"][i])
            points = _as_int(columns["score_value"][i] or 0)
            rule = None
            if scoring and points == 0 and kind_text.startswith("Free Throw"):
                points, rule = 1, FREE_THROW_VALUE
            team = columns["team_id"][i]
            home, away = columns["home_team_id"][i], columns["away_team_id"][i]
            yield Candidate(
                game_id=game_id,
                source_key=str(_as_int(columns["id"][i])),
                provider_order=_as_int(columns["order_index"][i]),
                alt_order=_as_int(columns["game_play_number"][i]),
                period=_as_int(columns["period_number"][i]),
                clock_text=str(columns["clock_display_value"][i]),
                kind=classify_kind(kind_text, scoring),
                kind_text=kind_text,
                team_id=_team_id(team) if team is not None else None,
                scoring=scoring,
                points=points,
                points_rule=rule,
                home_label=_team_id(home) if home is not None else None,
                away_label=_team_id(away) if away is not None else None,
            )


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderError(f"expected an integer, got {type(value).__name__}")
    return value


def _is_regular(row: Mapping[str, object]) -> bool:
    return (
        row["season_type"] == REGULAR_SEASON_TYPE and row["type_abbreviation"] == REGULAR_GAME_CODE
    )


def _meta(row: Mapping[str, object], *, neutral_season: bool) -> GameMeta:
    regular = _is_regular(row)
    return GameMeta(
        game_id=namespaced_id("espn", row["game_id"]),
        provider_game_id=str(row["game_id"]),
        league=LEAGUE,
        season=_as_int(row["season"]),
        season_type=_as_int(row["season_type"]),
        game_type=str(row["type_abbreviation"]),
        regular=regular,
        tip_utc=_utc_text(row["game_date_time"]) if row["time_valid"] else None,
        home_id=_team_id(row["home_id"]),
        away_id=_team_id(row["away_id"]),
        home_name=str(row["home_display_name"]),
        away_name=str(row["away_display_name"]),
        home_short=str(row["home_abbreviation"]),
        away_short=str(row["away_abbreviation"]),
        neutral=bool(row["neutral_site"]) or (regular and neutral_season),
    )


def _reference(row: Mapping[str, object]) -> Reference:
    try:
        home = parse_linescores(row["home_linescores"])
        away = parse_linescores(row["away_linescores"])
    except LinescoreError:
        home = away = ()
    completed = (
        bool(row["status_type_completed"])
        and row["status_type_state"] == "post"
        and row["status_type_name"] == "STATUS_FINAL"
    )
    return Reference(
        game_id=namespaced_id("espn", row["game_id"]),
        completed=completed,
        status=str(row["status_type_name"]),
        home_periods=home,
        away_periods=away,
        home_total=_as_int(row["home_score"] or 0),
        away_total=_as_int(row["away_score"] or 0),
    )
