# Read-only GameDay API with the public bundle. The dashboard does not need this image.
#
#   docker build -t gameday-api .
#   docker run --rm -p 8000:8000 -e PORT=8000 gameday-api
#
# The base is python:3.12-slim (3.12.16, Debian trixie), pinned to the multi-platform digest that
# Docker Hub listed on 23 December 2026. docs/deploy.md explains how to move it.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GAMEDAY_MODE=synthetic \
    PORT=8000

WORKDIR /srv/gameday

COPY deploy/api-requirements.txt deploy/
RUN python -m pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
        --only-binary=:all: --require-hashes -r deploy/api-requirements.txt \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gameday

# Files stay owned by root, so the service account can read them but not change them.
COPY gameday/ gameday/
COPY api/ api/
COPY data/ data/

USER 10001
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD ["python", "-c", \
    "import os, urllib.request as r; r.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/v1/health', timeout=4)"]

CMD ["sh", "-c", "exec python -m uvicorn api.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --workers 1 --limit-concurrency 8"]
