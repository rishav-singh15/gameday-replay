"""Original fictional games behind the same provider contract as real sources.

Invariants:
- Everything comes from one reviewed JSON file written for this project. No row is historical,
  and every team, date and result is invented.
- Rows pass through the same normalizer, audit and builder as provider data, so the public demo
  exercises the real pipeline.
- A play is one short line: ``clock side kind [points]``. Optional ``key=``, ``order=`` and
  ``alt=`` fields let a test describe duplicate or badly ordered sources.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from gameday.domain import Kind
from gameday.providers import (
    Candidate,
    GameMeta,
    Profile,
    ProviderError,
    Reference,
)

__all__ = ["ATTRIBUTION", "FixtureProvider"]

ATTRIBUTION = "Synthetic example · original fictional games · no historical result"
FORMAT = 1
VARIANT_TIP = "2025-07-12T20:00:00Z"


class FixtureProvider:
    """Reads ``tests/fixtures/games.json``.

    ``section="games"`` yields the fictional schedule and the replayable demo games.
    ``section="variants"`` yields small streams used only by tests.
    """

    name = "synthetic"

    def __init__(self, path: Path, section: Literal["games", "variants"] = "games") -> None:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError(f"cannot read {path.name}: {type(exc).__name__}") from None
        if document.get("format") != FORMAT:
            raise ProviderError(f"{path.name} has an unsupported format")
        self._document = document
        self._section = section
        self._plays: dict[str, Mapping[str, list[str]]] = {}
        if section == "games":
            for game in document["games"]:
                self._plays[game["id"]] = game["plays"]
        else:
            for name, variant in document["variants"].items():
                self._plays[f"var-{name}"] = variant["plays"]

    def inspect(self, paths: Mapping[str, Path]) -> Profile:
        rows = sum(len(p) for plays in self._plays.values() for p in plays.values())
        return Profile(
            provider=self.name,
            season=int(self._document["season"]),
            files=(),
            metrics={"games": len(self._plays), "rows": rows},
            findings=("Fictional data only.",),
            drift=(),
        )

    def _team(self, team_id: str) -> tuple[str, str]:
        name, short = self._document["teams"][team_id]
        return str(name), str(short)

    def _pair(
        self,
        game_id: str,
        tip_utc: str,
        home: str,
        away: str,
        home_periods: Iterable[int],
        away_periods: Iterable[int],
    ) -> tuple[GameMeta, Reference]:
        home_name, home_short = self._team(home)
        away_name, away_short = self._team(away)
        home_line, away_line = tuple(home_periods), tuple(away_periods)
        meta = GameMeta(
            game_id=game_id,
            provider_game_id=game_id,
            league=str(self._document["league"]),
            season=int(self._document["season"]),
            season_type=2,
            game_type="STD",
            regular=True,
            tip_utc=tip_utc,
            home_id=home,
            away_id=away,
            home_name=home_name,
            away_name=away_name,
            home_short=home_short,
            away_short=away_short,
            neutral=False,
        )
        reference = Reference(
            game_id=game_id,
            completed=True,
            status="STATUS_FINAL",
            home_periods=home_line,
            away_periods=away_line,
            home_total=sum(home_line),
            away_total=sum(away_line),
        )
        return meta, reference

    def games(self) -> Iterable[tuple[GameMeta, Reference]]:
        if self._section == "variants":
            for name, variant in self._document["variants"].items():
                yield self._pair(
                    f"var-{name}",
                    VARIANT_TIP,
                    "syn-h",
                    "syn-a",
                    variant["home_periods"],
                    variant["away_periods"],
                )
            return
        for game_id, tip, home, away, home_periods, away_periods in self._document["schedule"]:
            yield self._pair(game_id, tip, home, away, home_periods, away_periods)
        for game in self._document["games"]:
            yield self._pair(
                game["id"],
                game["tip_utc"],
                game["home"],
                game["away"],
                game["home_periods"],
                game["away_periods"],
            )

    def play_game_ids(self) -> frozenset[str]:
        return frozenset(self._plays)

    def plays(self, game_id: str) -> Iterable[Candidate]:
        periods = self._plays.get(game_id)
        if periods is None:
            return
        home, away = self._sides(game_id)
        number = 0
        for period, lines in sorted(periods.items(), key=lambda item: int(item[0])):
            for line in lines:
                number += 1
                yield _candidate(game_id, int(period), number, line, home, away)

    def _sides(self, game_id: str) -> tuple[str, str]:
        for game in self._document["games"]:
            if game["id"] == game_id:
                return str(game["home"]), str(game["away"])
        return "syn-h", "syn-a"


def _candidate(
    game_id: str, period: int, number: int, line: str, home: str, away: str
) -> Candidate:
    parts = line.split()
    if len(parts) < 3:
        raise ProviderError(f"{game_id} row {number} is incomplete")
    clock, side, kind_text, *rest = parts
    points = 0
    options: dict[str, str] = {}
    for token in rest:
        name, found, value = token.partition("=")
        if found:
            options[name] = value
        else:
            points = int(token)
    try:
        kind = Kind(kind_text)
    except ValueError:
        kind = None
    return Candidate(
        game_id=game_id,
        source_key=options.get("key", f"e{number}"),
        provider_order=int(options.get("order", number)),
        alt_order=int(options["alt"]) if "alt" in options else None,
        period=period,
        clock_text=clock,
        kind=kind,
        kind_text=kind_text,
        team_id={"H": home, "A": away}.get(side),
        scoring=kind == Kind.SCORE,
        points=points,
        home_label=home,
        away_label=away,
    )
