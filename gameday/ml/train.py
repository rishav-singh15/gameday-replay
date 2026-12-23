"""The study: fit on early seasons, select on the next, calibrate on the next, test once.

Invariants:
- The protocol is written before any season is read. The sealed season is opened once, after the
  models, the calibration and the comparison are frozen on disk.
- A game belongs to one season and one season has one purpose. Centring, scaling, weights and
  calibration are learned only from the seasons that the protocol allows for that step.
- Every game counts equally. Its moments share one unit of weight, and uncertainty resamples
  whole games, because moments of one game share an ending.
- A model is exported only if it passes every promotion condition that was set in advance. A
  negative result is a result and is written down in the same way.
"""

from __future__ import annotations

import hashlib
import json
import platform
import time
import warnings
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import scipy
import sklearn
from scipy.optimize import minimize
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import LogisticRegression

from gameday.build import descriptor_path
from gameday.domain import MAX_EVENTS, REGULATION_PERIODS, Side
from gameday.ml.features import FEATURES, MINUTES, Sample, sample_minutes
from gameday.ml.infer import content_hash, load_checked, probability, write_model
from gameday.preview import EASTERN
from gameday.store import open_bundle, sha256_file

__all__ = [
    "PROTOCOL",
    "Season",
    "StudyError",
    "bootstrap",
    "load_season",
    "metrics",
    "run_development",
    "run_sealed_test",
]

SEED = 173
FEATURE_SETS: Mapping[str, tuple[str, ...]] = {
    "score": ("margin",),
    "clock": ("margin", "time_left", "margin_over_time"),
    "clock+form": ("margin", "time_left", "margin_over_time", "form_margin", "form_missing"),
    "clock+run": ("margin", "time_left", "margin_over_time", "delta120", "run"),
    "full": FEATURES,
}
BASELINE = "clock"
LOGISTIC_C = (0.1, 1.0, 10.0)
TREE_DEPTHS = (2, 3)
CONTINUOUS = ("margin", "time_left", "margin_over_time", "delta120", "run", "form_margin")

PROTOCOL: dict[str, Any] = {
    "question": "Does a compact model estimate the chance of a home win better than score and "
    "clock alone, by enough to justify a secondary display?",
    "label": "1 if the home side has more points at the final, overtime included",
    "sampling": "first play in each elapsed regulation minute 1-39, after that play",
    "weights": "each game has equal weight, shared by its moments",
    "seasons": {"fit": [2019, 2020, 2021, 2022], "select": 2023, "calibrate": 2024, "test": 2025},
    "expanding_checks": [
        {"fit": [2019, 2020], "evaluate": 2021},
        {"fit": [2019, 2020, 2021], "evaluate": 2022},
        {"fit": [2019], "evaluate": 2021, "note": "without 2020"},
        {"fit": [2019, 2021], "evaluate": 2022, "note": "without 2020"},
    ],
    "models": {
        "home rate": "training share of home wins",
        "logistic": {"feature_sets": {k: list(v) for k, v in FEATURE_SETS.items()},
                     "C": list(LOGISTIC_C), "max_iter": 2000},
        "boosted trees": {"features": "full", "depth": list(TREE_DEPTHS), "iterations": 100,
                          "learning_rate": 0.05, "min_samples_leaf": 40, "l2": 1.0,
                          "early_stopping": False},
    },
    "baseline": "logistic on margin, time left and margin over time",
    "selection": "lowest Brier on the select season, then log loss; the simplest configuration "
    "within 0.002 of the best is preferred, in the order score, clock, clock+form, clock+run, "
    "full, trees",
    "calibration": "sigmoid on out-of-sample logits of the calibrate season, kept only if it "
    "improves Brier on the later half when fitted on the earlier half; applied to the baseline "
    "by the same rule",
    "challenger": "the best configuration richer than the baseline, compared with the baseline "
    "whether or not the simplicity rule selected it",
    "secondary": [
        "clock+run against the baseline: do recent runs add information beyond score and clock?",
        "full logistic and trees against the baseline",
    ],
    "bootstrap": {"replicates": 2000, "unit": "game", "check": "calendar week"},
    "promotion": {
        "untouched_games_at_least": 100,
        "selected_is_richer_than_baseline": True,
        "brier_difference_upper_95_below": 0.0,
        "log_loss_not_worse": True,
        "ece_at_most": 0.05,
        "close_game_brier_regression_at_most": 0.01,
    },
    "test_status": "retrospective: the test season was profiled, audited and replayed while the "
    "software was built, so this is not an untouched season; 2026 is reserved and unopened",
    "examined_games": [
        # Featured games and games whose plays or scores were looked at one by one.
        "espn-401736119", "espn-401736168", "espn-401736197", "espn-401736209",
        "espn-401736262", "espn-401736273", "espn-401736283", "espn-401736289",
        "espn-401736317", "espn-401736326", "espn-401736329",
    ],
    "seed": SEED,
}  # fmt: skip
SIMPLICITY = ("score", "clock", "clock+form", "clock+run", "full", "trees")
TOLERANCE = 0.002


