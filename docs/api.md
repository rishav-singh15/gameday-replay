# HTTP API

A small read-only API that reproduces any moment of a recorded game. The dashboard and the API
call the same Python service, so the same snapshot and cursor always give the same answer. The
dashboard does not need the API to run.

## Start it

```bash
uv run --frozen --extra api python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

- Health check: <http://127.0.0.1:8000/v1/health>
- Interactive documentation: <http://127.0.0.1:8000/docs> (its page assets load from a CDN)
- Contract for tools, available offline: [openapi.json](openapi.json)

## Two ideas

- **Snapshot `v`** names one immutable database. Every call except health and games must say which
  snapshot it expects. If the server has moved on, the answer is `409 SNAPSHOT_CHANGED`, never a
  silent mix of two versions.
- **Cursor `at`** is how many events have been revealed. `0` is before tip. A response never
  depends on an event after the cursor, and no message says how long a game is.

There is nothing to log in to and nothing to send. Clients keep their own cursor and answers.
Anyone can ask for a later cursor, so this is a way to reproduce decisions, not a fair contest.

## Endpoints

All paths start with `/v1` and answer `GET` only.

| Path | Query | Returns |
|---|---|---|
| `/health` | none | Active snapshot, rules version and mode, after reading the database once |
| `/games` | `offset` 0 or more (0), `limit` 1–25 (10) | Approved games, most evenly matched before tip first |
| `/games/{g}/preview` | `v` | Recent form and earlier meetings, from games finished before the cutoff |
| `/games/{g}/state` | `v`, `at` | Score, clock and the latest scoring signal |
| `/games/{g}/events` | `v`, `at`, `after` (0), `limit` 1–100 (25) | Events after `after`, up to and including `at` |
| `/games/{g}/picks` | `v`, `at` | Every question so far with its status and evidence |
| `/games/{g}/report` | `v`, `at` | The recap. Only when `at` is the verified final |

Numbers are plain decimal digits. `+18`, `018`, `18.0`, a repeated parameter or an unknown
parameter is refused with `422`, so a mistake cannot be read as something else.

## Examples

These are fictional games. The responses below are checked against the running code by
`tests/test_api.py`.

### Health

`GET /v1/health`

```json
{"status":"ok","snapshot":"demo1","rules":"r1","mode":"synthetic"}
```

### Games

`GET /v1/games?limit=1`

```json
{"snapshot":"demo1","items":[{"id":"syn-1","league":"DEMO","season":2025,"tip_utc":"2025-07-12T20:00:00Z","home":"Harbor","away":"Ridge"}],"next_offset":1}
```

`next_offset` is null on the last page.

### Preview

`GET /v1/games/syn-1/preview?v=demo1`

```json
{"snapshot":"demo1","game_id":"syn-1","cutoff_utc":"2025-07-12T20:00:00Z","home":{"n":5,"wins":3,"ppg":79.0,"allowed":76.2},"away":{"n":5,"wins":2,"ppg":77.0,"allowed":78.0},"meetings":0,"story":"Harbor averaged 79.0 points in five earlier games.","facts":["form-h"]}
```

`ppg` and `allowed` are null when a team has fewer than three earlier games.

### State

`GET /v1/games/syn-1/state?v=demo1&at=18`

```json
{"snapshot":"demo1","game_id":"syn-1","cursor":18,"period":1,"left_ms":360000,"h":10,"a":8,"phase":"GAME","signal":{"delta120":6,"run":6,"lead_changed":true,"excitement":71,"reason":"Six unanswered points and a new lead","evidence":[14,16,18]}}
```

`run` and `delta120` are positive for the home team. `signal` is null before the first event.

### Events

`GET /v1/games/syn-1/events?v=demo1&at=18&after=17`

```json
{"snapshot":"demo1","game_id":"syn-1","cursor":18,"items":[{"seq":18,"period":1,"left_ms":360000,"kind":"SCORE","side":"H","points":2}],"next_after":null}
```

If more events exist up to `at`, `next_after` is the last returned `seq`. Pass it as `after`.

### Picks

`GET /v1/games/syn-1/picks?v=demo1&at=21`

```json
{"snapshot":"demo1","game_id":"syn-1","cursor":21,"items":[{"id":"demo1.syn-1.r1.win.0","type":"WIN","question":"Who wins, including overtime?","options":["H","A"],"opened":0,"period":1,"left_ms":600000,"trigger":[],"locked":0,"status":"LOCKED","settled":null,"outcome":null,"reason":null,"evidence":[]},{"id":"demo1.syn-1.r1.next.18","type":"NEXT","question":"Who scores the next point before this period ends?","options":["H","A","N"],"opened":18,"period":1,"left_ms":360000,"trigger":[14,16,18],"locked":18,"status":"SETTLED","settled":21,"outcome":"A","reason":"FIRST_SCORE","evidence":[18,21]}]}
```

Options are `H` for home, `A` for away and `N` for neither. A question is `OPEN` only at the exact
event that raised it. At later cursors it is `LOCKED`, then `SETTLED` or `VOID`. The API never
returns anybody's personal answer.

### Report

`GET /v1/games/syn-1/report?v=demo1&at=410`

```json
{"snapshot":"demo1","game_id":"syn-1","cursor":410,"h":78,"a":74,"periods":[[20,18],[19,20],[21,17],[18,19]],"changes":7,"longest_run":{"side":"H","points":8,"from_seq":214,"to_seq":226},"highlights":[18,226,390],"recap":"Harbor finished ahead 78–74. Harbor scored eight unanswered points.","facts":[214,226,409,410]}
```

## Walk through a game

Advance one event at a time, stop at an open question, record your answer, then continue. The
answer is stored before the next event is requested.

```python
import json
import random
from urllib.parse import urlencode
from urllib.request import urlopen

