# Data sources, permissions and observed profile

This file is the public record of where GameDay's data comes from, what each use is allowed to
do, and what the files actually contain. Contracts, reviewer names and private correspondence
are kept out of it. The binding, machine-readable decisions live in the owner's private
`data/private/rights.json`, written with `python -m gameday.cli rights`.

**The repository contains no historical data.** The two games in `data/demo.sqlite` are fictional
and are rebuilt from `tests/fixtures/games.json`.

Credit line for every derived output:

> Data: SportsDataverse (sportsdataverse.org), CC BY 4.0 — release
> [`espn_wnba_pbp`](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/espn_wnba_pbp)
> and [`espn_wnba_schedules`](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/espn_wnba_schedules),
> retrieved 22–23 December 2026, transformed by GameDay (projected columns, normalised order and
> clocks).
> Upstream data originates with ESPN; league and team names and marks belong to their owners.

## 1. Sources

| Source | Role | Release tag and file | Used |
|---|---|---|---|
| SportsDataverse ESPN WNBA plays | primary plays | `espn_wnba_pbp` / `play_by_play_{season}.parquet` | 2019–2025, privately |
| SportsDataverse ESPN WNBA schedules | primary schedule and private reference lines | `espn_wnba_schedules` / `wnba_schedule_{season}.parquet` | 2019–2025, privately |
| SportsDataverse WNBA Stats plays and schedules | fallback only | `wnba_stats_pbp`, `wnba_stats_schedules` | not needed and not acquired |
| Official scorer's reports and public play-by-play | separate check of single games | public pages, read as text | two games ([validation](validation.md)) |

## 2. Permission evidence matrix

