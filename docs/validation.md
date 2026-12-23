# Validation

What was checked, how, and what the checks cannot show. Numbers come from runs on 23 December 2026
with version 1.0.0, Python 3.12.16 on Linux (x86-64, 2 cores). Real seasons were processed
privately, so only totals appear here.

## Summary

| Claim | Evidence | Status |
|---|---|---|
| Admitted games are rebuilt exactly | Independent scan, 1,498 of 1,498 games | verified, same publisher |
| Questions are settled exactly | Independent scan, 2,996 of 2,996; fictional games against a hand-made answer file | verified |
| Two featured games match separate records | Official scorer's report for one, public play-by-play and club recap for the other | verified for the values listed below |
| Nothing shown depends on a later play | Mutation tests on fictional and private games | verified |
| Two visitors never share state | Two sessions in tests, two tabs in one browser | verified |
| The dashboard works without the API | Run with FastAPI, Uvicorn and scikit-learn blocked | verified |
| The API image starts | Built on a stand-in base image, because the registry was unreachable | base image itself not tested |
| Runs work as win forecasts | [Model card](model-card.md) | **not supported** |
| Better engagement or saved time | No partner study was run | not claimed |

## Independent scan

`evaluate` compares every replayed game with a separate reading of the original file. The scan
walks the publisher's running score, two columns that the adapter never reads. It takes side and
points from each increase and answers the questions with its own loops. It imports nothing from the
replay, and a test enforces that.

```bash
uv run --frozen --extra api python -m gameday.cli evaluate --snapshot data/private/season.sqlite
```

| Season | Scheduled | Admitted | Events | Games exact | Questions exact | Report figures | Pregame records |
|---|---:|---:|---:|---:|---:|---:|---:|
| 2019 | 204 | 200 | 77,277 | 200 | 400 | 1,200 | 400 |
| 2020 | 132 | 129 | 49,987 | 129 | 258 | 774 | 258 |
| 2021 | 192 | 192 | 73,214 | 192 | 384 | 1,152 | 384 |
| 2022 | 216 | 214 | 83,100 | 214 | 428 | 1,284 | 428 |
| 2023 | 241 | 239 | 93,582 | 239 | 478 | 1,434 | 478 |
| 2024 | 240 | 239 | 92,230 | 239 | 478 | 1,434 | 478 |
| 2025 | 286 | 285 | 110,737 | 285 | 570 | 1,710 | 570 |
| All | 1,511 | 1,498 | 580,127 | 1,498 | 2,996 | 8,988 | 2,996 |

- **Games exact:** the same scoring plays in the same order, the same period scores, and the final in
  the schedule.
- **Questions exact:** the same answer and the same deciding play. No question was void, and there
  were no false voids.
- **Report figures:** six per game: final score, winner, overtime periods, lead changes, longest run
  and comeback.
- **Pregame records:** games counted, wins and points for each side, recomputed from the schedule
  file with pandas.
- Rebuilding a season from its cached files took 1.8 to 3.7 seconds and gave the same content digest
  every time. Peak memory was 324 MiB.

