# Decision record

Sanitized chronology of design decisions. Each entry states the choice, the evidence, the cost and
when to revisit it. Status: **accepted**, **proposed** or **open**. Private context and personal
details are kept elsewhere.

## Baseline architecture

| ADR | Choice and reason | Cost and revisit condition |
|---|---|---|
| 01 | One modular Python repository. Both front ends import `gameday.service`. | Two processes can hold different snapshots. Return version IDs and fail parity checks on mismatch. |
| 02 | Offline validated SQLite with short-lived read-only connections. | Corrections need a rebuild. Move to transactional storage only with shared writes. |
| 03 | Pure ordered reducer plus a session overlay. The stateless API recomputes prefixes. | Linear work, bounded by small games. Add verified checkpoints only if timings justify them. |
| 04 | Exclude retrospective fields by projection. Keep independent audit data offline. | Original feed arrival times and revisions cannot be reconstructed. Label it a replay. |
| 05 | Deterministic templates and fixed points. Optional offline ML. | Less copy variety; gains traceability and no API bill. |
| 06 | The dashboard stands alone on Community Cloud. Local FastAPI is always runnable. | Two URLs only if a separate API is deployed. |

## Delivery decisions

### D-001 · 2026-12-22 · accepted · Four delivery batches

Work is delivered in four batches instead of thirteen phases. Every gate and test of the plan still
applies inside a batch.

| Batch | Plan phases | Scope |
|---|---|---|
| 1 | 0, 1, 2 | Environment, foundation, locked acquisition, inspection, rights gate |
| 2 | 3, engine half of 4, signals from 6 | Normalisation, audit, SQLite store, replay reducer and service, momentum and excitement signals |
| 3 | UI half of 4, 5, rest of 6, 7 | Streamlit dashboard, picks and settlement, preview, reports, content studio, FastAPI |
| 4 | 8, 9, 10, 11, 12 | Independent validation, release, presentation, hardening, optional probability study |

Alternative: one session per phase. Rejected by the owner to reduce hand-offs; the cost is larger
review units, mitigated by per-file manifests and checksums.

### D-002 · 2026-12-22 · accepted · Checkout folder and private files

The local folder `GameDay` is the root of the Git repository. Plans and working notes live in a
sibling folder outside it, and `.gitignore` excludes them in case they are copied in. The GitHub
repository name is decided at the first push (open item O-003).

### D-003 · 2026-12-22 · accepted · Dependency pins resolved unchanged

The planned pins resolved with uv 0.14.0 into a universal lock of 56 packages. The
installed Streamlit 1.69.0 declares `pyarrow!=25.0.0,<27,>=12.0.0`, which confirms the PyArrow
26.0.1 pin. `uv pip check` passes. Revisit when upgrading Streamlit.

### D-004 · 2026-12-22 · accepted · Rights gate as a private record

Each use of each provider's data has a private record in `data/private/rights.json` with status
(unknown, allowed, prohibited), season scope, basis, reviewer, review date and optional expiry.
`fetch` and `inspect` require `research = allowed` for the season. Alternative: a per-run flag.
Rejected because it leaves no durable record and is easy to pass by habit.

### D-005 · 2026-12-22 · accepted · Explicit redirect handling

The HTTP client follows redirects itself and validates every hop: HTTPS only, standard port, no
embedded credentials, host in a fixed GitHub allowlist. The urllib opener has no plain-HTTP, FTP,
file or data handlers. TLS uses `SSL_CERT_FILE`/`SSL_CERT_DIR` when set, otherwise certifi's bundle.
Alternative: urllib's default redirect handler, rejected because it cannot validate each hop.

### D-006 · 2026-12-22 · accepted · Content-addressed cache and locked modes

Files live read-only at `raw/{sha256}/{filename}`. The lock never stores an expiring redirect URL.
`--locked` keeps the last good bytes when upstream changes; `--record-lock --accept-change`
replaces an entry after review and appends the old one to a history file.

### D-007 · 2026-12-22 · accepted · Regular-season scope

Scope is `season_type == 2` and `type_abbreviation == "STD"`. Evidence: the 2025 ESPN schedule
puts the All-Star game and the Commissioner's Cup final under `season_type` 2 (286 of 288 games are
`STD`). Revisit per season.

### D-008 · 2026-12-22 · accepted · Period-score parsing without eval

Schedule linescores are NumPy-style strings. A strict per-item regular expression plus a strict
JSON path parse them; anything else is rejected. Revisit if a release changes serialisation.

### D-009 · 2026-12-22 · accepted · Clock grammar