class StudyError(Exception):
    """The study cannot continue without breaking its protocol."""


# --------------------------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Season:
    """Samples of one season, with labels and week numbers kept apart from the features."""

    season: int
    samples: tuple[Sample, ...]
    home_won: Mapping[str, int]
    week: Mapping[str, int]
    counts: Mapping[str, int]
    source_sha256: str

    @property
    def games(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(sample.game_id for sample in self.samples))

    def only(self, keep: Callable[[Sample], bool]) -> Season:
        kept = tuple(sample for sample in self.samples if keep(sample))
        return Season(self.season, kept, self.home_won, self.week, self.counts, self.source_sha256)


def load_season(folder: Path, season: int, today: date) -> Season:
    """Replay one private season and sample it. Features are complete before labels are read."""
    path = folder / f"espn-{season}.sqlite"
    store, _ = open_bundle(
        path, descriptor_path(path), mode="historical", channel="local", today=today
    )
    name = store.info().snapshot
    samples: list[Sample] = []
    home_won: dict[str, int] = {}
    week: dict[str, int] = {}
    counts: Counter[str] = Counter()
    for game in store.list_games():
        events = store.read_range(game.id, 0, MAX_EVENTS)
        stored = store.get_preview(game.id)
        if stored is None:
            raise StudyError(f"{game.id} has no preview")
        found = sample_minutes(name, game.id, events, stored[1], neutral=game.neutral)
        samples += found
        home, away = (sum(e.points for e in events if e.side == side) for side in Side)
        home_won[game.id] = int(home > away)
        tip = datetime.strptime(game.tip_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        week[game.id] = tip.astimezone(EASTERN).isocalendar().week
        counts["games"] += 1
        counts["moments"] += len(found)
        counts["minutes without a play"] += len(MINUTES) - len(found)
        counts["neutral games"] += int(game.neutral)
        counts["games without form"] += int(found[0].values[FEATURES.index("form_missing")])
        counts["overtime games"] += int(events[-1].period > REGULATION_PERIODS)
        counts["home wins"] += home_won[game.id]
    return Season(season, tuple(samples), home_won, week, dict(counts), sha256_file(path))


def _matrix(samples: Sequence[Sample], names: Sequence[str]) -> np.ndarray:
    columns = [FEATURES.index(name) for name in names]
    return np.array([[sample.values[c] for c in columns] for sample in samples], dtype=float)


def _weights(samples: Sequence[Sample]) -> np.ndarray:
    """One unit per game, shared equally by its moments."""
    sizes = Counter(sample.game_id for sample in samples)
    return np.array([1 / sizes[sample.game_id] for sample in samples])


def _join(seasons: Sequence[Season]) -> tuple[list[Sample], np.ndarray, np.ndarray]:
    """Rows, labels and training weights with mean one. A repeated game is an error."""
    games = Counter(game for season in seasons for game in season.games)
    if any(count > 1 for count in games.values()):
        raise StudyError("a game appears in more than one partition")
    rows = [sample for season in seasons for sample in season.samples]
    won = {game: value for season in seasons for game, value in season.home_won.items()}
    weights = _weights(rows)
    return rows, np.array([won[row.game_id] for row in rows]), weights / weights.mean()


# --------------------------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Calibration:
    """``p = sigmoid(slope * logit + offset)``."""

    slope: float = 1.0
    offset: float = 0.0

    def apply(self, logits: np.ndarray) -> np.ndarray:
        return _sigmoid(self.slope * logits + self.offset)


@dataclass(frozen=True)
class HomeRate:
    """Baseline 0: the same probability for every moment."""

    rate: float

    def logits(self, rows: Sequence[Sample]) -> np.ndarray:
        return np.full(len(rows), np.log(self.rate / (1 - self.rate)))


@dataclass(frozen=True)
class Logistic:
    """Coefficients on inputs centred and scaled with training rows only."""

    names: tuple[str, ...]
    means: np.ndarray
    scales: np.ndarray
    coefficients: np.ndarray
    intercept: float

    def logits(self, rows: Sequence[Sample]) -> np.ndarray:
        return self.intercept + self.scaled(rows) @ self.coefficients

    def scaled(self, rows: Sequence[Sample]) -> np.ndarray:
        inputs = (_matrix(rows, self.names) - self.means) / self.scales
        if "form_margin" in self.names:
            inputs[_no_form(rows), self.names.index("form_margin")] = 0.0
        return inputs


@dataclass(frozen=True)
class Trees:
    """Gradient boosting, kept offline for comparison. It is never saved or loaded."""

    model: HistGradientBoostingClassifier

    def logits(self, rows: Sequence[Sample]) -> np.ndarray:
        return self.model.decision_function(_matrix(rows, FEATURES))


Model = HomeRate | Logistic | Trees


def _no_form(rows: Sequence[Sample]) -> np.ndarray:
    return _matrix(rows, ["form_missing"])[:, 0] == 1.0


def _sigmoid(values: np.ndarray) -> np.ndarray:
    return np.where(values >= 0, 1 / (1 + np.exp(-np.abs(values))),
                    np.exp(-np.abs(values)) / (1 + np.exp(-np.abs(values))))  # fmt: skip


def fit_home_rate(seasons: Sequence[Season]) -> HomeRate:
    _join(seasons)
    won = [season.home_won[game] for season in seasons for game in season.games]
    return HomeRate(sum(won) / len(won))


def fit_logistic(seasons: Sequence[Season], names: Sequence[str], c: float) -> Logistic:
    """L2 logistic regression with inverse strength ``c``. Refuses a fit that did not converge."""
    rows, labels, weights = _join(seasons)
    raw = _matrix(rows, names)
    means, scales = np.zeros(len(names)), np.ones(len(names))
    for column, name in enumerate(names):
        if name in CONTINUOUS:
            known = ~_no_form(rows) if name == "form_margin" else np.full(len(rows), True)
            means[column] = np.average(raw[known, column], weights=weights[known])
            spread = np.average((raw[known, column] - means[column]) ** 2, weights=weights[known])
            scales[column] = np.sqrt(spread) if spread > 0 else 1.0
    empty = Logistic(tuple(names), means, scales, np.zeros(len(names)), 0.0)
    # scikit-learn 1.10 renamed the setting: alpha = 1 / C.
    model = LogisticRegression(alpha=1 / c, solver="lbfgs", max_iter=2000, tol=1e-8)
    with warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)
        try:
            model.fit(empty.scaled(rows), labels, sample_weight=weights)
        except ConvergenceWarning as exc:
            raise StudyError(f"logistic regression with C={c} did not converge") from exc
    return Logistic(tuple(names), means, scales, model.coef_[0].copy(), float(model.intercept_[0]))