The 13 rejected games are listed by reason in [data.md](data.md#exclusions).

**Can this check fail?** Yes. Tests move one basket to the other team, let a basket appear one play
early, change a final and change an earlier result. The evaluation reports each of them and exits
with code 5.

**What it cannot show.** Scan and replay read files from the same publisher. A play that the
publisher missed would be missing from both.

## Two games against separate records

The two best-matched games of 2025 were chosen by the pregame rule and frozen before their
questions were reviewed. The final of one of them had already appeared in an earlier list of
overtime games. The rule uses no results, so it could not affect the choice.

| Compared | First game | Second game |
|---|---|---|
| Record used | Official scorer's report, published by the league | Public play-by-play, published box scores, a club recap |
| Period scores and final | match | match, two overtimes included |
| Scoring plays up to the first question's settlement | 13 of 13 match | 4 of 4 match |
| Contextual question: moment, score, deciding play | match | match |
| Winner question | match | match |
| Lead changes and ties for the game | match | match |

The records were read as extracted text on 23 December 2026. No official report was found for the
second game, and public sources may share the league's own feed. `evaluate` also draws 30 further
games (seed 173) and lists overtime and same-clock cases. Comparing those with official reports is
still **open**, and so is a second reviewer.

## What the questions look like

| 1,498 games | Count |
|---|---:|
| Games with a contextual question | 1,498 |
| Asked after a lead change | 849 |
| Asked after a run of six or more | 383 |
| Asked after a comeback | 1 |
| Routine scoring update, because nothing stood out by 6:00 in Q1 | 265 |
| Answered by the home side, the away side, neither | 754, 744, 0 |
| Asked in the first quarter | 1,498 |

This is the main product finding. With one contextual question per game and early leads changing
hands often, the question always came in the first quarter. It was never asked in overtime (55
games) or within five points in the last two minutes (613 games). "Neither" is covered by tests on
fictional games but never happened. A later rules version could hold a question back for the fourth
quarter. That needs its own evaluation before anybody relies on it.

Open questions were also left alone for ten simulated seconds in all 1,498 games. None moved.

## Leakage tests

For many cursors the tests keep the past, change the future and compare everything visible so far:
state, signal, reasons, questions, settlement, copy, model features and the public JSON. Changes
include swapped sides, a different winner, extra overtime, a cut-off recording and a burst of
points. A reader that raises when anything asks for a later row covers the storage path. Preview
tests change the current game and later results. The same tests run on private seasons with
`-m historical`.

They show that the code respects the boundary. They cannot show when a corrected play was first
published.

## Browser checks

Chromium 159 driven by Playwright 1.63, fictional games, 23 December 2026. Safari and Firefox were
not tested.

| Check | Result |
|---|---|
| First click to moving score | 0.19 s on the same machine |
| Timer at Standard speed, 84 updates | median 499 ms, p95 548 ms, five plays each time, none lost |
| Keyboard only: start, answer, continue, pause | works; focus outline 3 px; focus stays on Pause while plays arrive |
| Text contrast on all views, charts included | lowest 4.69:1 without disabled controls (target 4.5:1) |
| Widths 320, 390, 768 px, and 1440 px at 200% zoom | no sideways scrolling, answer buttons 44 px high |
| Two tabs of one browser | separate games, answers and points |
| Reload | starts clean, because sessions live in memory only |
| Slow line (300 ms, 720 kbit/s) | first page after 33 s, question and proof work |
| Downloaded text | recap, label, credit and source plays |
| Console errors | none |
| Server memory after ten visits | 97 to 120 MiB |

Two faults were found this way and fixed:

- **The replay ran at half speed.** The browser timer fires a few milliseconds early about half of the
  time, and the due check ignored each early call. Updates came every 934 ms instead of 500. A call
  now counts from 0.4 s after the last one, and a test covers it.
- **Side panels were cut off between 640 and 900 px.** Columns now stack below 900 px.

## Speed

```bash
uv run --frozen --extra api python -m gameday.cli benchmark --bundle data/demo.sqlite --repeats 100
```

Fictional games, one machine, local loopback. These are not internet or hosting times.

| Operation | p50 | p95 | Limit |
|---|---:|---:|---:|
| 15 plays with storage reads (5,600 batches) | 3.8 ms | 4.1 ms | 100 ms |
| Whole game to its final (200) | 14.8 ms | 15.4 ms | |
| One draft (600) | 0.02 ms | 0.04 ms | 100 ms mean |
| Open and verify the bundle (5) | 1.3 ms | 2.1 ms | |

| API route, 100 requests each | p95, one client | p95, five clients |
|---|---:|---:|
| health | 2.0 ms | 8.5 ms |
| games | 1.0 ms | 4.4 ms |
| preview | 2.0 ms | 9.1 ms |
| events | 3.1 ms | 22.9 ms |
| state | 18.0 ms | 147.2 ms |
| picks | 16.4 ms | 160.2 ms |
| report | 16.7 ms | 149.8 ms |

No request failed. The limit is 300 ms. State, picks and report replay the whole prefix each time,
which is the price of an API without stored state.

## Container

The image was built and run on a stand-in base with the same Python version, because the test
machine could not reach a registry. In that test it started in 0.5 s, ran as user 10001 on a
read-only file system, contained only the code, the locked packages and the fictional bundle,
reported healthy, used 50 MiB, and answered `429` after a burst of 20 requests. The test also found
that a minimal base may lack time zone data, so `tzdata` is now a pinned dependency. The pinned
official base image is built for the first time by continuous integration.

## Automated tests

```bash
uv run --frozen --all-extras python -m pytest -q -m "not historical"
uv run --frozen --all-extras python -m pytest -q -m historical
```

The first command needs no data and no network. The second needs private seasons and reports
**BLOCKED** without them. A blocked test is never counted as passed.

## Still open

- Compare the 30 sampled games and the stress list with official reports, ideally by two people.
- Safari and Firefox, and a screen reader.
- Cold start and wake-up time on the public host, measured after deployment.
- Public display rights for historical games. Until they are cleared, public material is fictional.
