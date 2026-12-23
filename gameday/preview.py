"""Pregame context frozen at tip time.

Invariants:
- Only earlier, completed regular-season games of the same league and season are used. Because
  sources give a tip time but no reliable finish time, a result counts only when it was played
  on an earlier Eastern calendar date and tipped at least 36 hours before this game.
- That rule can omit a real game from the night before. Omitted games are counted and stated,
  and a streak or "last meeting" claim is suppressed when an unresolved game could change it.
- Nothing about the game being previewed, or anything after it, can change a preview.
- Sample sizes and dates travel with every number. Averages need three games.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from zoneinfo import ZoneInfo

from gameday.domain import Side, number_word

__all__ = [
    "CLOSE_MARGIN",
    "MIN_GAMES_FOR_AVERAGE",
    "Form",
    "GameResult",
    "Pair",
    "Preview",
    "Story",
    "eligible_history",
    "form_from_json",
    "freeze_preview",
    "one_decimal",
    "preview_from_json",
    "rank_key",
    "story",
]

FORM_GAMES = 5
PAIR_GAMES = 3
MIN_GAMES_FOR_AVERAGE = 3
MIN_STREAK = 3
CLOSE_MARGIN = 5
MIN_GAP = timedelta(hours=36)
EASTERN = ZoneInfo("America/New_York")
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True, slots=True)
class GameResult:
    """A scheduled regular-season game. ``verified`` means completed with consistent totals.

    Unverified games keep zero totals. They are used only to notice that something is unknown.
    """

    game_id: str
    league: str
    season: int
    tip_utc: str
    home_id: str
    away_id: str
    home_total: int
    away_total: int
    verified: bool = True

    def involves(self, team_id: str) -> bool:
        return team_id in (self.home_id, self.away_id)

    @property
    def tip(self) -> datetime:
        return _parse_tip(self.tip_utc)

    @property
    def eastern_date(self) -> date:
        return self.tip.astimezone(EASTERN).date()


@dataclass(frozen=True, slots=True)
class Form:
    """A team's last five eligible games.

    ``results`` lists them oldest first, for example ``LWWLW``. ``streak`` is +n wins or -n
    losses, None when unknown. ``omitted`` counts earlier scheduled games that could not be
    used, from the start of this form window up to tip.
    """

    n: int = 0
    wins: int = 0
    points_for: int = 0
    points_against: int = 0
    streak: int | None = None
    first: str | None = None
    last: str | None = None
    omitted: int = 0
    results: str = ""

    @property
    def losses(self) -> int:
        return self.n - self.wins

    @property
    def supported(self) -> bool:
        """Enough games to show an average."""
        return self.n >= MIN_GAMES_FOR_AVERAGE

    @property
    def mean_margin(self) -> Decimal | None:
        if not self.supported:
            return None
        return Decimal(self.points_for - self.points_against) / self.n


@dataclass(frozen=True, slots=True)
class Pair:
    """Earlier meetings this season, newest first in ``dates``."""

    n: int
    home_side_wins: int
    close: int
    latest_margin: int
    latest_winner: str
    dates: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Preview:
    """Frozen pregame facts for one game, without any result of that game."""

    home: Form
    away: Form
    pair: Pair | None
    fact_keys: tuple[str, ...]
    sources: tuple[tuple[str, tuple[str, ...]], ...] = ()
    """Private: which earlier game IDs support each fact. Never written to a snapshot."""

    def to_json(self) -> dict[str, object]:
        def form(value: Form) -> dict[str, object]:
            return {
                "n": value.n,
                "wins": value.wins,
                "points_for": value.points_for,
                "points_against": value.points_against,
                "streak": value.streak,
                "first": value.first,
                "last": value.last,
                "omitted": value.omitted,
                "results": value.results,
            }

        pair = self.pair
        return {
            "h": form(self.home),
            "a": form(self.away),
            "h2h": None
            if pair is None
            else {
                "n": pair.n,
                "home_side_wins": pair.home_side_wins,
                "close": pair.close,
                "latest_margin": pair.latest_margin,
                "latest_winner": pair.latest_winner,
                "dates": list(pair.dates),
            },
        }


@lru_cache(maxsize=4096)
def _parse_tip(tip_utc: str) -> datetime:
    return datetime.strptime(tip_utc, UTC_FORMAT).replace(tzinfo=UTC)


def eligible_history(
    league: str, season: int, tip_utc: str, results: Iterable[GameResult]
) -> tuple[list[GameResult], list[GameResult]]:
    """Split earlier games into (known before this tip, unresolved), both oldest first.

    Filtering happens before any grouping, so a later game can never leak into a count. The
    unresolved list holds games that tipped earlier but whose result was not certainly known.
    """
    cutoff = _parse_tip(tip_utc)
    eastern = cutoff.astimezone(EASTERN).date()
    earlier = sorted(
        (r for r in results if r.league == league and r.season == season and r.tip < cutoff),
        key=lambda r: (r.tip_utc, r.game_id),
    )
    known, unresolved = [], []
    for result in earlier:
        certain = (
            result.verified
            and cutoff - result.tip >= MIN_GAP
            and result.eastern_date < eastern
            and result.home_total != result.away_total
        )
        (known if certain else unresolved).append(result)
    return known, unresolved


def _team_form(
    team_id: str, known: Sequence[GameResult], unresolved: Sequence[GameResult]
) -> tuple[Form, tuple[str, ...]]:
    games = [g for g in known if g.involves(team_id)]
    missing = [g for g in unresolved if g.involves(team_id)]
    if not games:
        return Form(omitted=len(missing)), ()

    def points(game: GameResult) -> tuple[int, int]:
        if game.home_id == team_id:
            return game.home_total, game.away_total
        return game.away_total, game.home_total

    won = [points(g)[0] > points(g)[1] for g in games]
    length = 0
    for result in reversed(won):
        if result != won[-1]:
            break
        length += 1
    streak_start = games[-length]
    interrupted = any(g.tip > streak_start.tip for g in missing)
    recent = games[-FORM_GAMES:]
    form = Form(
        n=len(recent),
        wins=sum(won[-FORM_GAMES:]),
        points_for=sum(points(g)[0] for g in recent),
        points_against=sum(points(g)[1] for g in recent),
        streak=None if interrupted else length if won[-1] else -length,
        first=recent[0].eastern_date.isoformat(),
        last=recent[-1].eastern_date.isoformat(),
        omitted=sum(g.tip > recent[0].tip for g in missing),
        results="".join("W" if result else "L" for result in won[-FORM_GAMES:]),
    )
    return form, tuple(g.game_id for g in recent)


def _pair(
    home_id: str, away_id: str, known: Sequence[GameResult], unresolved: Sequence[GameResult]
) -> tuple[Pair | None, tuple[str, ...]]:
    def meeting(game: GameResult) -> bool:
        return game.involves(home_id) and game.involves(away_id)

    meetings = [g for g in known if meeting(g)][-PAIR_GAMES:]
    if not meetings or any(meeting(g) and g.tip > meetings[-1].tip for g in unresolved):
        return None, ()

    def home_margin(game: GameResult) -> int:
        """Margin from the point of view of today's home side."""
        margin = game.home_total - game.away_total
        return margin if game.home_id == home_id else -margin

    latest = home_margin(meetings[-1])
    pair = Pair(
        n=len(meetings),
        home_side_wins=sum(home_margin(g) > 0 for g in meetings),
        close=sum(abs(home_margin(g)) <= CLOSE_MARGIN for g in meetings),
        latest_margin=abs(latest),
        latest_winner=Side.H.value if latest > 0 else Side.A.value,
        dates=tuple(g.eastern_date.isoformat() for g in reversed(meetings)),
    )
    return pair, tuple(g.game_id for g in meetings)


