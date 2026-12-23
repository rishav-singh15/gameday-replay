"""The optional study: leakage limits, partitions, measures, the one-time test and inference.

Seasons here are simulated random walks, so results say nothing about basketball. Tests that need
scikit-learn carry the ``ml`` marker and are reported as skipped without the extra.
"""

from __future__ import annotations

import json
import math
import random
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gameday.config import REPO_ROOT
from gameday.domain import Kind
from gameday.ml.features import FEATURES, Sample, as_of_features, sample_minutes
from gameday.ml.infer import content_hash, load_checked, predict, probability, write_model
from gameday.preview import Form, Preview
from gameday.service import Service
from gameday.store import GameRow

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
EMPTY = Preview(Form(), Form(), None, ())
KNOWN = Preview(
    Form(n=5, wins=3, points_for=400, points_against=380),
    Form(n=4, wins=1, points_for=300, points_against=320),
    None,
    ("form-h", "form-a"),
)


# --------------------------------------------------------------------------------------------
# Features
# --------------------------------------------------------------------------------------------


def test_samples_are_the_first_play_of_each_minute(make_events) -> None:
    events = make_events(
        "9:30 H SCORE 2",  # minute 0 is never sampled
        "9:00 A SCORE 3",  # exactly one minute played
        "8:40 H MISS",  # same minute
        "6:59 H SCORE 2",  # minute 3; minute 2 has no play
        "0:0.0 - END_PERIOD",  # a marker is not a play
        "Q2",
        "10:00 A MISS",  # minute 10 starts here
        "10:00 A SCORE 2",
    )
    samples = sample_minutes("s", "t-1", events, EMPTY, neutral=False)
    assert [(s.seq, s.minute, s.period, s.margin) for s in samples] == [
        (2, 1, 1, -1), (4, 3, 1, 1), (6, 10, 2, 1),
    ]  # fmt: skip


def test_overtime_and_the_final_are_never_sampled(service: Service) -> None:
    game = service.game("syn-2", service.snapshot)
    events = service.prefix("syn-2", service.snapshot, 451)
    samples = sample_minutes("s", "syn-2", events, KNOWN, neutral=game.neutral)
    assert max(s.period for s in samples) == 4
    assert {s.minute for s in samples} <= set(range(1, 40))
    kinds = {events[s.seq - 1].kind for s in samples}
    assert not kinds & {Kind.END_PERIOD, Kind.FINAL}
    assert len(samples) >= 35


def test_feature_values_by_hand(make_events) -> None:
    events = make_events(
        "9:00 H SCORE 3", "8:00 H SCORE 3", "7:30 H SCORE 3", "7:20 H SCORE 3", "7:00 H SCORE 3"
    )
    sample = sample_minutes("s", "t-1", events, KNOWN, neutral=True)[-1]
    values = dict(zip(FEATURES, sample.values, strict=True))
    assert values == {
        "margin": 15.0,
        "time_left": 37 / 40,
        "margin_over_time": 15 / math.sqrt(38),
        "delta120": 12.0,  # the three points from exactly 120 seconds ago have left the window
        "run": 12.0,  # clipped
        "form_margin": 20 / 5 + 20 / 4,
        "form_missing": 0.0,
        "neutral": 1.0,
    }
    assert sample.seconds_left == 37 * 60
    without = sample_minutes("s", "t-1", events, EMPTY, neutral=False)[-1]
    assert without.values[-3:] == (0.0, 1.0, 0.0)


@pytest.mark.leakage
def test_a_different_future_changes_no_sample(service: Service) -> None:
    events = service.prefix("syn-1", service.snapshot, 410)
    everything = sample_minutes("s", "syn-1", events, KNOWN, neutral=False)
    for cut in (1, 60, 200, 333):
        prefix = sample_minutes("s", "syn-1", events[:cut], KNOWN, neutral=False)
        assert prefix == [s for s in everything if s.seq <= cut]
        swapped = [
            replace(e, side=e.side.other if e.side else None) if e.seq > cut else e for e in events
        ]
        other = sample_minutes("s", "syn-1", swapped, KNOWN, neutral=False)
        assert other[: len(prefix)] == prefix