Accepted forms: `M:SS`, `M:SS.f` (one to three fraction digits) and the unpadded `0:S.f` observed
below ten seconds. Arithmetic is decimal into integer milliseconds.

### D-010 · 2026-12-22 · accepted · CI pins

`actions/checkout` v7.0.1 (`3d3c42e5aac5ba805825da76410c181273ba90b1`) and `astral-sh/setup-uv`
v10.4.2 (`36300bab3f61b84e19f32b6bd26b7897f3c7e951`), both lightweight tags resolved to commits and
their `action.yml` inputs checked. uv 0.14.0 in CI. Read-only token, no secrets, 15-minute timeout.

### D-011 · 2026-12-23 · accepted · `order_index` is the canonical order

Closes O-001. Over seven seasons both published orders are contiguous in every game. The rebuilt
`order_index` always places an and-one basket before its free throw, while `game_play_number` puts
the free throw first in 17 cases. The first plan had proposed `game_play_number`. The unused order
stays as evidence: if the two disagree about which team scored first at one clock, the game is
excluded. That removed four games.

### D-012 · 2026-12-23 · accepted · Doubt excludes the whole game

Closes O-002. The alternative, voiding only the questions near an unclear play, would show a score
that might be wrong. 13 of 1,511 regular-season games are lost.

### D-013 · 2026-12-23 · accepted · Two repairs of the source, both counted

Made free throws of 2019 have the value 0 and count as 1. A season whose regular games all share one
venue is neutral. Both rules are visible in the audit log, and a repaired game must still match every
period score. The separate running score confirms the free-throw rule in all 200 admitted games.

### D-014 · 2026-12-23 · accepted · Public JSON is built in the service

The service returns the exact documents of API version 1. The developer view shows them and the API
validates and sends them, so the two cannot drift apart. The API refuses a document with an unknown
field instead of publishing it.

### D-015 · 2026-12-23 · accepted · Private snapshots need a command-line argument

`serve-local` starts the dashboard with an argument that a visitor cannot supply, only on the
loopback address, and only with a recorded permission. Settings and web requests can never name a
file.

### D-016 · 2026-12-23 · accepted · Chart colours differ from button colours

The mint and gold of the interface are too light for chart marks. The chart uses darker steps of the
same hues (`#24B391`, `#C98A2B`), checked for lightness, contrast and colour-vision separation. Team
names are always written next to them.

### D-017 · 2026-12-23 · accepted · A timer call may arrive 0.1 s early

A browser timer fires a few milliseconds early about half of the time. The first version ignored such
calls, and the replay ran at half speed. The due check now accepts a call from 0.4 s after the last
one. A long gap still advances one batch only.

### D-018 · 2026-12-23 · accepted · Dependencies changed from the first plan

- `httpx2` 2.18.1 replaces `httpx` 0.29.0 for tests. Starlette 1.11 deprecates the old package and
  supports it only below 0.29.
- `tzdata` 2026.6 is a direct dependency. Eastern dates are part of the pregame rule, and a minimal
  Linux image may have no time zone files. A container test failed that way.
- The minimum uv version was removed from `pyproject.toml`, because a host may bring an older one.

### D-019 · 2026-12-23 · accepted · Independent scan over the running score

The second computation reads the publisher's running score instead of the scoring columns that the
adapter uses. It therefore checks side, value and order by another route. A scan over the same
columns would repeat the adapter's assumptions.

### D-020 · 2026-12-23 · accepted · The study is retrospective, and no model is used

The season meant for the final test was inspected while the software was built, so the result is
labelled retrospective and 2026 is reserved. The selected model missed one of the conditions that
were set in advance, so the application shows no probability. See the [model card](model-card.md).

### D-021 · 2026-12-23 · accepted · The API limits requests only when hosted

The limit turns on when the host sets `PORT`. The health check is not counted, because a host would
otherwise restart a busy process.

### D-022 · 2026-12-23 · accepted · The remaining batches were delivered together

Batches 2 to 4 were built and checked in one go at the owner's request. Every phase gate still
applied.

## Open items

### O-003 · open · Repository name and visibility

Local folder `GameDay`. The plan proposes `gameday-replay` on GitHub. The owner decides at the first
push.

### O-004 · open · Public display rights

Display, downloadable text, video, screenshots, API and redistribution of historical games are
unknown. Public material stays fictional until a recorded basis exists.

### O-005 · open · Licence

The owner has not chosen a licence for the code. The plan suggests MIT. Third-party material keeps
its own terms either way.

### O-006 · open · When a question is asked

With one contextual question per game, all 1,498 private games asked it in the first quarter. A rules
version that holds one question for a close fourth quarter would need its own evaluation
([validation](validation.md#what-the-questions-look-like)).
