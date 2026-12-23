# GameDay

Replay a basketball game one play at a time, answer a question about what happens next, and see
the exact play that settled it. The finished game becomes a short recap in which every number
points to its source.

**[Try the replay](https://gameday-replay.streamlit.app)** · [What was checked](docs/validation.md) · [API](docs/api.md)

> **Synthetic example · no historical result.** The games in this repository are original and
> fictional. They run through the same pipeline that was tested privately on seven real WNBA
> seasons.

![A paused replay: Harbor leads Ridge 14 to 10 in the first quarter. The question "Who scores the next point before this period ends?" is settled, with the four plays that were checked and the basket at 5:41 that decided it.](docs/media/replay.png)

## Try it

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS or Linux. It
installs Python 3.12 and the locked packages.

```bash
uv sync --frozen --extra api
uv run --frozen --extra api streamlit run app.py --server.address 127.0.0.1
```

1. Press **Replay a Featured Game**. The score, clock and plays start moving.
2. The replay stops by itself when something happens and asks who scores next. Take your time:
   there is no countdown.
3. Press **Continue**. Your answer was locked before the next play was read, and the panel shows
   which play decided it.
4. Switch to **Express**, finish the game and open the report. In the studio you can check, edit
   and download the recap. Nothing is sent anywhere.

## How it works

```mermaid
flowchart TD
  Source[Recorded plays] --> Audit[Audit of order, clocks and totals]
  Audit -->|admitted games only| Snapshot[(Read-only SQLite snapshot)]
  Snapshot -->|one play at a time| Reducer[Reducer: score, signals, questions, settlement]
  Reducer --> Service[Shared service]
  Service --> UI[Streamlit dashboard]
  Service --> API[Read-only HTTP API]
```

- **Nothing can look ahead.** The reducer receives one event at a time. Tests change the future of
  a game in many ways and require that everything shown so far stays identical, byte for byte.
- **An answer locks before the evidence exists.** A question closes before the next event is
  requested, so the opening play can never settle it.
- **Doubt excludes a game.** A stream is replayed only if its order, clocks, period scores and
  final agree with the schedule. A recording that breaks later voids open questions.
- **One implementation, two front ends.** The dashboard and the API show the same documents. The
  dashboard runs without the API.
- **Copy cannot invent numbers.** Drafts come from fixed templates, and a draft with a number that
  is not one of its facts is rejected.

| Question | Asked | Settled by |
|---|---|---|
| Who wins, including overtime? | Before tip, optional | The verified final |
| Who scores the next point before this period ends? | At most once, on the first run, lead change, comeback or busy stretch with 90 seconds left in the period, or on the first score from 6:00 in Q1 | The next points in that period. If there are none, the answer is Neither |

The excitement score is an editorial weighting of closeness, run, lead change, time played and
recent scores. It is not a probability and does not measure viewers.

## What was checked

Real seasons were processed privately. Only totals are published here;
[docs/validation.md](docs/validation.md) explains each check and what it cannot show.

| Check | Cohort | Result |
|---|---|---|
| Games admitted after the audit | 1,511 scheduled regular-season games, 2019–2025 | 1,498 |
| Scores rebuilt exactly, against an independent scan | 1,498 admitted games | 1,498 |
| Questions settled exactly, against the same scan | 2,996 questions | 2,996 |
| Report figures supported | 8,988 figures | 8,988 |
| 15 plays with storage reads, p95 | 5,600 batches, 2-core Linux | 4.1 ms (limit 100) |
| Slowest API route, p95 with five clients | 700 requests, same machine | 160 ms (limit 300) |

### Does momentum predict the winner?

Not in this study. Adding recent runs to score and clock changed the Brier score by +0.0001
(95% interval −0.00002 to +0.0003) on 275 games from 2025. Adding recent form improved it from
0.1619 to 0.1545, but the interval includes zero (−0.0175 to +0.0026). The rule set in advance
was not met, so the app shows no win probability. The method and the full result are in the
[model card](docs/model-card.md).

## HTTP API

```bash
uv run --frozen --extra api python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
curl -fsS "http://127.0.0.1:8000/v1/games/syn-1/state?v=demo1&at=18"
```

Any moment of a game can be reproduced from a snapshot name and a cursor. Endpoints, examples and
a complete client are in [docs/api.md](docs/api.md), the contract is in
[docs/openapi.json](docs/openapi.json).

## Use real seasons on your own computer

Real files are not included and are never uploaded. SportsDataverse allows private research with
credit. Whether you may show historical games in public is a separate question that this project
has not cleared, so the tool opens them on your own computer only.

```bash
gd() { uv run --frozen --extra api python -m gameday.cli "$@"; }
gd rights --provider espn --use research --status allowed --seasons 2025 \
  --basis "SportsDataverse DATA-USE.md: private research, CC BY 4.0 credit" --reviewer "<your name>"
gd fetch --provider espn --season 2025 --record-lock
gd build --provider espn --season 2025 --locked --output data/private/season.sqlite
gd evaluate --snapshot data/private/season.sqlite
gd serve-local --snapshot data/private/season.sqlite
```

Everything stays in `data/private/`, which Git ignores. Sources, permissions and findings about the
files are in [docs/data.md](docs/data.md).

## Limits

- A recording is replayed. It cannot show when a play first reached viewers, and corrections made
  before publication are invisible.
- With at most one contextual question per game, the first trigger always came in the first
  quarter. The rules therefore say nothing about late-game questions.
- Anyone can look up a historical result, so points are for fun. There are no accounts, prizes or
  odds.
- The independent scan reads other columns of the same publisher's files. It checks this program,
  not the recording. Two games were also compared with separate public records.
- Nothing here measures engagement or saved time.

## Repository

```text
app.py, ui/          Streamlit dashboard
api/                 read-only FastAPI service
gameday/             the engine: audit, snapshot, reducer, signals, picks, settlement, reports
gameday/providers/   source adapters and the locked, rights-gated download
gameday/evaluate.py  independent scan, benchmark and release checks
gameday/ml/          offline win-probability study, not used by the app
data/demo.sqlite     two fictional games, rebuilt from tests/fixtures/games.json
docs/                data, decisions, validation, API, model card, deployment, demo script
```

| Read this | For |
|---|---|
| [docs/decisions.md](docs/decisions.md) | Why it is built this way, and what was rejected |
| [docs/validation.md](docs/validation.md) | Evidence, failures found on the way, open checks |
| [docs/deploy.md](docs/deploy.md) | Hosting, container, checks after release, rollback |
| [docs/demo.md](docs/demo.md) | An 80-second walkthrough |

## Contribute

```bash
uv sync --frozen --all-extras
uv run --frozen --all-extras python -m pytest -q -m "not historical"
uv run --frozen --all-extras ruff check .
uv run --frozen --all-extras ruff format --check .
uv run --frozen --all-extras python -m gameday.cli verify-release
```

Tests run offline. Tests that need private seasons report **BLOCKED** when the files are missing
and never count as passed. Small fixes with a fixture and a test are welcome. A change to a rule
needs a new rules version. Please do not add data you cannot license, player names or logos.

## Credit and notice

Private research used data from **SportsDataverse (sportsdataverse.org), CC BY 4.0**, releases
[`espn_wnba_pbp`](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/espn_wnba_pbp)
and [`espn_wnba_schedules`](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/espn_wnba_schedules).
Upstream data originates with ESPN. None of it is in this repository.

GameDay is an independent demonstration. Historical replays use recorded events. Simulated
examples are labeled. No affiliation with or endorsement by any league, team or platform is
implied. Points have no financial value.

## Licence

No licence has been chosen yet, so all rights are reserved for now. Third-party packages and data
keep their own terms.