def fit_trees(seasons: Sequence[Season], depth: int) -> Trees:
    rows, labels, weights = _join(seasons)
    model = HistGradientBoostingClassifier(
        max_depth=depth, max_iter=100, learning_rate=0.05, min_samples_leaf=40,
        l2_regularization=1.0, early_stopping=False, random_state=SEED,
    )  # fmt: skip
    model.fit(_matrix(rows, FEATURES), labels, sample_weight=weights)
    return Trees(model)


def fit_calibration(model: Model, rows: Sequence[Sample], labels: np.ndarray) -> Calibration:
    """Weighted maximum likelihood for slope and offset on logits the model did not train on."""
    logits, weights = model.logits(rows), _weights(rows)
    signs = 2.0 * labels - 1

    def loss(parameters: np.ndarray) -> float:
        slope, offset = parameters
        return float(np.average(np.logaddexp(0, -signs * (slope * logits + offset)),
                                weights=weights))  # fmt: skip

    found = minimize(loss, x0=np.array([1.0, 0.0]), method="BFGS", options={"gtol": 1e-9})
    return Calibration(float(found.x[0]), float(found.x[1]))


# --------------------------------------------------------------------------------------------
# Measures
# --------------------------------------------------------------------------------------------


def _losses(p: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    clipped = np.clip(p, 1e-6, 1 - 1e-6)
    return (p - y) ** 2, -(y * np.log(clipped) + (1 - y) * np.log(1 - clipped))


def reliability(p: np.ndarray, y: np.ndarray, games: Sequence[str], w: np.ndarray) -> list[dict]:
    """Ten equal-width bins with 1.0 in the last one."""
    w = w / w.sum()
    index = np.minimum((p * 10).astype(int), 9)
    names = np.array(games)
    table = []
    for bin_number in range(10):
        inside = index == bin_number
        if inside.any():
            share = w[inside].sum()
            table.append(
                {
                    "from": bin_number / 10,
                    "to": (bin_number + 1) / 10,
                    "share": float(share),
                    "predicted": float((w[inside] * p[inside]).sum() / share),
                    "observed": float((w[inside] * y[inside]).sum() / share),
                    "moments": int(inside.sum()),
                    "games": len(set(names[inside])),
                }
            )
    return table


def _auc(p: np.ndarray, y: np.ndarray, w: np.ndarray) -> float | None:
    from sklearn.metrics import roc_auc_score

    return float(roc_auc_score(y, p, sample_weight=w)) if 0 < y.mean() < 1 else None


def metrics(p: np.ndarray, rows: Sequence[Sample], won: Mapping[str, int]) -> dict[str, Any]:
    """Game-weighted Brier, log loss, calibration error and rank measure."""
    y = np.array([won[row.game_id] for row in rows], dtype=float)
    w = _weights(rows)
    brier, log_loss = _losses(p, y)
    bins = reliability(p, y, [row.game_id for row in rows], w)
    return {
        "games": len({row.game_id for row in rows}),
        "moments": len(rows),
        "brier": float(np.average(brier, weights=w)),
        "log_loss": float(np.average(log_loss, weights=w)),
        "ece": sum(b["share"] * abs(b["predicted"] - b["observed"]) for b in bins),
        "auc": _auc(p, y, w),
    }


def _per_game(values: np.ndarray, rows: Sequence[Sample], games: Sequence[str]) -> np.ndarray:
    """Mean over each game's moments. Averaging these equals the weighted metric."""
    order = {game: i for i, game in enumerate(games)}
    index = np.array([order[row.game_id] for row in rows])
    return np.bincount(index, weights=values, minlength=len(games)) / np.bincount(
        index, minlength=len(games)
    )


def bootstrap(
    candidate: np.ndarray,
    baseline: np.ndarray,
    rows: Sequence[Sample],
    season: Season,
    *,
    replicates: int = 2000,
    seed: int = SEED,
) -> dict[str, Any]:
    """Paired candidate-minus-baseline differences. Negative favours the candidate."""
    games = list(dict.fromkeys(row.game_id for row in rows))
    y = np.array([season.home_won[row.game_id] for row in rows], dtype=float)
    report: dict[str, Any] = {"replicates": replicates, "seed": seed}
    weeks = np.array([season.week[game] for game in games])
    labels = sorted(set(weeks))
    for name, new, old in zip(
        ("brier", "log_loss"), _losses(candidate, y), _losses(baseline, y), strict=True
    ):
        difference = _per_game(new - old, rows, games)
        rng = np.random.default_rng(seed)
        drawn = rng.integers(0, len(games), size=(replicates, len(games)))
        by_game = difference[drawn].mean(axis=1)
        sums = np.array([difference[weeks == week].sum() for week in labels])
        sizes = np.array([(weeks == week).sum() for week in labels])
        picked = np.random.default_rng(seed).integers(
            0, len(labels), size=(replicates, len(labels))
        )
        by_week = sums[picked].sum(axis=1) / sizes[picked].sum(axis=1)
        report[name] = {
            "difference": float(difference.mean()),
            "game_interval": [float(v) for v in np.percentile(by_game, [2.5, 97.5])],
            "week_interval": [float(v) for v in np.percentile(by_week, [2.5, 97.5])],
        }
    return report


SLICES: Mapping[str, Callable[[Sample], bool]] = {
    "Q1": lambda s: s.period == 1,
    "Q2": lambda s: s.period == 2,
    "Q3": lambda s: s.period == 3,
    "Q4": lambda s: s.period == 4,
    "within 5 points": lambda s: abs(s.margin) <= 5,
    "last five minutes": lambda s: s.seconds_left <= 300,
    "neutral site": lambda s: s.values[FEATURES.index("neutral")] == 1.0,
    "missing form": lambda s: s.values[FEATURES.index("form_missing")] == 1.0,
}


# --------------------------------------------------------------------------------------------
# Development: 2019-2024
# --------------------------------------------------------------------------------------------


def _configurations() -> list[tuple[str, str, float]]:
    """(name, family, C or depth) for every model that competes."""
    found = [(f"{name} C={c}", name, c) for name in FEATURE_SETS for c in LOGISTIC_C]
    return [*found, *((f"trees depth={d}", "trees", float(d)) for d in TREE_DEPTHS)]


def _fit(family: str, value: float, seasons: Sequence[Season]) -> Model:
    if family == "trees":
        return fit_trees(seasons, int(value))
    return fit_logistic(seasons, FEATURE_SETS[family], value)


def _score(model: Model, season: Season, calibration: Calibration | None = None) -> dict[str, Any]:
    p = (calibration or Calibration()).apply(model.logits(season.samples))
    return metrics(p, season.samples, season.home_won)


def _decide_calibration(model: Model, season: Season) -> dict[str, Any]:
    """Fit on the earlier weeks, judge on the later ones, then refit on all if it helped."""
    weeks = sorted(season.week[game] for game in season.games)
    middle = weeks[len(weeks) // 2]
    early = season.only(lambda s: season.week[s.game_id] < middle)
    late = season.only(lambda s: season.week[s.game_id] >= middle)

    def labels(part: Season) -> np.ndarray:
        return np.array([part.home_won[s.game_id] for s in part.samples])

    trial = fit_calibration(model, early.samples, labels(early))
    before, after = _score(model, late), _score(model, late, trial)
    kept = after["brier"] < before["brier"]
    final = fit_calibration(model, season.samples, labels(season)) if kept else Calibration()
    return {
        "earlier_games": len(early.games),
        "later_games": len(late.games),
        "later_brier_before": before["brier"],
        "later_brier_after": after["brier"],
        "kept": kept,
        "slope": final.slope,
        "offset": final.offset,
    }


def _logits_digest(model: Model, season: Season) -> str:
    """Identity of a refitted model by its behaviour, rounded past platform noise."""
    values = ",".join(f"{value:.6f}" for value in model.logits(season.samples))
    return hashlib.sha256(values.encode()).hexdigest()


def _code_digest() -> str:
    folder = Path(__file__).parent
    data = b"".join((folder / name).read_bytes() for name in ("features.py", "train.py"))
    return hashlib.sha256(data).hexdigest()


def _save(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, indent=2, sort_keys=False, allow_nan=False)
    path.write_text(text + "\n", encoding="utf-8")


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise StudyError(f"{path.name} is missing. Run the study with --through 2024 first.")
    return json.loads(path.read_text(encoding="utf-8"))


def _versions() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "scipy": scipy.__version__,
        "scikit-learn": sklearn.__version__,
    }


def run_development(
    folder: Path, load: Callable[[int], Season], *, now: datetime, say: Callable[[str], None]
) -> dict[str, Any]:
    """Write the protocol, then fit, select and calibrate without opening the test season."""
    if (folder / "sealed.json").exists():
        raise StudyError("the sealed season was already opened, so the study is closed")
    protocol = {**PROTOCOL, "written_utc": f"{now:%Y-%m-%dT%H:%M:%SZ}",
                "code_sha256": _code_digest()}  # fmt: skip
    _save(folder / "protocol.json", protocol)
    say(f"protocol written before reading data: {folder / 'protocol.json'}")

    plan = PROTOCOL["seasons"]
    wanted = [*plan["fit"], plan["select"], plan["calibrate"]]
    seasons = {year: load(year) for year in wanted}
    for year, season in seasons.items():
        say(f"  {year}: {season.counts['games']} games, {season.counts['moments']:,} moments")

    configurations = _configurations()
    checks = []
    for check in PROTOCOL["expanding_checks"]:
        fitted = [seasons[year] for year in check["fit"]]
        target = seasons[check["evaluate"]]
        scores = {n: _score(_fit(f, v, fitted), target) for n, f, v in configurations}
        scores["home rate"] = _score(fit_home_rate(fitted), target)
        checks.append({**check, "brier": {n: round(s["brier"], 6) for n, s in scores.items()}})

    fitted = [seasons[year] for year in plan["fit"]]
    select = seasons[plan["select"]]
    trials = []
    for name, family, value in configurations:
        score = _score(_fit(family, value, fitted), select)
        trials.append({"name": name, "family": family, "value": value, **score})
    chosen, challenger = select_models(trials)
    say(f"  selected: {chosen['name']}; challenger: {challenger['name']}")

    refit = [*fitted, select]
    calibrate = seasons[plan["calibrate"]]
    frozen: dict[str, Any] = {}
    for role, trial in _roles(trials, chosen, challenger).items():
        model = _fit(trial["family"], trial["value"], refit)
        frozen[role] = {
            "name": trial["name"],
            "family": trial["family"],
            "value": trial["value"],
            "calibration": _decide_calibration(model, calibrate),
            "behaviour_sha256": _logits_digest(model, calibrate),
        }
        if isinstance(model, Logistic):
            frozen[role]["coefficients"] = _coefficients(model)
    report = {
        "protocol_sha256": content_hash(protocol),
        "frozen_utc": f"{now:%Y-%m-%dT%H:%M:%SZ}",
        "versions": _versions(),
        "home_rate": fit_home_rate(refit).rate,
        "seasons": {str(year): dict(season.counts) for year, season in seasons.items()},
        "data_sha256": {str(year): season.source_sha256 for year, season in seasons.items()},
        "expanding_checks": checks,
        "trials": trials,
        "selected": chosen["name"],
        "challenger": challenger["name"],
        "models": frozen,
    }
    _save(folder / "frozen.json", report)
    return report


def _coefficients(model: Logistic) -> dict[str, Any]:
    return {
        "features": list(model.names),
        "means": [float(v) for v in model.means],
        "scales": [float(v) for v in model.scales],
        "weights": [float(v) for v in model.coefficients],
        "intercept": model.intercept,
    }


def select_models(trials: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], Mapping]:
    """(selected by the simplicity rule, best one richer than the baseline)."""

    def quality(trial: Mapping[str, Any]) -> tuple[float, float]:
        return trial["brier"], trial["log_loss"]

    best = min(trials, key=quality)
    near = [trial for trial in trials if trial["brier"] <= best["brier"] + TOLERANCE]
    selected = min(near, key=lambda t: (SIMPLICITY.index(t["family"]), *quality(t)))
    richer = [t for t in trials if SIMPLICITY.index(t["family"]) > SIMPLICITY.index(BASELINE)]
    return selected, min(richer, key=quality)


