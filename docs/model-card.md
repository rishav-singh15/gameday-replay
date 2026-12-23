# Win-probability study

**Status: not promoted.** The application shows no win probability. This page records an offline
study, its negative result and the conditions that were fixed before the last season was opened.

## Question

Does a compact model estimate the chance of a home win better than score and clock alone, by enough
to justify a second display? Nothing in the replay depends on the answer: questions, settlement and
reports never use a model.

## Data

Admitted regular-season WNBA games from SportsDataverse (CC BY 4.0, upstream ESPN), processed
privately. Only totals are published. Each game contributes the first play in each elapsed minute
from 1 to 39 of regulation. Overtime is never sampled, but it counts in the label.

| Season | Use | Games | Moments | Home wins | Overtime | Neutral site | Form missing |
|---|---|---:|---:|---:|---:|---:|---:|
| 2019 | fit | 200 | 7,800 | 123 | 5 | 0 | 20 |
| 2020 | fit | 129 | 5,024 | 65 | 3 | 129 | 18 |
| 2021 | fit | 192 | 7,488 | 103 | 13 | 0 | 21 |
| 2022 | fit | 214 | 8,346 | 116 | 11 | 0 | 22 |
| 2023 | select | 239 | 9,321 | 124 | 10 | 0 | 21 |
| 2024 | calibrate | 239 | 9,321 | 125 | 8 | 1 | 21 |
| 2025 | test once | 285 | 11,115 | 160 | 5 | 1 | 22 |

The 2020 season was played at one venue, so every game counts as neutral. "Form missing" means that
one side had fewer than three earlier games. Thirteen scheduled games were rejected by the audit
([data notes](data.md)) and are not part of the study.

**Label.** 1 if the home side has more points at the final, overtime included.

**Features.** Margin; share of regulation left; margin divided by √(1 + minutes left); points
difference over the last 120 seconds; current unanswered run, clipped to ±12; difference in mean
margin over up to five earlier games, with a flag when it is missing; neutral-site flag. All of
them come from the plays up to that moment. Game ids, later clocks, row counts, line-ups, odds and
outside probabilities are not used.

**Weights.** Every game counts once. Its moments share that weight.

## Protocol

Written to disk before the first season was read, together with a hash of the study code.

1. Fit on 2019–2022, with expanding checks on 2021 and 2022, each repeated without 2020.
2. Choose on 2023 by Brier score. A simpler configuration within 0.002 of the best is preferred.
3. Refit through 2023. Try a sigmoid calibration on 2024: fit on the earlier half, keep it only if
   it helps on the later half.
4. Freeze models, calibration and comparisons. Open 2025 once.

Steps 1 to 3 were run twice. After the first run, the comparison of recent runs with the baseline
was added to the list. The chosen model did not change, and 2025 was still closed. The code of the
last step was rehearsed with 2024 in place of 2025.

Compared: training home-win rate; logistic regression on score, score and clock (the baseline),
plus form, plus runs, and all features, with C of 0.1, 1 and 10; gradient-boosted trees with depth 2
and 3.

**This is a retrospective test, not an untouched one.** The 2025 files were profiled, audited and
replayed while the software was built. Ten games that had been looked at individually are scored
separately and left out below. The 2026 season is reserved and has not been opened.

## Development results

| Configuration (best C or depth) | Brier 2023 | Log loss 2023 |
|---|---:|---:|
| Score and clock, form | **0.1452** | 0.4340 |
| Trees, depth 2 | 0.1454 | 0.4395 |
| All features | 0.1464 | 0.4369 |
| Score and clock, runs | 0.1562 | 0.4646 |
| Score and clock (baseline) | 0.1562 | 0.4647 |
| Score only | 0.1585 | 0.4761 |

Selected: score, clock and form with C = 0.1. Calibration on 2024 made the later half slightly
worse for every model (for the selected one, Brier 0.1501 before and 0.1524 after), so none was
kept.

## Result on 2025

275 games, each scored at up to 39 moments. Differences are model minus baseline, so negative is
better. Intervals come from 2,000 paired resamples of whole games.