def test_features_are_refused_outside_regulation(service: Service) -> None:
    for cursor in (0, 451):
        with pytest.raises(ValueError, match="only during regulation"):
            as_of_features(service.project("syn-2", "demo1", cursor), EMPTY, neutral=False)


def test_the_package_loads_without_the_ml_extra() -> None:
    program = """
import sys

class Refuse:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("sklearn", "scipy", "numpy"):
            raise ModuleNotFoundError(name)

sys.meta_path.insert(0, Refuse())
import gameday.ml, gameday.ml.features, gameday.ml.infer, gameday.cli
"""
    subprocess.run([sys.executable, "-c", program], cwd=REPO_ROOT, check=True, timeout=60)  # noqa: S603


# --------------------------------------------------------------------------------------------
# Inference
# --------------------------------------------------------------------------------------------


def document(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "model_v": "wp1", "target": "home_win", "league": "DEMO",
        "features": ["margin", "form_margin", "form_missing"], "means": [1.0, 0.5, 0.0],
        "scales": [8.0, 4.0, 1.0], "coefficients": [1.2, 0.3, -0.1], "intercept": 0.05,
        "slope": 0.9, "offset": 0.01, "fitted_seasons": [2022, 2023], "calibrated_season": 2024,
        "valid_from_season": 2025, "seed": 173, "versions": {"python": "3.12"},
        "data_sha256": {"2022": "x"}, "report": {"brier": 0.2},
    }  # fmt: skip
    return base | changes


def test_probability_matches_the_written_formula(tmp_path: Path) -> None:
    model = write_model(tmp_path / "m.json", document())
    assert load_checked(tmp_path / "m.json") == model
    values = [6.0, 0.5, 2.0, 0.0, 0.0, 3.0, 0.0, 0.0]
    logit = 0.05 + 1.2 * (6 - 1) / 8 + 0.3 * (3 - 0.5) / 4
    assert probability(model, values) == pytest.approx(
        1 / (1 + math.exp(-(0.9 * logit + 0.01))), abs=1e-12
    )
    missing = [6.0, 0.5, 2.0, 0.0, 0.0, 0.0, 1.0, 0.0]
    logit = 0.05 + 1.2 * (6 - 1) / 8 - 0.1
    assert probability(model, missing) == pytest.approx(
        1 / (1 + math.exp(-(0.9 * logit + 0.01))), abs=1e-12
    )


def test_predictions_belong_to_the_last_sampled_play(tmp_path: Path, service: Service) -> None:
    model = write_model(tmp_path / "m.json", document())
    game = service.game("syn-1", "demo1")
    preview = service.get_preview("syn-1", "demo1").preview
    events = service.prefix("syn-1", "demo1", 410)
    first = predict("demo1", game, events[:18], preview, model)
    assert first is not None
    assert first.seq <= 18
    assert 0 < first.home_win < 1
    at_final = predict("demo1", game, events, preview, model)
    assert at_final is not None
    assert at_final.period == 4
    assert at_final.left_ms > 0
    assert predict("demo1", game, events[:1], preview, model) is None


def _bad_files() -> dict[str, dict[str, object] | None]:
    return {
        "unknown feature": document(features=["margin", "form_margin", "odds"]),
        "wrong length": document(means=[1.0]),
        "zero scale": document(scales=[8.0, 0.0, 1.0]),
        "fitted on the season it is used for": document(valid_from_season=2024),
        "wrong type": document(intercept="0.05"),
        "extra field": document(note="x"),
    }


@pytest.mark.parametrize("name", list(_bad_files()))
def test_inconsistent_models_are_not_loaded(tmp_path: Path, name: str) -> None:
    body = _bad_files()[name]
    path = tmp_path / "m.json"
    path.write_text(json.dumps({**body, "content_sha256": content_hash(body)}), encoding="utf-8")
    assert load_checked(path) is None