def _roles(
    trials: Sequence[Mapping[str, Any]], chosen: Mapping, challenger: Mapping
) -> dict[str, Mapping[str, Any]]:
    """The models that the sealed season will score, each at its best validated setting."""

    def best(family: str) -> Mapping[str, Any]:
        return min((t for t in trials if t["family"] == family), key=lambda t: t["brier"])

    return {
        "baseline": best(BASELINE),
        "selected": chosen,
        "challenger": challenger,
        "clock+run": best("clock+run"),
        "full logistic": best("full"),
        "trees": best("trees"),
    }


# --------------------------------------------------------------------------------------------
# Sealed test
# --------------------------------------------------------------------------------------------


def run_sealed_test(
    folder: Path, load: Callable[[int], Season], *, now: datetime, say: Callable[[str], None]
) -> dict[str, Any]:
    """Score the frozen models once on the test season. A second run is refused."""
    if (folder / "sealed.json").exists():
        raise StudyError("the sealed season was already opened; its report is sealed.json")
    protocol, frozen = _read(folder / "protocol.json"), _read(folder / "frozen.json")
    if frozen["protocol_sha256"] != content_hash(protocol):
        raise StudyError("the protocol changed after the models were frozen")
    if protocol["code_sha256"] != _code_digest():
        raise StudyError("the study code changed after the protocol was written")

    plan = protocol["seasons"]
    earlier = {year: load(year) for year in [*plan["fit"], plan["select"], plan["calibrate"]]}
    for year, season in earlier.items():
        if frozen["data_sha256"][str(year)] != season.source_sha256:
            raise StudyError(f"the {year} data changed after the models were frozen")
    refit = [earlier[year] for year in [*plan["fit"], plan["select"]]]
    models: dict[str, tuple[Model, Calibration]] = {
        "home rate": (HomeRate(frozen["home_rate"]), Calibration())
    }
    for role, entry in frozen["models"].items():
        model = _fit(entry["family"], entry["value"], refit)
        if _logits_digest(model, earlier[plan["calibrate"]]) != entry["behaviour_sha256"]:
            raise StudyError(f"the {role} model could not be reproduced")
        mapping = Calibration(entry["calibration"]["slope"], entry["calibration"]["offset"])
        models[role] = (model, mapping)

    # Record that the season is being opened before anything about it is known.
    _save(folder / "sealed.json", {"opened_utc": f"{now:%Y-%m-%dT%H:%M:%SZ}", "status": "opened"})
    season = load(plan["test"])
    say(f"opened {plan['test']}: {season.counts['games']} games")
    examined = set(protocol["examined_games"])
    test = season.only(lambda s: s.game_id not in examined)
    development = season.only(lambda s: s.game_id in examined)
    report = {
        "opened_utc": f"{now:%Y-%m-%dT%H:%M:%SZ}",
        "status": "complete",
        "protocol_sha256": frozen["protocol_sha256"],
        "versions": _versions(),
        "data_sha256": season.source_sha256,
        "counts": dict(season.counts),
        "games_scored": len(test.games),
        "examined_games_apart": len(development.games),
        **_score_models(models, test, frozen),
        "examined_games": {
            role: _score(model, development, mapping)
            for role, (model, mapping) in models.items()
            if development.samples
        },
    }
    report["promotion"] = _promotion(report, frozen)
    if report["promotion"]["promoted"]:
        report["model_file"] = _export(folder, frozen, report)
        report["prediction_time"] = time_predictions(folder / report["model_file"], test.samples)
    _save(folder / "sealed.json", report)
    return report