def freeze_preview(
    *,
    league: str,
    season: int,
    tip_utc: str,
    home_id: str,
    away_id: str,
    results: Iterable[GameResult],
) -> Preview:
    """Compute one game's preview from strictly earlier results."""
    known, unresolved = eligible_history(league, season, tip_utc, results)
    home, home_ids = _team_form(home_id, known, unresolved)
    away, away_ids = _team_form(away_id, known, unresolved)
    pair, pair_ids = _pair(home_id, away_id, known, unresolved)
    sources = tuple(
        (key, ids)
        for key, ids in (("form-h", home_ids), ("form-a", away_ids), ("h2h", pair_ids))
        if ids
    )
    return Preview(home, away, pair, tuple(key for key, _ in sources), sources)


def form_from_json(value: Mapping[str, object]) -> Form:
    return Form(**{str(k): v for k, v in value.items()})  # type: ignore[arg-type]


def preview_from_json(features: Mapping[str, object], fact_keys: Sequence[str]) -> Preview:
    """Rebuild a stored preview. The store validates the JSON shape before it is written."""
    raw_pair = features["h2h"]
    pair = None
    if isinstance(raw_pair, Mapping):
        values = {str(k): v for k, v in raw_pair.items()}
        values["dates"] = tuple(values["dates"])  # type: ignore[arg-type]
        pair = Pair(**values)  # type: ignore[arg-type]
    home, away = features["h"], features["a"]
    if not isinstance(home, Mapping) or not isinstance(away, Mapping):
        raise ValueError("preview form is missing")
    return Preview(form_from_json(home), form_from_json(away), pair, tuple(fact_keys))


