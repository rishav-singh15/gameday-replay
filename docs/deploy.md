# Deploy and operate

The dashboard is the product and needs one free host. The HTTP API is optional and always runs
locally. Hosting facts below were read on 22–23 December 2026 and can change.

## Before a release

```bash
uv sync --frozen --all-extras
uv run --frozen --all-extras python -m gameday.cli fixture --output data/demo.sqlite
uv run --frozen --all-extras python -m gameday.cli openapi
uv export --frozen --only-group api-runtime --no-emit-project -o deploy/api-requirements.txt
uv run --frozen --all-extras python -m pytest -q -m "not historical"
uv run --frozen --all-extras python -m gameday.cli verify-release
git status --short
```

`verify-release` exits with 5 if anything that would be published is wrong. It opens the bundle for
every public use, replays each game to a settled final, rebuilds the fictional games from their
source, and checks files, secrets, notices, image metadata, the container requirements and the API
contract. Put private words, one per line, in `data/private/denylist.txt` and it also refuses any
file that contains them.

The fictional bundle is always safe to publish. A historical bundle needs recorded permission for
display, redistribution, API and text export first:

```bash
uv run --frozen --extra api python -m gameday.cli export \
  --snapshot data/private/season.sqlite --allowlist data/private/approved.json \
  --output data/demo.sqlite --snapshot-id demo2
```

The allowlist names up to five games, the hash of the private snapshot, the approved channels, a
reviewer reference and an end date. Set `GAMEDAY_MODE=historical` on the host. After the end date
both processes refuse to open the bundle.

## Dashboard on Streamlit Community Cloud

1. Sign in at <https://share.streamlit.io> with the GitHub account that holds the repository.
2. **Create app**, then choose the option for an app that already exists.
3. Repository: yours. Branch: `main`. Main file path: `app.py`.
4. **Advanced settings**: Python version **3.12**. No secrets are needed.
5. Save and deploy. The first build takes a few minutes. The log is on the right.

The host reads `uv.lock` first, so do not add a `requirements.txt` in the root. `verify-release`
refuses one.

| Fact | Value |
|---|---|
| Price | free, no uptime promise |
| Resources | about 0.7 to 2.7 GB of memory, shared CPU |
| Sleep | after 12 hours without visitors; anybody can wake it with one button |
| Storage | nothing is written; a visitor's session ends with the browser tab |
| Settings | none required; the defaults open the fictional bundle |

**If the build cannot use the lock file,** make a separate branch for deployment that has an
exported file instead of the uv files, and point the app at that branch:

```bash
git switch -c streamlit-requirements
uv export --frozen --no-dev --no-emit-project -o requirements.txt
git rm uv.lock pyproject.toml
git add requirements.txt
git commit -m "build: exported requirements for the host"
```

### Check after every release

- [ ] The page opens in a private window and shows "Synthetic example · no historical result".
- [ ] **Replay a Featured Game** moves the score within a few seconds.
- [ ] The question appears at play 18, waits, and shows its proof after **Continue**.
- [ ] Express reaches 78–74 and the report opens. The recap downloads after the review tick.
- [ ] Two tabs keep separate answers.
- [ ] The page works on a phone.
- [ ] The developer view names the expected version and snapshot `demo1`.
- [ ] After a night without visitors the app wakes up. Note how long it takes.

Open the page yourself before you show it to anyone, and keep the local version ready.

## API

```bash
uv run --frozen --extra api python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

### Container

```bash
docker build -t gameday-api .
docker run --rm -p 8000:8000 -e PORT=8000 gameday-api
curl -fsS http://127.0.0.1:8000/v1/health
```

The image holds the code, hash-checked packages and the public bundle. It runs as user 10001, needs
no writable disk, and `--read-only` works. The build context is an allowlist (`.dockerignore`), so
private files cannot enter it.

The base image is pinned by digest. To move it, read the digest at the top of this output and change
the `FROM` line in a commit of its own:

```bash
docker buildx imagetools inspect python:3.12-slim
```

### Optional: Render

Create a **Web Service** from the repository with the Docker runtime, the free instance type and the
health check path `/v1/health`. Render sets `PORT`, which also turns on the shared limit of 10
requests a second. The free type sleeps after 15 minutes and takes about a minute to wake. The
dashboard never calls this address. If the service asks for a payment method, skip it and keep the
API local.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `GAMEDAY_MODE` | `synthetic` | Must match the bundle. A mismatch shows an error and no game |
| `GAMEDAY_BUNDLE` | `demo` | Preset name. Paths are never accepted |
| `GAMEDAY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `GAMEDAY_MODEL` | `off` | No other value exists, because no model qualified |
| `PORT` | unset | Read by the API. Its presence turns on the shared request limit |

An unknown `GAMEDAY_` variable stops the start, so a typing mistake cannot fall back to a default.

## When something goes wrong

| Sign | Likely cause | Do this |
|---|---|---|
| "The replay data could not be verified" | Bundle and descriptor differ, wrong mode, or an expired approval | Restore both files from the last good commit, or run `fixture` again |
| The build stops at dependencies | Python version or lock support | Check that Python 3.12 is selected, then use the requirements branch above |
| The app is slow for one visitor | Cold start | Wait once. Do not add automatic keep-alive traffic |
| API answers 503 | The bundle disappeared or expired after the start | Restore it. The process recovers by itself |
| API answers 429 | More than 10 requests a second in total | Wait for `Retry-After` |

**Roll back** by reverting the release commit on the deployed branch, together with its bundle and
descriptor. Then repeat the checks above.

**If a permission is withdrawn,** a revert is not enough, because the file stays in the Git history
and in copies. Publish a fictional release first, then remove the affected release and history, and
tell anyone who received a copy.

**If a secret is ever committed,** revoke it first and clean the history afterwards. The project
needs no secrets.

## Privacy

The application sets no cookies of its own and has no accounts or analytics. Answers live in the
memory of one browser session. The API log holds the route pattern, status, duration and a random
request id, without addresses or queries. The host keeps its own access logs.