def test_missing_altered_or_inapplicable_models_give_no_number(
    tmp_path: Path, service: Service
) -> None:
    path = tmp_path / "m.json"
    assert load_checked(path) is None
    model = write_model(path, document())
    path.write_text(path.read_text(encoding="utf-8").replace("0.05", "0.06"), encoding="utf-8")
    assert load_checked(path) is None
    path.write_text("not json", encoding="utf-8")
    assert load_checked(path) is None

    game: GameRow = service.game("syn-1", "demo1")
    preview = service.get_preview("syn-1", "demo1").preview
    events = service.prefix("syn-1", "demo1", 60)
    assert predict("demo1", game, events, preview, None) is None
    assert predict("demo1", replace(game, league="WNBA"), events, preview, model) is None
    assert predict("demo1", replace(game, season=2024), events, preview, model) is None
    assert probability(model, [math.nan, *([0.0] * 7)]) is None
    assert probability(model, [1e308, *([0.0] * 7)]) in (None, 1.0)


# --------------------------------------------------------------------------------------------
# The study, on simulated seasons
# --------------------------------------------------------------------------------------------

ml = pytest.mark.ml


@pytest.fixture
def train():
    pytest.importorskip("sklearn", reason="needs the ml extra")
    from gameday.ml import train as module

    return module


def simulate(train, season: int, games: int = 60, *, strength: float = 4.0):
    """Random walks whose drift the form feature partly reveals."""
    rng = random.Random(season)  # noqa: S311
    samples, won, week = [], {}, {}
    for number in range(games):
        game = f"{season}-{number}"
        edge = rng.gauss(0.5, strength)
        form = edge + rng.gauss(0, 3)
        missing = number % 10 == 0
        margin = 0
        for minute in range(1, 40):
            step = round(rng.gauss(edge / 40, 2.4))
            margin += step
            left = 40 - minute
            values = (
                float(margin), left / 40, margin / math.sqrt(1 + left), float(step),
                float(max(-12, min(12, step))), 0.0 if missing else form, float(missing),
                float(number % 25 == 0),
            )  # fmt: skip
            period, rest = divmod(minute, 10)
            samples.append(
                Sample(game, minute, minute, period + 1, (10 - rest) * 60_000, margin, values)
            )
        final = margin + round(rng.gauss(edge / 40, 2.4))
        won[game] = int(final > 0 or (final == 0 and rng.random() < 0.5))
        week[game] = 20 + number // 5
    counts = {"games": games, "moments": len(samples)}
    return train.Season(season, tuple(samples), won, week, counts, f"{season:064d}")


class Loader:
    """Hands out simulated seasons and records which were opened."""

    def __init__(self, train, **changed: object) -> None:
        self._train, self.opened, self.changed = train, [], changed

    def __call__(self, season: int):
        self.opened.append(season)
        made = simulate(self._train, season, 120 if season == 2025 else 60)
        return self.changed.get(str(season), lambda value: value)(made)


@ml
def test_the_test_season_is_not_opened_during_development(train, tmp_path: Path) -> None:
    loader = Loader(train)
    seen: list[bool] = []

    def load(season: int):
        seen.append((tmp_path / "protocol.json").is_file())
        return loader(season)

    report = train.run_development(tmp_path, load, now=NOW, say=lambda _text: None)
    assert loader.opened == [2019, 2020, 2021, 2022, 2023, 2024]
    assert all(seen), "the protocol must exist before the first season is read"
    assert len(report["trials"]) == 5 * 3 + 2
    assert len(report["expanding_checks"]) == 4
    assert set(report["models"]) == {
        "baseline", "selected", "challenger", "clock+run", "full logistic", "trees",
    }  # fmt: skip