def _score_models(
    models: Mapping[str, tuple[Model, Calibration]], test: Season, frozen: Mapping[str, Any]
) -> dict[str, Any]:
    predictions = {
        role: mapping.apply(model.logits(test.samples)) for role, (model, mapping) in models.items()
    }
    y = np.array([test.home_won[s.game_id] for s in test.samples], dtype=float)
    names = [s.game_id for s in test.samples]
    slices: dict[str, Any] = {}
    for name, rule in SLICES.items():
        keep = np.array([rule(sample) for sample in test.samples])
        part = test.only(rule)
        if part.samples:
            row = {role: metrics(p[keep], part.samples, test.home_won)["brier"]
                   for role, p in predictions.items()}  # fmt: skip
            games = len(part.games)
            slices[name] = {"games": games, "descriptive_only": games < 30, "brier": row}
    return {
        "models": {
            role: metrics(p, test.samples, test.home_won) for role, p in predictions.items()
        },
        "against_baseline": {
            role: bootstrap(p, predictions["baseline"], test.samples, test)
            for role, p in predictions.items()
            if role not in ("baseline", "home rate")
        },
        "reliability": {
            role: reliability(predictions[role], y, names, _weights(test.samples))
            for role in ("baseline", "challenger")
        },
        "slices": slices,
        "names": {role: entry["name"] for role, entry in frozen["models"].items()},
    }