def one_decimal(total: int, count: int) -> float:
    """A mean rounded once, half up, to one decimal."""
    value = (Decimal(total) / count).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return float(value)


# --------------------------------------------------------------------------------------------
# Ranking and story
# --------------------------------------------------------------------------------------------


def rank_key(preview: Preview, tip_utc: str, game_id: str) -> tuple[object, ...]:
    """Catalog order: most evenly matched recent margins first.

    Games with fewer than three earlier games on either side come last. This is a matchup
    comparison made before tip, not a prediction and never informed by the result.
    """
    home, away = preview.home.mean_margin, preview.away.mean_margin
    close = preview.pair.close if preview.pair is not None else 0
    if home is None or away is None:
        return (1, Decimal(0), -close, tip_utc, game_id)
    return (0, abs(home - away), -close, tip_utc, game_id)


@dataclass(frozen=True, slots=True)
class Story:
    """The single pregame line, the facts behind it and the numbers it may contain."""

    text: str
    facts: tuple[str, ...]
    numbers: tuple[str, ...] = ()


def story(preview: Preview, home_name: str, away_name: str) -> Story:
    """Choose one supported angle: close last meeting, streak, scoring average, or neutral."""
    pair = preview.pair
    if pair is not None and pair.latest_margin <= CLOSE_MARGIN:
        gap = number_word(pair.latest_margin)
        unit = "point" if pair.latest_margin == 1 else "points"
        return Story(
            f"{home_name} and {away_name} meet again. "
            f"Their last meeting was decided by {gap} {unit}.",
            ("h2h",),
            (gap,),
        )
    streaks = [
        (abs(form.streak or 0), name, key, (form.streak or 0) > 0)
        for form, name, key in (
            (preview.home, home_name, "form-h"),
            (preview.away, away_name, "form-a"),
        )
        if form.streak is not None and abs(form.streak) >= MIN_STREAK
    ]
    if streaks:
        length, name, key, winning = max(streaks, key=lambda item: item[0])
        word = number_word(length)
        outcome = "wins" if winning else "losses"
        return Story(f"{word.capitalize()} straight {outcome} for {name}.", (key,), (word,))
    if preview.home.supported and preview.away.supported:
        home_ppg = one_decimal(preview.home.points_for, preview.home.n)
        away_ppg = one_decimal(preview.away.points_for, preview.away.n)
        use_home = home_ppg >= away_ppg
        name, form, average, key = (
            (home_name, preview.home, home_ppg, "form-h")
            if use_home
            else (away_name, preview.away, away_ppg, "form-a")
        )
        count = number_word(form.n)
        return Story(
            f"{name} averaged {average:.1f} points in {count} earlier games.",
            (key,),
            (f"{average:.1f}", count),
        )
    return Story("Season history unavailable for this matchup.", ())