API = "http://127.0.0.1:8000/v1"


def get(path, **query):
    with urlopen(f"{API}{path}?{urlencode(query)}") as response:
        return json.load(response)


catalog = get("/games", limit=1)
snapshot, game = catalog["snapshot"], catalog["items"][0]
answers = {}
at = 0
while True:
    state = get(f"/games/{game['id']}/state", v=snapshot, at=at)
    if state["phase"] == "FINAL":
        break
    for pick in get(f"/games/{game['id']}/picks", v=snapshot, at=at)["items"]:
        if pick["status"] == "OPEN":
            answers[pick["id"]] = random.choice(pick["options"])
    at += 1

for pick in get(f"/games/{game['id']}/picks", v=snapshot, at=at)["items"]:
    result = "correct" if answers[pick["id"]] == pick["outcome"] else "not this time"
    print(pick["question"], answers[pick["id"]], "->", pick["outcome"], result, pick["evidence"])
print(get(f"/games/{game['id']}/report", v=snapshot, at=at)["recap"])
```

For large offline studies call the `gameday` package directly instead of paging over HTTP.

## Errors

Every error from the application has the same shape:

```json
{"error":{"code":"REPORT_LOCKED","message":"Continue the replay to see the report.","request_id":"req-82"}}
```

| Status | Code | What to do |
|---:|---|---|
| 404 | `GAME_NOT_FOUND`, `NOT_FOUND` | Take ids from `/v1/games` and paths from this page |
| 405 | `METHOD_NOT_ALLOWED` | Use `GET` |
| 409 | `SNAPSHOT_CHANGED` | Drop the cursor and read `/v1/games` again |
| 409 | `REPORT_LOCKED` | Continue to the final event first |
| 422 | `INVALID_REQUEST` | The message names the parameter and its limit |
| 422 | `CURSOR_OUT_OF_RANGE` | That event does not exist in this recording |
| 429 | `RATE_LIMITED` | Wait for the number of seconds in `Retry-After` |
| 503 | `UNAVAILABLE` | Try again later, or run the API locally |
| 500 | `INTERNAL` | Report it with the `request_id` |

A web server or host in front of the application can send its own error pages, for example when
it is starting or refuses extra connections.

## Limits and headers

- Reads are bounded: 25 games, 100 events and one game's prefix per call.
- When a host sets `PORT`, the whole process accepts 10 requests a second with bursts of 20. The
  health check is not counted. No caller is identified or remembered.
- Every response carries `Cache-Control: no-store` and `X-GameDay-Mode`. A historical build also
  sends a `Link` header with the data source and its licence.
- Cross-origin browser calls are off. There are no cookies, accounts or keys.
- A change that breaks a client gets a new prefix, `/v2`. This page describes version 1.