Reviewed 2026-12-22 against the
[SportsDataverse data-use statement](https://github.com/sportsdataverse/sportsdataverse-data/blob/main/DATA-USE.md),
the [Disney US terms of use](https://disneytermsofuse.com/english/) (ESPN products) and the
[WNBA terms of use](https://www.wnba.com/terms-of-use). Territory: unspecified. Actor: the project
owner, working privately. This is a working record, not legal advice. Re-review on any release,
terms or scope change, and before any public use of historical data.

| Use | Status | Basis and limits |
|---|---|---|
| Private research (download, analyse locally) | allowed with basis | The data-use statement says private, personal or academic research needs no fee and no permission. The owner records this decision locally; the tool refuses to fetch without it. |
| Raw storage | allowed with basis, private only | Same statement covers storing. Raw files stay under `data/private/raw/` and are never committed. Cache rather than refetch, as the publisher asks. |
| Model training | allowed with basis, private only | The statement covers modelling for research. Publishing a trained model is a separate, unknown use. None was published. |
| Public on-screen display of historical games | unknown | The CC BY grant does not override upstream terms; the publisher says public display is the user's call. Disney's terms restrict automated extraction and business use of ESPN products; their effect on a compiled third-party file is unresolved. |
| Downloadable text (recaps, exports) of historical games | unknown | As above. |
| Video and screenshots of historical games | unknown | As above; also covers team names shown on screen. |
| Public API responses with historical events | unknown | As above. |
| Redistribution of files or a derived database | prohibited for bulk copies; derived subsets unknown | The publisher asks users to link to releases rather than re-host bulk copies. A small derived bundle needs its own decision. |
| Commercial reuse | unknown | The publisher cannot clear upstream commercial rights. Out of scope for this project. |
| Attribution | required | Credit line above in the app, README and every export. |
| League and team names, logos, odds | not covered | Excluded from the licence. Logos and betting columns are never read. |

Consequence: research proceeds privately. Until display, redistribution, text export and API use are
cleared, the public deployment uses original fictional games labelled "Synthetic example · no
historical result", and showing historical games in public stays **blocked**.

## 3. Acquisition (research use only)

Run from the repository root after recording the research decision. Everything is written under
the untracked `data/private/` directory.

```bash
uv run --frozen --extra api python -m gameday.cli rights --provider espn --use research \
  --status allowed --seasons 2025 \
  --basis "SportsDataverse DATA-USE.md: private research needs no permission; CC BY 4.0 credit" \
  --reviewer "<your name>"
uv run --frozen --extra api python -m gameday.cli fetch --provider espn --season 2025 --record-lock
uv run --frozen --extra api python -m gameday.cli inspect --provider espn --season 2025
uv run --frozen --extra api python -m gameday.cli fetch --provider espn --season 2025 --locked --offline
```

What the tool guarantees (implemented and tested):

- Release metadata comes from `GET https://api.github.com/repos/sportsdataverse/sportsdataverse-data/releases/tags/{tag}`,
  paging through assets if the exact name is absent. Unauthenticated, 60 requests per hour per
  address; a fetch uses about four. A used-up limit is reported with its reset time.
- Downloads use only the preset `https://github.com/.../releases/download/{tag}/{name}` route.
  Every redirect hop must be HTTPS to `github.com`, `objects.githubusercontent.com` or
  `release-assets.githubusercontent.com`. No credentials are sent.
- 30 s timeout per blocking operation, two transient retries with backoff, `Retry-After`
  honoured up to 120 s, one download at a time, 128 MiB cap per file.
- HTML, JSON or anything without Parquet framing and readable metadata is rejected. The SHA-256
  is compared with GitHub's published digest when present and with the listed size.
- Accepted files are promoted by atomic rename to `data/private/raw/{sha256}/{filename}` and made
  read-only.
- `data/private/sources.lock.json` records provider, tag, release ID, asset ID, the stable
  request URL (never the expiring redirect), filename, size, asset update time, UTC fetch time,
  SHA-256, published digest, schema fingerprint, row count, licence URL, permitted use and tool
  version.
- `--locked` re-checks GitHub but serves only the locked bytes; if upstream changed it says so and
  keeps the last good snapshot. `--locked --offline` uses no network. `--record-lock` refuses an
  upstream change unless `--accept-change` is given after review; replaced entries are appended to
  `data/private/lock-history.jsonl`, and old bytes stay in the cache.

Exit codes: 0 success, 2 invalid input, 3 unavailable or unapproved source, 4 integrity failure,
5 a failed check. `history --start 2019 --end 2025 --reuse-locked` does the same for several seasons.

## 4. Observed profile: ESPN 2025

Read on 22 December 2026 with PyArrow 26.0.1. GitHub's API was not reachable in that environment,
so release and asset numbers, update times and published digests were **not verified** there. The
bytes came through the project's own download code from the preset route.

| File | Rows | Fields | Bytes | SHA-256 |
|---|---:|---:|---:|---|
| `wnba_schedule_2025.parquet` | 312 | 77 | 99,293 | `c7cc5144a0d4bd84ddd22576930e178a47f81d9570802b2b23823e63ad9a333a` |
| `play_by_play_2025.parquet` | 121,342 | 170 | 5,546,167 | `0fc93f8ec39e0b3bde173cd8fed76fdc48aacde52303e867d53543aaecdf7717` |

Schema fingerprints: schedule `f0898e45541a007554511c8103b5d96bd24a7256cd966fcc0c70562ecad87388`,
plays `b3aad637b4e8d72f593730ca4368898f676d4cc43133f8333b76a294d5fe2f31`. An identical digest on
another machine means identical bytes; every count below then holds exactly.

### 4.1 Schedule

- 312 games, all `STATUS_FINAL`, all completed, no missing tip times. `id` equals `game_id` in all rows.
- `season_type` 2: 288 games, of which 286 are `STD`, 1 `ALLSTAR` and 1 `CC` (Commissioner's Cup final).
  `season_type` 3 (playoffs): 24 games (`RD16` 11, `SEMI` 9, `FINAL` 4).
- **Regular-season scope is `season_type == 2` and `type_abbreviation == "STD"`: 286 games**, 5 with
  overtime (one double overtime).
- `game_date_time` is a timezone-aware timestamp in `America/New_York`.
- Period scores (`home_linescores`, `away_linescores`) are NumPy-style strings with newline-separated
  dicts and no commas, for example `[{'value': 21.0, 'displayValue': '21', 'period': 1}\n {...}]`.
  `gameday.providers.archive.parse_linescores` parses exactly that shape (or strict JSON) without
  `eval`: 312/312 parsed, sums equal the final totals in 312/312, and the period count equals
  `status_period` in 312/312.

### 4.2 Plays

Key columns, all non-null unless stated: `game_id` int32, `id` int64, `game_play_number` int32,
`sequence_number` int32, `order_index` int64, `period_number` int32, `clock_display_value` string,
`type_text` string, `scoring_play` bool, `score_value` int32, `team_id` int32 (2.0% null),
`home_team_id`, `away_team_id`, `season`, `season_type`, `athlete_id_1` (9.1% null), `wallclock`.

| Check | Result |
|---|---|
| Duplicate (game, play id) or (game, `game_play_number`) | 0 |
| `game_play_number` runs 1..n per game | 312/312 |
| Clocks monotone, periods non-decreasing when sorted by `game_play_number` | 312/312 |
| Same, sorted by `order_index` (the file's own order) | 312/312 |
| Same, sorted by `sequence_number` | 44/312 (not a usable order) |
| Scoring rows by value | 1: 8,926 · 2: 13,431 · 3: 5,095; none outside 1–3 |
| Non-scoring rows with a nonzero `score_value` | 0 |
| Scoring rows whose team is neither side | 0 |
| `team_id` null (2,486 rows) | End Period, End Game, Official Timeout and referee reviews, plus 3 jump balls and 6 isolated rows of other types; never on a scoring row |
| End Period rows equal the number of periods | 312/312 |
| End Game rows per game | one in 311 games, two in `401736317` |

**Clock grammar.** `M:SS` from one minute up (105,013 rows), `0:SS.f` from ten seconds
(10,869 rows) and an unpadded `0:S.f` below ten seconds (5,460 rows, for example `0:3.1`). Every
clock parses; none exceeds its period length.

**Order.** The file is stored in `order_index` order, which the publisher rebuilt mostly from
WNBA Stats action numbers (`order_source`: `v3_placement` 120,544 rows, `espn_array` 798).
`game_play_number` and `order_index` disagree inside 545 of 16,238 same-clock groups across 242
games. They disagree on the scoring sequence in three games: `401736119` and `401736283` (same
team; the rebuilt order puts an and-one shot before its foul and free throw) and `401736262`, where
opposite teams' free throws at Q2 1:42 swap order.

**Same-clock scoring.** 27 same-clock groups in 26 games contain scoring by both teams. Both
orders agree on 26 of them; `401736262` is the only regular-season game where they do not.

**Event text.** One `type_text` value contains a newline: `Bad Pass\nTurnover`.

### 4.3 Reconciliation (same publisher)

All 312 games join one-to-one with no orphans. Summed `score_value` by side equals both final
totals in 312/312 games and every period increment in 312/312; the 286 regular-season games are all
exact. Because plays and schedule come from the same publisher, this verifies the mapping, not the
absence of missing plays.

### 4.4 Independent probes

- The published wehoop six-row example for game `401820329` (a 2025 playoff game, so out of scope)
  matches the file: jump ball at Q1 10:00, first two-point score at 9:21.
- Game `401736326`: the clock, side and value of the first score match an earlier note taken from the
  official game book.

### 4.5 Columns present but never read

The adapter reads only an allowlisted projection. These ESPN columns exist and are excluded on
purpose. The independent check alone reads the running score, after the replay is finished:

| Group | Columns |
|---|---|
| Betting | `game_spread`, `home_favorite`, `game_spread_available`, `home_team_spread` |
| Rebuilt or final-informed scores | `home_score`, `away_score`, `score_source` (`rebuilt` in every row) |
| Repair hints | `order_repair` |
| Look-ahead timing | `lead_qtr`, `lead_half`, `end_quarter_seconds_remaining`, `end_half_seconds_remaining`, `end_game_seconds_remaining` |
| Retrospective possession and context | `possession_number`, `offense_team_id`, `chance_number`, `possession_start_type`, `seconds_into_possession`, `is_garbage_time`, `is_clutch`, `is_transition`, `is_ato`, `is_second_chance_possession`, `is_second_chance_play`, `sc_play_pts`, `two_for_one`, `is_foul_to_give` |
| Narrative and coordinates | `text`, `short_description`, `coordinate_x`, `coordinate_y`, `coordinate_x_raw`, `coordinate_y_raw` |

Player names and identifiers are also left out of public P0 payloads.

## 5. Seven seasons

All files were read on 23 December 2026. An identical digest means identical bytes, and the counts
below then hold exactly.

| Season | Schedule rows | Play rows | Schedule SHA-256 | Plays SHA-256 |
|---|---:|---:|---|---|
| 2019 | 221 | 84,517 | `2adb62a0796feb8939f4a715673679ff05fa45d2efd5f2ee98fa6901757df59f` | `2a0da906be81c323b82ae4df6811485a2d7306cfa8ade35655b808d7e2c1336a` |
| 2020 | 147 | 56,361 | `5ffc732ba9b3f482fb8372f490d0aee99d2a5cd24240649378b842d0d5560076` | `ad02f691e26f52eff6f5f15cf8008c16ac4f0e6a90017f9b42036826aba39214` |
| 2021 | 211 | 80,485 | `9a146bcdc8d89853bc5463ab32a2eaf8b033f61859fa0e3e446eecd65f9693d1` | `57e0f431cecccb36209d6cbfe463e2fdfecd88452d8c73fe573d26df4d33d5ea` |
| 2022 | 241 | 93,166 | `dd9784fa1eff3278a1fa5814369d79799c413c4d2a14a0e6a8625166ce075fb1` | `f1ee4ee837f1234a12ac7a4cc64a2aeacbd72935660d93d8e080d660fd229700` |
| 2023 | 263 | 102,191 | `1f8cae8268afe4bfecbb4295ff08110026887778b7d4a0a65945aa5513b036a5` | `d5b18218b1beb94d8a70f141b44edb8e5e6f9967f18220f12ddeda866b7da049` |
| 2024 | 264 | 101,501 | `4c4b8f8dc4290996f5fee5786855018a9f4cf07c5c9ac32bc34644f26835cef6` | `ae67a8613ac9054581ee6e62c93c9fea11dba8f44ca8aaec757e9c6f347ba246` |
| 2025 | 312 | 121,342 | `c7cc5144a0d4bd84ddd22576930e178a47f81d9570802b2b23823e63ad9a333a` | `0fc93f8ec39e0b3bde173cd8fed76fdc48aacde52303e867d53543aaecdf7717` |

What differs between seasons, and what the adapter does about it:

| Finding | Rule |
|---|---|
| 2019 publishes made free throws with a value of 0 (5,983 rows) | They count as 1 point. Each use is counted, and the game must still match every period score |
| Period scores come in four text shapes | Four strict parsers, no `eval`. Anything else rejects the game's reference |
| The regular games of 2020 share one venue, but the flag does not say neutral | A season whose regular games all share one venue is neutral |
| Schedule times are Eastern and time-zone aware | Converted to UTC. A game without a reliable time is not used |
| `order_index` places an and-one basket before its free throw in every case; `game_play_number` puts the free throw first 17 times | `order_index` is the canonical order, the other is evidence |
| Up to a few rows follow End Period in the file; none of them scores | They are moved in front of the period end and counted |

## 6. Admission

A game is replayed only if all of this holds:

1. It is a completed regular-season game (`season_type == 2`, `type_abbreviation == "STD"`).
2. Every play has a known type, a valid clock and a team where one is needed.
3. Order is contiguous, clocks never run backwards and every period is closed.
4. Points by team match the schedule in every period and at the final, and the final is not level.
5. The two published orders agree about which team scored first at one clock.

When any point is in doubt, the whole game is excluded, not only the uncertain moment.

### Exclusions

| Season | Regular games scheduled | Admitted | No plays | Totals differ | Order unclear | Period count differs | Postponed |
|---|---:|---:|---:|---:|---:|---:|---:|
| 2019 | 204 | 200 | 2 | 2 | | | |
| 2020 | 132 | 129 | 1 | | 1 | 1 | |
| 2021 | 192 | 192 | | | | | |
| 2022 | 216 | 214 | | 1 | 1 | | |
| 2023 | 241 | 239 | | | 1 | | 1 |
| 2024 | 240 | 239 | | 1 | | | |
| 2025 | 286 | 285 | | | 1 | | |
| All | 1,511 | 1,498 | 3 | 4 | 4 | 1 | 1 |

Playoffs, All-Star games and Commissioner's Cup finals are out of scope and are not counted here.
Excluded games still count as earlier results in another game's pregame record, because their finals
come from the schedule.

## 7. What enters a snapshot

Game id, league, season, tip time, team names, neutral flag, and for each event its order, period,
clock, kind, side and points. Pregame records are stored as totals. Player ids, play descriptions,
coordinates, wall-clock times, betting columns, the publisher's running score and all look-ahead
columns stay out. A public export also replaces the source's play numbers with neutral keys.