def _promotion(report: Mapping[str, Any], frozen: Mapping[str, Any]) -> dict[str, Any]:
    limits = PROTOCOL["promotion"]
    baseline, selected = report["models"]["baseline"], report["models"]["selected"]
    difference = report["against_baseline"]["selected"]
    close = report["slices"]["within 5 points"]
    regression = close["brier"]["selected"] - close["brier"]["baseline"]
    family = frozen["models"]["selected"]["family"]
    conditions = {
        "enough untouched games": report["games_scored"] >= limits["untouched_games_at_least"],
        "selected model is richer than the baseline": SIMPLICITY.index(family)
        > SIMPLICITY.index(BASELINE),
        "Brier interval below zero": difference["brier"]["game_interval"][1]
        < limits["brier_difference_upper_95_below"],
        "log loss not worse": selected["log_loss"] <= baseline["log_loss"],
        "calibration error within limit": selected["ece"] <= limits["ece_at_most"],
        "no close-game regression": close["descriptive_only"]
        or regression <= limits["close_game_brier_regression_at_most"],
        "exportable without a tree": family != "trees",
    }
    return {"conditions": conditions, "promoted": all(conditions.values())}


def _export(folder: Path, frozen: Mapping[str, Any], report: Mapping[str, Any]) -> str:
    """Write the promoted logistic model as checked coefficients."""
    entry, plan = frozen["models"]["selected"], PROTOCOL["seasons"]
    numbers = entry["coefficients"]
    path = folder / "model-wp1.json"
    write_model(
        path,
        {
            "model_v": "wp1", "target": "home_win", "league": "WNBA",
            "features": numbers["features"], "means": numbers["means"],
            "scales": numbers["scales"], "coefficients": numbers["weights"],
            "intercept": numbers["intercept"], "slope": entry["calibration"]["slope"],
            "offset": entry["calibration"]["offset"],
            "fitted_seasons": [*plan["fit"], plan["select"]],
            "calibrated_season": plan["calibrate"], "valid_from_season": plan["test"],
            "seed": SEED, "versions": _versions(), "data_sha256": frozen["data_sha256"],
            "report": {k: report["models"]["selected"][k] for k in ("brier", "log_loss", "ece")},
        },
    )  # fmt: skip
    return path.name


def time_predictions(path: Path, rows: Sequence[Sample], calls: int = 1000) -> dict[str, float]:
    """Milliseconds for one probability from ready features, after 100 warm-up calls."""
    model = load_checked(path)
    if model is None:
        raise StudyError("the exported model could not be loaded again")
    seconds = []
    for number in range(calls + 100):
        values = rows[number % len(rows)].values
        started = time.perf_counter()
        probability(model, values)
        if number >= 100:
            seconds.append(time.perf_counter() - started)
    ordered = sorted(seconds)
    return {
        "p50_ms": round(ordered[calls // 2] * 1000, 4),
        "p95_ms": round(ordered[int(calls * 0.95)] * 1000, 4),
    }