| Model | Brier | Log loss | ECE | Brier difference, 95% interval |
|---|---:|---:|---:|---|
| Training home-win rate | 0.2453 | 0.6837 | 0.029 | |
| Score and clock (baseline) | 0.1619 | 0.4743 | 0.030 | |
| Score, clock and form (selected) | 0.1545 | 0.4575 | 0.034 | −0.0074 (−0.0175 to +0.0026) |
| All features | 0.1542 | 0.4567 | 0.031 | −0.0077 (−0.0176 to +0.0023) |
| Trees, depth 2 | 0.1574 | 0.4677 | 0.035 | −0.0045 (−0.0133 to +0.0047) |
| Score, clock and recent runs | 0.1620 | 0.4746 | 0.030 | +0.0001 (−0.00002 to +0.0003) |

Resampling calendar weeks instead of games gives −0.0154 to +0.0012 for the selected model.

| Promotion condition, fixed in advance | Met |
|---|---|
| At least 100 games not examined one by one | yes, 275 |
| Selected model is richer than the baseline | yes |
| Upper end of the Brier interval below zero | **no**, +0.0026 |
| Log loss not worse | yes |
| Calibration error at most 0.05 | yes, 0.034 |
| No loss above 0.01 Brier within five points | yes, 0.2004 against 0.2178 |

One condition failed, so nothing was exported.

### Where the difference comes from

| Slice (275 games each) | Baseline Brier | Selected Brier |
|---|---:|---:|
| First quarter | 0.2373 | 0.2183 |
| Second quarter | 0.1904 | 0.1815 |
| Third quarter | 0.1465 | 0.1415 |
| Fourth quarter | 0.0763 | 0.0793 |
| Within five points | 0.2178 | 0.2004 |
| Last five minutes | 0.0589 | 0.0641 |

Earlier form helps while little has been played and slightly hurts at the end, where the score says
almost everything. That pattern was seen after the test and is a hypothesis for the reserved
season, not a finding. Slices with fewer than 30 games (one neutral game, 21 with missing form) are
too small to read.

### Reliability of the selected model

| Predicted | Mean prediction | Home wins | Moments | Games |
|---|---:|---:|---:|---:|
| 0.0–0.1 | 0.033 | 0.046 | 1,348 | 116 |
| 0.1–0.2 | 0.149 | 0.230 | 779 | 136 |
| 0.2–0.3 | 0.249 | 0.339 | 765 | 159 |
| 0.3–0.4 | 0.351 | 0.391 | 773 | 176 |
| 0.4–0.5 | 0.452 | 0.507 | 809 | 189 |
| 0.5–0.6 | 0.550 | 0.582 | 879 | 203 |
| 0.6–0.7 | 0.650 | 0.657 | 988 | 203 |
| 0.7–0.8 | 0.751 | 0.695 | 1,046 | 187 |
| 0.8–0.9 | 0.853 | 0.815 | 1,128 | 177 |
| 0.9–1.0 | 0.967 | 0.970 | 2,210 | 158 |

Moments of one game share an ending, so the counts look larger than the evidence is.

## What this does and does not say

- Recent scoring runs carried no measurable extra information about the winner once score and clock
  were known. The replay's runs and excitement score describe what happened. They are not forecasts.
- Recent form probably helps early in a game, but one season of 275 games cannot confirm it under
  the rule that was chosen.
- Team and season effects can make game-level intervals too narrow.
- Results cover regular-season WNBA games with this publisher's play order. Nothing is claimed for
  other leagues, live data or betting.

## Reproduce

You need the private seasons ([data notes](data.md)) and a recorded permission for model training.

```bash
gd() { uv run --frozen --all-extras python -m gameday.cli "$@"; }
gd rights --provider espn --use model_training --status allowed --seasons 2019-2025 \
  --basis "SportsDataverse DATA-USE.md: private research, CC BY 4.0 credit" --reviewer "<your name>"
gd history --provider espn --start 2019 --end 2025 --reuse-locked
gd study --seed 173 --through 2024
gd study --seed 173 --sealed-test 2025
```

The second study command runs once. It refuses to start if the protocol, the code or an earlier
season changed after the models were frozen, and it refuses to run again after 2025 was opened.

If a later model qualifies, it is exported as a small JSON file of coefficients. The loader checks
its digest, league, season and feature list, and returns no number when anything is in doubt.
Pickled models are never loaded. Publishing a trained model would also need its own permission.

Environment of the published run: Python 3.12.16, NumPy 2.5.5, SciPy 1.18.1, scikit-learn 1.10.0,
23 December 2026.
