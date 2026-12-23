"""Strictly prior games, honest support, gaps and pregame ranking."""

from __future__ import annotations

from dataclasses import replace

import pytest

from gameday.preview import (
    Form,
    GameResult,
    Pair,
    Preview,
    eligible_history,
    freeze_preview,
    one_decimal,
    preview_from_json,
    rank_key,
    story,
)

TIP = "2025-07-20T23:00:00Z"


def game(day: int, home: str, away: str, h: int, a: int, *, hour: int = 23, **changes: object):
    result = GameResult(
        game_id=f"g{day:02d}{home}{away}",
        league="DEMO",
        season=2025,
        tip_utc=f"2025-07-{day:02d}T{hour:02d}:00:00Z",
        home_id=home,
        away_id=away,
        home_total=h,
        away_total=a,
    )
    return replace(result, **changes)  # type: ignore[arg-type]


def preview(results, home="H", away="A", tip=TIP) -> Preview:
    return freeze_preview(
        league="DEMO", season=2025, tip_utc=tip, home_id=home, away_id=away, results=results
    )


def test_demo_previews_match_the_documented_example(service) -> None:
    view = service.get_preview("syn-1", "demo1")
    home, away = view.preview.home, view.preview.away
    assert (home.n, home.wins, home.points_for, home.points_against) == (5, 3, 395, 381)
    assert (away.n, away.wins, away.points_for, away.points_against) == (5, 2, 385, 390)
    assert view.preview.pair is None
    assert view.cutoff_utc == view.game.tip_utc
    assert view.story.text == "Harbor averaged 79.0 points in five earlier games."
    second = service.get_preview("syn-2", "demo1")
    assert second.preview.pair == Pair(2, 1, 1, 3, "H", ("2025-07-05", "2025-06-22"))
    assert second.story.text == (
        "Lantern and Summit meet again. Their last meeting was decided by three points."
    )


def test_only_certainly_finished_earlier_games_count() -> None:
    results = [
        game(1, "H", "X", 80, 70),
        game(19, "H", "Y", 80, 70),  # 24 hours before tip
        game(19, "A", "Z", 80, 70, hour=11),  # exactly 36 hours before tip
        game(20, "H", "Q", 80, 70, hour=1),  # evening of the 19th in New York, 22 hours before
        game(20, "H", "A", 99, 10),  # the game itself
        game(25, "H", "X", 99, 10),  # later
        game(5, "H", "X", 80, 70, season=2024),
        game(6, "H", "X", 80, 70, league="OTHER"),
        game(7, "H", "X", 0, 0, verified=False),
    ]
    known, unresolved = eligible_history("DEMO", 2025, TIP, results)
    assert [g.game_id for g in known] == ["g01HX", "g19AZ"]
    assert [g.game_id for g in unresolved] == ["g07HX", "g19HY", "g20HQ"]


def test_the_eastern_date_must_be_earlier() -> None:
    """36 hours can still be the same Eastern date only across odd inputs; both rules apply."""
    late_tip = "2025-07-21T03:30:00Z"  # 23:30 on the 20th in New York
    known, _ = eligible_history("DEMO", 2025, late_tip, [game(19, "H", "X", 80, 70, hour=15)])
    assert len(known) == 1
    known, unresolved = eligible_history(
        "DEMO", 2025, late_tip, [game(19, "H", "X", 80, 70, hour=16)]
    )
    assert (len(known), len(unresolved)) == (0, 1)


def test_form_uses_the_last_five_from_both_venues() -> None:
    results = [
        game(1, "H", "X", 50, 60),
        *(game(d, "H", "X", 80, 70) for d in range(2, 5)),
        game(5, "X", "H", 90, 85),
        game(6, "Y", "H", 60, 61),
    ]
    form = preview(results).home
    assert (form.n, form.wins, form.losses) == (5, 4, 1)
    assert (form.points_for, form.points_against) == (80 * 3 + 85 + 61, 70 * 3 + 90 + 60)
    assert form.streak == 1
    assert (form.first, form.last) == ("2025-07-02", "2025-07-06")


def test_streaks_run_through_the_season_and_stop_at_gaps() -> None:
    wins = [game(d, "H", "X", 80, 70) for d in range(1, 8)]
    assert preview(wins).home.streak == 7
    losses = [game(d, "X", "A", 80, 70) for d in range(1, 5)]
    assert preview(losses).away.streak == -4
    unknown = game(4, "Y", "H", 0, 0, verified=False)
    assert preview([*wins, unknown]).home.streak is None
    earlier_gap = game(1, "Y", "H", 0, 0, verified=False, hour=20)
    assert preview([*wins, earlier_gap]).home.streak == 7