@ml
def test_the_sealed_season_is_scored_once(train, tmp_path: Path) -> None:
    loader = Loader(train)

    def quiet(_text: str) -> None:
        return None

    with pytest.raises(train.StudyError, match="missing"):
        train.run_sealed_test(tmp_path, loader, now=NOW, say=quiet)
    train.run_development(tmp_path, loader, now=NOW, say=quiet)
    report = train.run_sealed_test(tmp_path, loader, now=NOW, say=quiet)
    assert loader.opened[-1] == 2025
    assert report["games_scored"] == 120
    assert set(report["promotion"]["conditions"]) >= {"Brier interval below zero"}
    assert (tmp_path / "model-wp1.json").exists() == report["promotion"]["promoted"]
    for call in (train.run_sealed_test, train.run_development):
        with pytest.raises(train.StudyError, match="already opened"):
            call(tmp_path, loader, now=NOW, say=quiet)


@ml
@pytest.mark.parametrize("change", ["protocol", "data"])
def test_the_sealed_test_refuses_changed_inputs(train, tmp_path: Path, change: str) -> None:
    loader = Loader(train)
    train.run_development(tmp_path, loader, now=NOW, say=lambda _text: None)
    if change == "protocol":
        path = tmp_path / "protocol.json"
        protocol = json.loads(path.read_text(encoding="utf-8"))
        protocol["promotion"]["ece_at_most"] = 0.5
        path.write_text(json.dumps(protocol), encoding="utf-8")
    else:
        loader.changed["2021"] = lambda made: replace(made, source_sha256="f" * 64)
    loader.opened.clear()
    with pytest.raises(train.StudyError, match="changed after"):
        train.run_sealed_test(tmp_path, loader, now=NOW, say=lambda _text: None)
    assert 2025 not in loader.opened
    assert not (tmp_path / "sealed.json").exists()


@ml
@pytest.mark.leakage
def test_later_outcomes_cannot_change_an_earlier_fit(train, tmp_path: Path) -> None:
    def flipped(made):
        return replace(made, home_won={game: 1 - won for game, won in made.home_won.items()})

    reports = [
        train.run_development(tmp_path / name, loader, now=NOW, say=lambda _text: None)
        for name, loader in (
            ("plain", Loader(train)),
            ("changed", Loader(train, **{"2024": flipped, "2025": flipped})),
        )
    ]
    plain, changed = reports
    assert plain["trials"] == changed["trials"]
    assert plain["expanding_checks"] == changed["expanding_checks"]
    for role in plain["models"]:
        first, second = plain["models"][role], changed["models"][role]
        assert first.get("coefficients") == second.get("coefficients")
        assert first["calibration"] != second["calibration"]


@ml
def test_a_game_cannot_be_in_two_partitions(train) -> None:
    season = simulate(train, 2019, 12)
    with pytest.raises(train.StudyError, match="more than one partition"):
        train.fit_logistic([season, replace(season, season=2020)], ("margin",), 1.0)


@ml
def test_metrics_by_hand(train) -> None:
    import numpy as np

    def row(game: str, minute: int) -> Sample:
        return Sample(game, minute, minute, 1, 0, 0, (0.0,) * 8)

    rows = [row("a", 1), row("a", 2), row("b", 1)]
    p = np.array([0.5, 0.9, 1.0])
    found = train.metrics(p, rows, {"a": 1, "b": 0})
    # Game a averages (0.25 + 0.01) / 2 and game b is 1. Each game counts once.
    assert found["brier"] == pytest.approx((0.13 + 1.0) / 2)
    log_a = -(math.log(0.5) + math.log(0.9)) / 2
    assert found["log_loss"] == pytest.approx((log_a - math.log(1e-6)) / 2)
    # Bins: 0.5 (weight 1/4, seen 1), and 0.9 with 1.0 together (weights 1/4 and 1/2).
    last = abs((0.25 * 0.9 + 0.5 * 1.0) / 0.75 - 0.25 / 0.75)
    assert found["ece"] == pytest.approx(0.25 * 0.5 + 0.75 * last)
    assert (found["games"], found["moments"]) == (2, 3)


@ml
def test_bootstrap_is_paired_repeatable_and_by_game(train) -> None:
    import numpy as np

    season = simulate(train, 2030, 40)
    y = np.array([season.home_won[s.game_id] for s in season.samples], dtype=float)
    good, poor = np.where(y == 1, 0.8, 0.2), np.full(len(y), 0.5)
    first = train.bootstrap(good, poor, season.samples, season, replicates=200)
    assert first == train.bootstrap(good, poor, season.samples, season, replicates=200)
    assert first["brier"]["difference"] == pytest.approx(0.04 - 0.25)
    assert first["brier"]["game_interval"] == [pytest.approx(-0.21), pytest.approx(-0.21)]
    same = train.bootstrap(poor, poor, season.samples, season, replicates=50)
    assert same["brier"]["game_interval"] == [0.0, 0.0]


@ml
def test_simpler_models_win_near_ties(train) -> None:
    def trial(name: str, family: str, brier: float) -> dict[str, object]:
        return {"name": name, "family": family, "brier": brier, "log_loss": 0.5}

    trials = [
        trial("score", "score", 0.180), trial("clock", "clock", 0.1518),
        trial("form", "clock+form", 0.1505), trial("full", "full", 0.1500),
        trial("trees", "trees", 0.1501),
    ]  # fmt: skip
    selected, challenger = train.select_models(trials)
    assert (selected["name"], challenger["name"]) == ("clock", "full")
    trials[1]["brier"] = 0.1521
    assert train.select_models(trials)[0]["name"] == "form"


@ml
def test_calibration_repairs_overconfident_logits(train) -> None:
    import numpy as np

    season = simulate(train, 2031, 200)

    class Loud:
        def logits(self, rows):
            return np.array([3.0 * s.margin / math.sqrt(1 + s.seconds_left / 60) for s in rows])

    y = np.array([season.home_won[s.game_id] for s in season.samples])
    mapping = train.fit_calibration(Loud(), season.samples, y)
    assert 0 < mapping.slope < 0.5
    before = train.metrics(train.Calibration().apply(Loud().logits(season.samples)),
                           season.samples, season.home_won)  # fmt: skip
    after = train.metrics(mapping.apply(Loud().logits(season.samples)), season.samples,
                          season.home_won)  # fmt: skip
    assert after["log_loss"] < before["log_loss"]
    assert after["ece"] < before["ece"]


@ml
def test_exported_coefficients_reproduce_the_fitted_model(train, tmp_path: Path) -> None:
    import numpy as np

    seasons = [simulate(train, year, 60) for year in (2019, 2020)]
    model = train.fit_logistic(seasons, FEATURES, 1.0)
    frozen = {
        "models": {
            "selected": {
                "coefficients": train._coefficients(model),
                "calibration": {"slope": 0.93, "offset": 0.04},
            }
        },
        "data_sha256": {"2019": "x"},
    }
    report = {"models": {"selected": {"brier": 0.1, "log_loss": 0.3, "ece": 0.02}}}
    assert train._export(tmp_path, frozen, report) == "model-wp1.json"
    loaded = load_checked(tmp_path / "model-wp1.json")
    assert loaded is not None
    rows = seasons[1].samples
    fitted = train.Calibration(0.93, 0.04).apply(model.logits(rows))
    exported = [probability(loaded, sample.values) for sample in rows]
    assert np.max(np.abs(fitted - np.array(exported))) < 1e-8
    assert train.time_predictions(tmp_path / "model-wp1.json", rows, 50)["p95_ms"] < 5


@ml
def test_the_command_needs_history_and_the_fixed_protocol(fictional_season, train) -> None:
    for arguments in (("--through", "2023"), ("--sealed-test", "2026"),
                      ("--through", "2024", "--seed", "1")):  # fmt: skip
        assert fictional_season.run("study", *arguments)[0] == 2
    code, text = fictional_season.run("study", "--through", "2024")
    assert code == 3
    assert "model_training" in text