def test_last_nights_game_suppresses_the_streak_and_is_disclosed() -> None:
    wins = [game(d, "H", "X", 80, 70) for d in range(1, 6)]
    form = preview([*wins, game(20, "H", "Y", 70, 90, hour=0)]).home
    assert form.streak is None
    assert form.omitted == 1
    assert form.n == 5
    assert "straight" not in story(Preview(form, Form(), None, ()), "Harbor", "Ridge").text


def test_pair_summary_is_from_todays_home_side() -> None:
    results = [
        game(1, "A", "H", 90, 80),
        game(5, "H", "A", 75, 70),
        game(9, "A", "H", 60, 64),
        game(13, "H", "A", 71, 80),
    ]
    pair = preview(results).pair
    assert (pair.n, pair.home_side_wins, pair.close) == (3, 2, 2)
    assert (pair.latest_margin, pair.latest_winner) == (9, "A")
    assert pair.dates == ("2025-07-13", "2025-07-09", "2025-07-05")
    hidden = game(20, "A", "H", 60, 64, hour=0)
    assert preview([*results, hidden]).pair is None, "an unknown latest meeting hides the claim"


def test_later_or_current_results_cannot_change_a_preview() -> None:
    results = [game(d, "H", "A" if d % 3 else "X", 70 + d, 75) for d in range(1, 15)]
    baseline = preview(results)
    for later in (
        game(20, "H", "A", 1, 99),
        game(21, "H", "A", 120, 60),
        game(28, "X", "A", 100, 20),
    ):
        changed = preview([*results, later])
        assert changed == baseline
        key = rank_key(changed, TIP, "g")
        assert key == rank_key(baseline, TIP, "g")


def test_averages_need_three_games_and_round_once() -> None:
    two = preview([game(1, "H", "X", 80, 71), game(3, "H", "X", 81, 70)]).home
    assert not two.supported
    assert two.mean_margin is None
    assert one_decimal(395, 5) == 79.0
    assert one_decimal(381, 5) == 76.2
    assert one_decimal(1_001, 4) == 250.3, "250.25 rounds half up"
    assert one_decimal(485, 6) == 80.8


@pytest.mark.parametrize(
    ("home", "away", "pair", "text", "facts"),
    [
        (Form(5, 3, 400, 390, 1), Form(5, 2, 380, 390, -1), Pair(1, 1, 1, 1, "H", ("d",)),
         "Harbor and Ridge meet again. Their last meeting was decided by one point.", ("h2h",)),
        (Form(5, 1, 400, 420, -3), Form(5, 5, 420, 390, 6), Pair(1, 1, 0, 12, "H", ("d",)),
         "Six straight wins for Ridge.", ("form-a",)),
        (Form(5, 1, 400, 420, -4), Form(5, 2, 380, 390, 1), None,
         "Four straight losses for Harbor.", ("form-h",)),
        (Form(4, 2, 300, 300, 1), Form(3, 2, 270, 240, 2), None,
         "Ridge averaged 90.0 points in three earlier games.", ("form-a",)),
        (Form(2, 1, 150, 150, 1), Form(5, 2, 380, 390, 1), None,
         "Season history unavailable for this matchup.", ()),
    ],
)  # fmt: skip
def test_story_priority_and_support(home, away, pair, text, facts) -> None:
    chosen = story(Preview(home, away, pair, ()), "Harbor", "Ridge")
    assert chosen.text == text
    assert chosen.facts == facts


def test_ranking_prefers_even_matchups_then_close_meetings_then_time() -> None:
    def make(home_margin: int, away_margin: int, close: int = 0, n: int = 5) -> Preview:
        pair = Pair(close, 0, close, 2, "H", ("d",)) if close else None
        return Preview(
            Form(n, 0, 400 + home_margin, 400), Form(n, 0, 400 + away_margin, 400), pair, ()
        )

    entries = {
        "even": (make(10, 10), "2025-07-05T00:00:00Z"),
        "even-close": (make(10, 10, close=2), "2025-07-09T00:00:00Z"),
        "even-early": (make(-5, -5), "2025-07-01T00:00:00Z"),
        "uneven": (make(40, -40), "2025-07-01T00:00:00Z"),
        "unsupported": (make(0, 0, close=3, n=2), "2025-06-01T00:00:00Z"),
    }
    order = sorted(entries, key=lambda name: rank_key(*entries[name], name))
    assert order == ["even-close", "even-early", "even", "uneven", "unsupported"]


def test_catalog_uses_the_pregame_ranking(service) -> None:
    assert [g.id for g in service.catalog("demo1").items] == ["syn-1", "syn-2"]


def test_stored_preview_round_trip(service, demo_bundle) -> None:
    preview_value = service.get_preview("syn-2", "demo1").preview
    again = preview_from_json(preview_value.to_json(), preview_value.fact_keys)
    assert again == preview_value
    assert preview_value.sources == (), "earlier game IDs never reach a snapshot"
    assert b"syn-p12" not in demo_bundle.read_bytes()
