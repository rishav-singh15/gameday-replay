"""Locked acquisition and profiling of SportsDataverse WNBA release assets.

Invariants:
- Only preset routes are requested: GitHub's release-by-tag metadata endpoint, its asset pages,
  and the matching ``github.com/.../releases/download/{tag}/{name}`` URL. Redirects may only go
  to trusted GitHub hosts over HTTPS. No credentials, cookies or tokens are ever sent.
- One active download at a time, 30 s timeout per blocking operation, two transient retries with
  backoff, ``Retry-After`` honoured, and a rate-limit reset reported rather than waited out.
- Bytes stream to a temporary file under the cache, capped at 128 MiB, and are checked for HTML,
  Parquet framing and readable metadata. They are hashed with SHA-256, compared with any
  published digest and the release size, then promoted by atomic rename to
  ``raw/{sha256}/{filename}``. Downloaded files are data: nothing downloaded is executed.
- The lock records the stable request URL, never an expiring redirect. Locked mode refuses
  silent changes: a changed upstream asset keeps the last good bytes and is reported.
- Acquisition and inspection require a recorded, unexpired research basis for the provider and
  season (``rights.json``). That record is the owner's decision; this module only enforces it.
- Profiling reads projected columns, records findings before any mapping is written and never
  feeds outcome columns to anything but the reconciliation summary.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import BinaryIO, Literal, Protocol

import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from gameday import __version__
from gameday.config import PRIVATE_DIR
from gameday.domain import period_length_ms
from gameday.normalize import classify_clock
from gameday.providers import PROVIDERS, ROLES, FieldProfile, FileProfile, Profile

__all__ = [
    "ATTRIBUTION",
    "LICENSE_URL",
    "PRESETS",
    "USES",
    "ArchiveError",
    "ArchivePaths",
    "AssetInfo",
    "CachedFile",
    "FetchOutcome",
    "HttpClient",
    "IntegrityError",
    "InvalidRequestError",
    "LinescoreError",
    "LockEntry",
    "NotApprovedError",
    "RateLimitedError",
    "RightsRecord",
    "SourceUnavailableError",
    "SystemClock",
    "UrllibTransport",
    "classify_clock",
    "download_asset",
    "fetch_locked",
    "format_period",
    "format_profile",
    "inspect_parquet",
    "parse_linescores",
    "parse_seasons",
    "period_rows",
    "profile_files",
    "profile_season",
    "read_lock",
    "read_rights",
    "record_rights",
    "require_rights",
    "resolve_asset",
    "save_profile",
    "verify_cached",
    "write_lock",
]

# --------------------------------------------------------------------------------------------
# Constants and presets
# --------------------------------------------------------------------------------------------

REPOSITORY = "sportsdataverse/sportsdataverse-data"
API_ROOT = "https://api.github.com"
DOWNLOAD_ROOT = f"https://github.com/{REPOSITORY}/releases/download/"
LICENSE_URL = f"https://github.com/{REPOSITORY}/blob/main/DATA-USE.md"
ATTRIBUTION = "Data: SportsDataverse (sportsdataverse.org), CC BY 4.0"
TRUSTED_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_JSON_BYTES = 8 * 1024 * 1024
TIMEOUT_SECONDS = 30.0
TRANSIENT_RETRIES = 2
BACKOFF_SECONDS = (2.0, 4.0)
MAX_RETRY_AFTER_SECONDS = 120.0
MAX_REDIRECTS = 5
MAX_ASSET_PAGES = 10
CHUNK_BYTES = 1 << 20
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
GITHUB_JSON = "application/vnd.github+json"
OCTET_STREAM = "application/octet-stream"
USER_AGENT = f"gameday-archive/{__version__}"
LOCK_VERSION = 1
RIGHTS_VERSION = 1
TOOL_VERSION = f"gameday {__version__}; pyarrow {pa.__version__}"

USES: tuple[str, ...] = (
    "research",
    "raw_storage",
    "model_training",
    "display",
    "downloadable_text",
    "video",
    "screenshots",
    "api",
    "redistribution",
    "commercial",
)

_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILENAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\.parquet")
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True, slots=True)
class SourcePreset:
    """One release asset family. Seasons follow the publisher's release page inventory."""

    provider: str
    role: str
    tag: str
    pattern: str
    first_season: int
    last_season: int

    def filename(self, season: int) -> str:
        return self.pattern.format(season=season)

    def url(self, season: int) -> str:
        return f"{DOWNLOAD_ROOT}{self.tag}/{self.filename(season)}"


PRESETS: Mapping[tuple[str, str], SourcePreset] = {
    ("espn", "plays"): SourcePreset(
        "espn", "plays", "espn_wnba_pbp", "play_by_play_{season}.parquet", 2002, 2026
    ),
    ("espn", "schedule"): SourcePreset(
        "espn", "schedule", "espn_wnba_schedules", "wnba_schedule_{season}.parquet", 2002, 2026
    ),
    ("stats", "plays"): SourcePreset(
        "stats", "plays", "wnba_stats_pbp", "wnba_play_by_play_{season}.parquet", 1997, 2026
    ),
    ("stats", "schedule"): SourcePreset(
        "stats", "schedule", "wnba_stats_schedules", "wnba_schedule_{season}.parquet", 1997, 2026
    ),
}

# --------------------------------------------------------------------------------------------
# Errors. Each carries the command-line exit code it maps to.
# --------------------------------------------------------------------------------------------


class ArchiveError(Exception):
    """Base class. Exit code 4 (integrity failure) unless a subclass says otherwise."""

    exit_code = 4


class InvalidRequestError(ArchiveError):
    """The caller asked for something outside the supported inputs."""

    exit_code = 2


class SourceUnavailableError(ArchiveError):
    """A source, file or permission needed for the request is not available."""

    exit_code = 3


class NotApprovedError(SourceUnavailableError):
    """No recorded basis permits this use of this provider's data."""


class RateLimitedError(SourceUnavailableError):
    """The server asked us to wait longer than this tool is willing to sleep."""


class TransientNetworkError(SourceUnavailableError):
    """A connection or read failed in a way that may succeed on retry."""


class IntegrityError(ArchiveError):
    """Bytes, metadata or schema differ from what was verified or expected."""


def check_source(provider: str, season: int) -> None:
    """Reject unknown providers and seasons outside the publisher's inventory."""
    if provider not in PROVIDERS:
        raise InvalidRequestError(f"unknown provider {provider!r}; choose one of {PROVIDERS}")
    preset = PRESETS[(provider, "plays")]
    if isinstance(season, bool) or not isinstance(season, int):
        raise InvalidRequestError("season must be an integer year")
    if not preset.first_season <= season <= preset.last_season:
        raise InvalidRequestError(
            f"{provider} releases cover {preset.first_season}-{preset.last_season}, not {season}"
        )


# --------------------------------------------------------------------------------------------
# Clock
# --------------------------------------------------------------------------------------------


class Clock(Protocol):
    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Real UTC wall clock and blocking sleep."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------------


@dataclass
class Response:
    """An HTTP response whose body the caller must close."""

    status: int
    headers: Mapping[str, str]
    body: BinaryIO
    url: str

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.body.close()

    def read_limited(self, limit: int) -> bytes:
        data = self.body.read(limit + 1)
        if len(data) > limit:
            raise IntegrityError(f"response from {_host(self.url)} exceeds {limit} bytes")
        return data


class Transport(Protocol):
    """Performs exactly one GET without following redirects."""

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> Response: ...


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Surface redirects to :class:`HttpClient`, which validates every hop itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _ssl_context() -> ssl.SSLContext:
    """Verified TLS. Honour SSL_CERT_FILE/SSL_CERT_DIR, else prefer certifi's bundle if present."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context()
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def _lower_headers(headers: object) -> dict[str, str]:
    items = headers.items() if hasattr(headers, "items") else []
    return {str(key).lower(): str(value) for key, value in items}


class UrllibTransport:
    """Standard-library HTTPS transport: proxies from the environment, no other schemes."""

    def __init__(self) -> None:
        opener = urllib.request.OpenerDirector()
        for handler in (
            urllib.request.ProxyHandler(),
            urllib.request.UnknownHandler(),
            urllib.request.HTTPSHandler(context=_ssl_context()),
            urllib.request.HTTPDefaultErrorHandler(),
            _RefuseRedirects(),
            urllib.request.HTTPErrorProcessor(),
        ):
            opener.add_handler(handler)
        self._opener = opener

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> Response:
        _require_trusted(url)
        request = urllib.request.Request(url, headers=dict(headers), method="GET")  # noqa: S310
        try:
            raw = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return Response(exc.code, _lower_headers(exc.headers), exc, url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TransientNetworkError(
                f"network error contacting {_host(url)}: {type(reason).__name__}: {reason}"
            ) from None
        return Response(raw.status, _lower_headers(raw.headers), raw, url)


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or "?"


def _require_trusted(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise IntegrityError(f"refusing non-HTTPS URL for host {parts.hostname or '?'}")
    if parts.username or parts.password:
        raise IntegrityError("refusing URL with embedded credentials")
    if (parts.hostname or "").lower() not in TRUSTED_HOSTS:
        raise IntegrityError(f"refusing untrusted host {parts.hostname or '?'}")
    if parts.port not in (None, 443):
        raise IntegrityError("refusing non-standard port")


def _request_headers(accept: str) -> dict[str, str]:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    if accept == GITHUB_JSON:
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    return headers


def _retry_after_seconds(headers: Mapping[str, str], now: datetime) -> float | None:
    value = headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - now).total_seconds())


def _rate_limit_reset(headers: Mapping[str, str]) -> str:
    reset = headers.get("x-ratelimit-reset", "")
    if reset.isdigit():
        return _utc_text(datetime.fromtimestamp(int(reset), tz=UTC))
    return "an unknown time"


class HttpClient:
    """GET with redirect validation, bounded transient retries and rate-limit handling."""

    def __init__(
        self,
        transport: Transport | None = None,
        clock: Clock | None = None,
        *,
        timeout: float = TIMEOUT_SECONDS,
        retries: int = TRANSIENT_RETRIES,
    ) -> None:
        self.transport = transport if transport is not None else UrllibTransport()
        self.clock = clock if clock is not None else SystemClock()
        self.timeout = timeout
        self.retries = retries

    def backoff(self, attempt: int) -> float:
        return BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]

    def get(self, url: str, accept: str) -> Response:
        """Return a 200 response (caller closes) or raise a classified :class:`ArchiveError`."""
        attempt = 0
        while True:
            try:
                response = self._follow(url, accept)
            except TransientNetworkError as exc:
                if attempt >= self.retries:
                    raise SourceUnavailableError(
                        f"{exc} (gave up after {attempt + 1} attempts)"
                    ) from None
                self.clock.sleep(self.backoff(attempt))
                attempt += 1
                continue

            if response.status == 200:
                return response
            status, headers = response.status, response.headers
            response.close()

            if status in (403, 429) and headers.get("x-ratelimit-remaining") == "0":
                raise RateLimitedError(
                    f"GitHub's request limit is used up; it resets at {_rate_limit_reset(headers)}."
                    " Wait until then and run the same command again."
                )
            if status in RETRYABLE_STATUS:
                if attempt >= self.retries:
                    raise SourceUnavailableError(
                        f"HTTP {status} from {_host(url)} after {attempt + 1} attempts"
                    )
                delay = _retry_after_seconds(headers, self.clock.now())
                if delay is None:
                    delay = self.backoff(attempt)
                if delay > MAX_RETRY_AFTER_SECONDS:
                    raise RateLimitedError(
                        f"{_host(url)} asked to wait {delay:.0f} s; run the command again later"
                    )
                self.clock.sleep(delay)
                attempt += 1
                continue
            if status == 404:
                raise SourceUnavailableError(f"not found at {_host(url)}: {_display_path(url)}")
            raise SourceUnavailableError(f"HTTP {status} from {_host(url)}: {_display_path(url)}")

    def _follow(self, url: str, accept: str) -> Response:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            _require_trusted(current)
            response = self.transport.get(current, _request_headers(accept), self.timeout)
            if response.status not in REDIRECT_STATUS:
                return response
            location = response.headers.get("location", "")
            response.close()
            if not location:
                raise IntegrityError(f"redirect from {_host(current)} without a Location header")
            current = urllib.parse.urljoin(current, location)
        raise IntegrityError(f"more than {MAX_REDIRECTS} redirects")


def _display_path(url: str) -> str:
    """Path only; signed redirect query strings are never printed."""
    return urllib.parse.urlsplit(url).path


def _get_json(client: HttpClient, url: str) -> object:
    response = client.get(url, GITHUB_JSON)
    try:
        content_type = response.headers.get("content-type", "").lower()
        if "json" not in content_type:
            raise IntegrityError(f"expected JSON from {_host(url)}, got {content_type or 'none'}")
        data = response.read_limited(MAX_JSON_BYTES)
    finally:
        response.close()
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise IntegrityError(f"invalid JSON from {_host(url)}") from None


# --------------------------------------------------------------------------------------------
# Release metadata
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AssetInfo:
    """Metadata GitHub reports for one release asset."""

    provider: str
    role: str
    season: int
    tag: str
    release_id: int
    asset_id: int
    name: str
    size: int
    updated_at: str
    download_url: str
    published_sha256: str | None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _asset_from_payload(
    preset: SourcePreset, season: int, release_id: int, payload: Mapping[str, object]
) -> AssetInfo:
    asset_id, size = payload.get("id"), payload.get("size")
    updated, url = payload.get("updated_at"), payload.get("browser_download_url")
    if not _is_int(asset_id) or asset_id <= 0 or not _is_int(size) or size < 0:  # type: ignore[operator]
        raise IntegrityError("release asset has an invalid id or size")
    if not isinstance(updated, str) or not updated:
        raise IntegrityError("release asset has no update time")
    if url != preset.url(season):
        raise IntegrityError("release asset download route differs from the preset route")
    state = payload.get("state")
    if state is not None and state != "uploaded":
        raise SourceUnavailableError(f"release asset is not ready (state {state!r})")
    published: str | None = None
    digest = payload.get("digest")
    if digest is not None:
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            raise IntegrityError("release asset digest is not a SHA-256 digest")
        published = digest.removeprefix("sha256:").lower()
        if not _SHA256.fullmatch(published):
            raise IntegrityError("release asset digest is malformed")
    return AssetInfo(
        provider=preset.provider,
        role=preset.role,
        season=season,
        tag=preset.tag,
        release_id=release_id,
        asset_id=asset_id,  # type: ignore[arg-type]
        name=preset.filename(season),
        size=size,  # type: ignore[arg-type]
        updated_at=updated,
        download_url=url,
        published_sha256=published,
    )


def resolve_asset(client: HttpClient, provider: str, role: str, season: int) -> AssetInfo:
    """Find the exact asset name in the preset release, paging through assets if needed."""
    check_source(provider, season)
    if role not in ROLES:
        raise InvalidRequestError(f"unknown role {role!r}")
    preset = PRESETS[(provider, role)]
    name = preset.filename(season)
    tag = urllib.parse.quote(preset.tag, safe="")
    release = _get_json(client, f"{API_ROOT}/repos/{REPOSITORY}/releases/tags/{tag}")
    if not isinstance(release, dict) or not _is_int(release.get("id")):
        raise IntegrityError("unexpected release payload from GitHub")
    if release.get("tag_name", preset.tag) != preset.tag:
        raise IntegrityError("GitHub returned a release for a different tag")
    release_id: int = release["id"]

    def matching(items: object) -> list[Mapping[str, object]]:
        if not isinstance(items, list):
            raise IntegrityError("unexpected asset list from GitHub")
        return [item for item in items if isinstance(item, dict) and item.get("name") == name]

    matches = matching(release.get("assets") or [])
    page = 1
    while not matches and page <= MAX_ASSET_PAGES:
        items = _get_json(
            client,
            f"{API_ROOT}/repos/{REPOSITORY}/releases/{release_id}/assets?per_page=100&page={page}",
        )
        if isinstance(items, list) and not items:
            break
        matches = matching(items)
        page += 1
    if not matches:
        raise SourceUnavailableError(f"asset {name} is not in release {preset.tag}")
    if len(matches) > 1:
        raise IntegrityError(f"release {preset.tag} lists {name} more than once")
    return _asset_from_payload(preset, season, release_id, matches[0])


# --------------------------------------------------------------------------------------------
# Parquet validation and download
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParquetSummary:
    rows: int
    row_groups: int
    schema_fingerprint: str
    fields: tuple[tuple[str, str], ...]


def schema_fingerprint(schema: pa.Schema) -> str:
    """SHA-256 of ordered (name, Arrow type) pairs. Depends on the pinned PyArrow rendering."""
    payload = json.dumps([[f.name, str(f.type)] for f in schema], separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def inspect_parquet(path: Path) -> ParquetSummary:
    """Check Parquet framing and metadata without reading data pages."""
    size = path.stat().st_size
    if size < 12:
        raise IntegrityError(f"{path.name} is too small to be a Parquet file")
    with path.open("rb") as handle:
        head = handle.read(4)
        handle.seek(-8, os.SEEK_END)
        tail = handle.read(8)
    if head != b"PAR1" or tail[4:] != b"PAR1":
        raise IntegrityError(f"{path.name} does not have Parquet framing")
    footer_length = int.from_bytes(tail[:4], "little")
    if not 0 < footer_length <= size - 12:
        raise IntegrityError(f"{path.name} has an impossible Parquet footer length")
    try:
        metadata = pq.read_metadata(path)
        schema = pq.read_schema(path)
    except (pa.ArrowException, OSError, ValueError) as exc:
        raise IntegrityError(f"{path.name} has unreadable Parquet metadata ({exc})") from None
    if metadata.num_rows < 1 or metadata.num_columns < 1:
        raise IntegrityError(f"{path.name} has no rows or no columns")
    return ParquetSummary(
        rows=metadata.num_rows,
        row_groups=metadata.num_row_groups,
        schema_fingerprint=schema_fingerprint(schema),
        fields=tuple((f.name, str(f.type)) for f in schema),
    )


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _verify_bytes(path: Path, sha256: str, size: int) -> None:
    actual_sha, actual_size = _hash_file(path)
    if actual_size != size:
        raise IntegrityError(f"{path.name}: size {actual_size} differs from expected {size}")
    if actual_sha != sha256:
        raise IntegrityError(f"{path.name}: SHA-256 differs from the recorded digest")


def cached_path(raw_root: Path, sha256: str, filename: str) -> Path:
    if not _SHA256.fullmatch(sha256) or not _FILENAME.fullmatch(filename):
        raise IntegrityError("invalid cache key")
    return raw_root / sha256 / filename


@dataclass(frozen=True, slots=True)
class CachedFile:
    path: Path
    sha256: str
    size: int
    summary: ParquetSummary


def _check_first_chunk(chunk: bytes) -> None:
    lead = chunk.lstrip()[:16].lower()
    if lead.startswith((b"<!doctype", b"<html", b"<?xml", b"{")):
        raise IntegrityError("received a web page or JSON instead of a Parquet file")
    if not chunk.startswith(b"PAR1"):
        raise IntegrityError("download does not start with the Parquet magic bytes")


def _download_once(
    client: HttpClient, asset: AssetInfo, staging: Path, max_bytes: int
) -> tuple[Path, str, int]:
    descriptor, temp_name = tempfile.mkstemp(prefix=f"{asset.name}.", suffix=".part", dir=staging)
    temp = Path(temp_name)
    try:
        response = client.get(asset.download_url, OCTET_STREAM)
        try:
            content_type = response.headers.get("content-type", "").lower()
            if content_type.startswith(("text/html", "application/json")):
                raise IntegrityError("received a web page instead of a Parquet file")
            declared = response.headers.get("content-length")
            if declared is not None:
                if not declared.isdigit():
                    raise IntegrityError("invalid Content-Length header")
                if int(declared) > max_bytes:
                    raise IntegrityError(f"{asset.name} exceeds the {max_bytes} byte cap")
                if int(declared) != asset.size:
                    raise IntegrityError("Content-Length differs from the release metadata")
            digest = hashlib.sha256()
            total = 0
            with os.fdopen(descriptor, "wb") as out:
                descriptor = -1
                while True:
                    try:
                        chunk = response.body.read(CHUNK_BYTES)
                    except (TimeoutError, OSError) as exc:
                        raise TransientNetworkError(
                            f"download of {asset.name} interrupted: {type(exc).__name__}"
                        ) from None
                    if not chunk:
                        break
                    if total == 0:
                        _check_first_chunk(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        raise IntegrityError(f"{asset.name} exceeded the {max_bytes} byte cap")
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
        finally:
            response.close()
        if total == 0:
            raise IntegrityError(f"{asset.name} download was empty")
        if total != asset.size:
            raise IntegrityError(
                f"{asset.name}: received {total} bytes, release lists {asset.size}"
            )
        return temp, digest.hexdigest(), total
    except BaseException:
        if descriptor != -1:
            os.close(descriptor)
        temp.unlink(missing_ok=True)
        raise


def download_asset(
    client: HttpClient, asset: AssetInfo, raw_root: Path, *, max_bytes: int = MAX_FILE_BYTES
) -> CachedFile:
    """Download, verify and promote one asset into the content-addressed cache."""
    if asset.size > max_bytes:
        raise IntegrityError(f"{asset.name} is {asset.size} bytes, above the {max_bytes} byte cap")
    if asset.published_sha256:
        existing = cached_path(raw_root, asset.published_sha256, asset.name)
        if existing.is_file() and not existing.is_symlink():
            try:
                _verify_bytes(existing, asset.published_sha256, asset.size)
                summary = inspect_parquet(existing)
            except IntegrityError:
                pass  # damaged copy: fetch again and replace it below
            else:
                return CachedFile(existing, asset.published_sha256, asset.size, summary)

    staging = raw_root / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    attempt = 0
    while True:
        try:
            temp, sha256, size = _download_once(client, asset, staging, max_bytes)
            break
        except TransientNetworkError:
            if attempt >= client.retries:
                raise
            client.clock.sleep(client.backoff(attempt))
            attempt += 1
    try:
        if asset.published_sha256 and sha256 != asset.published_sha256:
            raise IntegrityError(f"{asset.name}: SHA-256 differs from GitHub's published digest")
        summary = inspect_parquet(temp)
        destination = cached_path(raw_root, sha256, asset.name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp.replace(destination)
        destination.chmod(0o444)
        return CachedFile(destination, sha256, size, summary)
    finally:
        temp.unlink(missing_ok=True)


# --------------------------------------------------------------------------------------------
# Lock file
# --------------------------------------------------------------------------------------------


class LockEntry(BaseModel):
    """One verified asset. ``fetched_utc`` and ``tool_version`` are not part of its identity."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    provider: Literal["espn", "stats"]
    season: int = Field(ge=1997, le=2100)
    role: Literal["schedule", "plays"]
    tag: str
    release_id: int = Field(gt=0)
    asset_id: int = Field(gt=0)
    requested_url: str
    filename: str = Field(pattern=_FILENAME.pattern)
    size: int = Field(ge=1)
    asset_updated_at: str = Field(min_length=1, max_length=64)
    fetched_utc: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    sha256: str = Field(pattern=f"^{_SHA256.pattern}$")
    published_sha256: str | None = Field(default=None, pattern=f"^{_SHA256.pattern}$")
    schema_fingerprint: str = Field(pattern=f"^{_SHA256.pattern}$")
    rows: int = Field(ge=1)
    license_url: str
    permitted_use: str = Field(min_length=1, max_length=300)
    tool_version: str = Field(min_length=1, max_length=120)

    @model_validator(mode="after")
    def _preset_route(self) -> LockEntry:
        preset = PRESETS[(self.provider, self.role)]
        if self.tag != preset.tag or self.filename != preset.filename(self.season):
            raise ValueError("tag or filename does not match the preset for this provider")
        if self.requested_url != preset.url(self.season):
            raise ValueError("requested_url must be the stable preset route")
        return self

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.provider, self.season, self.role)


class _LockFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    lock_version: Literal[1]
    entries: list[LockEntry]

    @model_validator(mode="after")
    def _unique(self) -> _LockFile:
        keys = [entry.key for entry in self.entries]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate lock entries")
        return self


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _canonical_json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def read_lock(path: Path) -> dict[tuple[str, int, str], LockEntry]:
    """Return lock entries by key; an absent lock is empty, a damaged one is an error."""
    if not path.exists():
        return {}
    try:
        parsed = _LockFile.model_validate_json(path.read_text(encoding="utf-8"))
    except (ValidationError, UnicodeDecodeError) as exc:
        raise IntegrityError(f"lock file {path.name} is invalid: {_first_error(exc)}") from None
    return {entry.key: entry for entry in parsed.entries}


def write_lock(path: Path, entries: Iterable[LockEntry]) -> None:
    ordered = sorted(entries, key=lambda e: (e.provider, e.season, ROLES.index(e.role)))
    document = {
        "lock_version": LOCK_VERSION,
        "entries": [entry.model_dump(mode="json") for entry in ordered],
    }
    _atomic_write_text(path, _canonical_json(document))


def _first_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        error = exc.errors(include_url=False, include_input=False)[0]
        location = ".".join(str(part) for part in error["loc"])
        return f"{location}: {error['msg']}"
    return type(exc).__name__


def asset_differences(entry: LockEntry, asset: AssetInfo) -> list[str]:
    """Human-readable differences between a locked entry and current release metadata."""
    changes = []
    pairs = (
        ("release id", entry.release_id, asset.release_id),
        ("asset id", entry.asset_id, asset.asset_id),
        ("size", entry.size, asset.size),
        ("asset update time", entry.asset_updated_at, asset.updated_at),
    )
    for label, old, new in pairs:
        if old != new:
            changes.append(f"{label}: {old} -> {new}")
    if asset.published_sha256 is not None and asset.published_sha256 != entry.sha256:
        changes.append("published SHA-256 no longer matches the locked bytes")
    return changes


def verify_cached(entry: LockEntry, raw_root: Path) -> Path:
    """Verify the locked bytes in the cache; raise if missing, altered or re-typed."""
    path = cached_path(raw_root, entry.sha256, entry.filename)
    if path.is_symlink():
        raise IntegrityError(f"cache entry for {entry.filename} is a symbolic link")
    if not path.is_file():
        raise SourceUnavailableError(
            f"locked file {entry.filename} ({entry.sha256[:12]}...) is not in the local cache"
        )
    _verify_bytes(path, entry.sha256, entry.size)
    summary = inspect_parquet(path)
    if summary.schema_fingerprint != entry.schema_fingerprint:
        raise IntegrityError(
            f"{entry.filename}: schema fingerprint differs from the lock (recorded with "
            f"{entry.tool_version}; now {TOOL_VERSION})"
        )
    if summary.rows != entry.rows:
        raise IntegrityError(f"{entry.filename}: row count differs from the lock")
    return path


# --------------------------------------------------------------------------------------------
# Rights records
# --------------------------------------------------------------------------------------------


class RightsRecord(BaseModel):
    """The owner's recorded basis for one use of one provider's data."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    provider: Literal["espn", "stats"]
    use: Literal[
        "research",
        "raw_storage",
        "model_training",
        "display",
        "downloadable_text",
        "video",
        "screenshots",
        "api",
        "redistribution",
        "commercial",
    ]
    status: Literal["unknown", "allowed", "prohibited"]
    seasons: list[int] = Field(min_length=1, max_length=40)
    basis: str = Field(min_length=10, max_length=500)
    reviewer: str = Field(min_length=1, max_length=100)
    reviewed_on: str = Field(pattern=_ISO_DAY.pattern)
    territory: str = Field(default="unspecified", min_length=1, max_length=60)
    expires_on: str | None = Field(default=None, pattern=_ISO_DAY.pattern)
    next_check: str | None = Field(default=None, pattern=_ISO_DAY.pattern)

    @model_validator(mode="after")
    def _consistent(self) -> RightsRecord:
        preset = PRESETS[(self.provider, "plays")]
        if self.seasons != sorted(set(self.seasons)):
            raise ValueError("seasons must be sorted and unique")
        if not all(preset.first_season <= s <= preset.last_season for s in self.seasons):
            raise ValueError("a season is outside the provider's release range")
        for text in (self.reviewed_on, self.expires_on, self.next_check):
            if text is not None:
                date.fromisoformat(text)
        return self


class _RightsFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    rights_version: Literal[1]
    records: list[RightsRecord]


def read_rights(path: Path) -> dict[tuple[str, str], RightsRecord]:
    if not path.exists():
        return {}
    try:
        parsed = _RightsFile.model_validate_json(path.read_text(encoding="utf-8"))
    except (ValidationError, UnicodeDecodeError) as exc:
        raise IntegrityError(f"rights file {path.name} is invalid: {_first_error(exc)}") from None
    records: dict[tuple[str, str], RightsRecord] = {}
    for record in parsed.records:
        key = (record.provider, record.use)
        if key in records:
            raise IntegrityError(f"rights file lists {record.provider}/{record.use} twice")
        records[key] = record
    return records


def record_rights(path: Path, record: RightsRecord) -> None:
    """Insert or replace the record for (provider, use)."""
    records = read_rights(path)
    records[(record.provider, record.use)] = record
    ordered = sorted(records.values(), key=lambda r: (r.provider, USES.index(r.use)))
    document = {
        "rights_version": RIGHTS_VERSION,
        "records": [r.model_dump(mode="json") for r in ordered],
    }
    _atomic_write_text(path, _canonical_json(document))


def require_rights(path: Path, provider: str, use: str, season: int, today: date) -> RightsRecord:
    """Return the allowing record or raise :class:`NotApprovedError` with the reason."""
    record = read_rights(path).get((provider, use))
    hint = (
        f"Record the owner's decision first, for example: python -m gameday.cli rights "
        f"--provider {provider} --use {use} --status allowed --seasons {season} "
        f'--basis "..." --reviewer "..."'
    )
    if record is None or record.status == "unknown":
        raise NotApprovedError(f"no recorded basis allows {use} use of {provider} data. {hint}")
    if record.status == "prohibited":
        raise NotApprovedError(f"{use} use of {provider} data is recorded as prohibited")
    if season not in record.seasons:
        raise NotApprovedError(
            f"season {season} is outside the recorded {use} scope {record.seasons}"
        )
    if record.expires_on is not None and date.fromisoformat(record.expires_on) < today:
        raise NotApprovedError(f"the recorded {use} basis expired on {record.expires_on}")
    return record


def parse_seasons(text: str, provider: str) -> list[int]:
    """Parse ``2025``, ``2019-2025`` or ``2019,2021-2023`` into a sorted list."""
    if provider not in PROVIDERS:
        raise InvalidRequestError(f"unknown provider {provider!r}")
    preset = PRESETS[(provider, "plays")]
    seasons: set[int] = set()
    for part in text.split(","):
        token = part.strip()
        match = re.fullmatch(r"(\d{4})(?:-(\d{4}))?", token)
        if not match:
            raise InvalidRequestError(f"invalid season range {token!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start:
            raise InvalidRequestError(f"season range {token!r} runs backwards")
        seasons.update(range(start, end + 1))
    result = sorted(seasons)
    if not result or len(result) > 40:
        raise InvalidRequestError("give between 1 and 40 seasons")
    for season in result:
        if not preset.first_season <= season <= preset.last_season:
            raise InvalidRequestError(f"{provider} releases do not include {season}")
    return result


# --------------------------------------------------------------------------------------------
# Locked fetch orchestration
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArchivePaths:
    """Private locations under one ``data/private`` directory."""

    private_dir: Path

    @classmethod
    def default(cls) -> ArchivePaths:
        return cls(PRIVATE_DIR)

    @property
    def lock(self) -> Path:
        return self.private_dir / "sources.lock.json"

    @property
    def history(self) -> Path:
        return self.private_dir / "lock-history.jsonl"

    @property
    def raw(self) -> Path:
        return self.private_dir / "raw"

    @property
    def rights(self) -> Path:
        return self.private_dir / "rights.json"

    @property
    def profiles(self) -> Path:
        return self.private_dir / "profiles"


FetchMode = Literal["record", "locked", "offline"]


@dataclass(frozen=True, slots=True)
class FetchOutcome:
    """Result for one role. ``status`` is downloaded, cached, restored, changed or verified."""

    role: str
    status: str
    entry: LockEntry
    path: Path
    notes: tuple[str, ...]


def _new_entry(
    asset: AssetInfo, cached: CachedFile, rights: RightsRecord, now: datetime
) -> LockEntry:
    return LockEntry(
        provider=asset.provider,  # type: ignore[arg-type]
        season=asset.season,
        role=asset.role,  # type: ignore[arg-type]
        tag=asset.tag,
        release_id=asset.release_id,
        asset_id=asset.asset_id,
        requested_url=asset.download_url,
        filename=asset.name,
        size=cached.size,
        asset_updated_at=asset.updated_at,
        fetched_utc=_utc_text(now),
        sha256=cached.sha256,
        published_sha256=asset.published_sha256,
        schema_fingerprint=cached.summary.schema_fingerprint,
        rows=cached.summary.rows,
        license_url=LICENSE_URL,
        permitted_use=f"{rights.use}: {rights.basis}"[:300],
        tool_version=TOOL_VERSION,
    )


def _append_history(path: Path, entry: LockEntry, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {"replaced_utc": _utc_text(now), "entry": entry.model_dump(mode="json")}, sort_keys=True
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def fetch_locked(
    provider: str,
    season: int,
    *,
    mode: FetchMode,
    paths: ArchivePaths,
    client: HttpClient | None = None,
    clock: Clock | None = None,
    accept_change: bool = False,
    max_bytes: int = MAX_FILE_BYTES,
) -> list[FetchOutcome]:
    """Acquire or verify one season's schedule and plays files.

    ``record`` resolves, downloads and writes the lock (refusing upstream changes unless
    ``accept_change``). ``locked`` re-checks GitHub but only ever serves the locked bytes.
    ``offline`` never touches the network and verifies the cache against the lock.
    """
    check_source(provider, season)
    if mode not in ("record", "locked", "offline"):
        raise InvalidRequestError(f"unknown fetch mode {mode!r}")
    if accept_change and mode != "record":
        raise InvalidRequestError("--accept-change only applies when recording a lock")
    clock = clock if clock is not None else SystemClock()
    rights = require_rights(paths.rights, provider, "research", season, clock.now().date())
    lock = read_lock(paths.lock)

    if mode == "offline":
        outcomes = []
        for role in ROLES:
            entry = lock.get((provider, season, role))
            if entry is None:
                raise SourceUnavailableError(
                    f"no lock entry for {provider} {season} {role}; run fetch --record-lock first"
                )
            outcomes.append(
                FetchOutcome(role, "verified", entry, verify_cached(entry, paths.raw), ())
            )
        return outcomes

    if client is None:
        client = HttpClient(UrllibTransport(), clock)

    if mode == "locked":
        outcomes = []
        for role in ROLES:
            entry = lock.get((provider, season, role))
            if entry is None:
                raise SourceUnavailableError(
                    f"no lock entry for {provider} {season} {role}; run fetch --record-lock first"
                )
            asset = resolve_asset(client, provider, role, season)
            changes = asset_differences(entry, asset)
            notes = tuple(f"upstream differs from lock, locked bytes kept: {c}" for c in changes)
            try:
                path = verify_cached(entry, paths.raw)
                status = "verified"
            except SourceUnavailableError:
                if changes:
                    raise SourceUnavailableError(
                        f"{entry.filename} is missing from the cache and the upstream asset has "
                        "changed, so the locked bytes cannot be reproduced. Review the change, "
                        "then use --record-lock --accept-change."
                    ) from None
                cached = download_asset(client, asset, paths.raw, max_bytes=max_bytes)
                if cached.sha256 != entry.sha256:
                    raise IntegrityError(
                        f"{entry.filename}: downloaded bytes differ from the lock"
                    ) from None
                path = verify_cached(entry, paths.raw)
                status = "restored"
            outcomes.append(FetchOutcome(role, status, entry, path, notes))
        return outcomes

    # mode == "record"
    entries = dict(lock)
    outcomes = []
    replaced: list[LockEntry] = []
    changed = False
    for role in ROLES:
        key = (provider, season, role)
        asset = resolve_asset(client, provider, role, season)
        existing = lock.get(key)
        changes = asset_differences(existing, asset) if existing is not None else []

        if existing is not None and not changes:
            try:
                path = verify_cached(existing, paths.raw)
            except (SourceUnavailableError, IntegrityError):
                cached = download_asset(client, asset, paths.raw, max_bytes=max_bytes)
                if cached.sha256 != existing.sha256:
                    raise IntegrityError(
                        f"{asset.name}: upstream bytes changed although the release metadata did "
                        "not. The lock is unchanged; review before recording again."
                    ) from None
                path = verify_cached(existing, paths.raw)
                outcomes.append(FetchOutcome(role, "restored", existing, path, ()))
            else:
                outcomes.append(FetchOutcome(role, "cached", existing, path, ()))
            continue

        if existing is not None and not accept_change:
            listed = "\n  - ".join(changes)
            raise IntegrityError(
                f"{asset.name} changed upstream since it was locked:\n  - {listed}\n"
                "The last good snapshot is kept. Review the change, then rerun with "
                "--record-lock --accept-change to lock the new version."
            )

        cached = download_asset(client, asset, paths.raw, max_bytes=max_bytes)
        entry = _new_entry(asset, cached, rights, clock.now())
        notes: list[str] = []
        status = "downloaded"
        if existing is not None:
            status = "changed"
            replaced.append(existing)
            notes.extend(changes)
            if existing.schema_fingerprint != entry.schema_fingerprint:
                notes.append("schema fingerprint changed: re-run inspect before any mapping work")
        entries[key] = entry
        changed = True
        outcomes.append(FetchOutcome(role, status, entry, cached.path, tuple(notes)))

    if changed:
        for old in replaced:
            _append_history(paths.history, old, clock.now())
        write_lock(paths.lock, entries.values())
    return outcomes


# --------------------------------------------------------------------------------------------
# Period-score parsing, shared by profiling and the ESPN adapter
# --------------------------------------------------------------------------------------------


class LinescoreError(ValueError):
    """A schedule period-score string is not in a verified shape."""


_LEGACY_ITEM = re.compile(
    r"\{'value': (?P<value>\d{1,3})\.0, 'displayValue': '(?P<display>\d{1,3})', "
    r"'period': (?P<period>\d{1,2})(?:\.0)?\}"
)
_POSITIONAL_ITEM = re.compile(r"\{'value': (?P<value>\d{1,3})\.0\}")


def _legacy_item(line: str, index: int) -> int:
    """One newline-separated item whose period and display text must agree with its position."""
    match = _LEGACY_ITEM.fullmatch(line.strip())
    if match is None:
        raise LinescoreError(f"period score item {index} has an unverified shape")
    value, display, period = (int(match.group(k)) for k in ("value", "display", "period"))
    if value != display or period != index or value > 200:
        raise LinescoreError(f"period score item {index} is inconsistent")
    return value


def _json_item(item: object, index: int) -> int:
    if not isinstance(item, dict):
        raise LinescoreError("period score item is not an object")
    value, period = item.get("value"), item.get("period")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not _is_int(value) or not _is_int(period) or period != index or not 0 <= value <= 200:
        raise LinescoreError(f"period score item {index} is invalid")
    display = item.get("displayValue")
    if display is not None and display != str(value):
        raise LinescoreError(f"period {index} display value disagrees")
    return value


def parse_linescores(text: object) -> tuple[int, ...]:
    """Parse ESPN schedule period scores without ``eval``.

    Four shapes are accepted. The first three were verified against inspected releases:

    1. 2024-2025, NumPy-style items separated by newlines and no commas:
       ``[{'value': 21.0, 'displayValue': '21', 'period': 1}\\n {'value': 17.0, ...}]``
    2. 2019-2022, the same with a float period: ``'period': 1.0``
    3. 2023, values only, separated by a space (NumPy wraps to a new line after four items):
       ``[{'value': 17.0} {'value': 22.0}]``. Position is the only period evidence here, so
       callers must also check the count and every increment.
    4. A JSON array of objects with integral ``value`` and ``period`` keys.

    Where a period number is present, periods must run 1..n in order and ``displayValue`` must
    equal ``value``.
    """
    if not isinstance(text, str) or len(text) > 4096:
        raise LinescoreError("period scores must be a short string")
    stripped = text.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        raise LinescoreError("period scores are not a bracketed list")
    inner = stripped[1:-1].strip()
    if not inner:
        return ()
    if inner.startswith('{"'):
        try:
            items = json.loads(stripped)
        except json.JSONDecodeError:
            raise LinescoreError("period scores are not valid JSON") from None
        return tuple(_json_item(item, index) for index, item in enumerate(items, start=1))
    if "'period'" not in inner:
        values = []
        for index, item in enumerate(re.split(r"(?<=\})(?: |\n )(?=\{)", inner), start=1):
            match = _POSITIONAL_ITEM.fullmatch(item)
            if match is None or int(match.group("value")) > 200:
                raise LinescoreError(f"period score item {index} has an unverified shape")
            values.append(int(match.group("value")))
        return tuple(values)
    return tuple(_legacy_item(line, i) for i, line in enumerate(inner.split("\n"), start=1))


# --------------------------------------------------------------------------------------------
# Profiling
# --------------------------------------------------------------------------------------------

_ID, _INT, _NUM, _STR, _BOOL, _TS = "id", "int", "num", "str", "bool", "timestamp"
_ACCEPT = {
    _ID: {"int", "str"},
    _INT: {"int"},
    _NUM: {"int", "float"},
    _STR: {"str"},
    _BOOL: {"bool"},
    _TS: {"timestamp"},
}

REQUIRED_COLUMNS: Mapping[tuple[str, str], Mapping[str, str]] = {
    ("espn", "plays"): {
        "game_id": _ID,
        "id": _ID,
        "game_play_number": _INT,
        "sequence_number": _INT,
        "period_number": _INT,
        "clock_display_value": _STR,
        "type_text": _STR,
        "scoring_play": _BOOL,
        "score_value": _INT,
        "team_id": _ID,
        "home_team_id": _ID,
        "away_team_id": _ID,
        "season": _INT,
        "season_type": _INT,
    },
    ("espn", "schedule"): {
        "game_id": _ID,
        "season": _INT,
        "season_type": _INT,
        "type_abbreviation": _STR,
        "home_id": _ID,
        "away_id": _ID,
        "home_display_name": _STR,
        "away_display_name": _STR,
        "neutral_site": _BOOL,
        "time_valid": _BOOL,
        "game_date_time": _TS,
        "status_type_completed": _BOOL,
        "status_type_state": _STR,
        "status_type_name": _STR,
        "status_period": _NUM,
        "home_linescores": _STR,
        "away_linescores": _STR,
        "home_score": _INT,
        "away_score": _INT,
    },
}
OPTIONAL_COLUMNS: Mapping[tuple[str, str], Mapping[str, str]] = {
    ("espn", "plays"): {"order_index": _INT, "wallclock": _STR, "athlete_id_1": _ID},
    ("espn", "schedule"): {"format_regulation_periods": _NUM},
}

# Present in ESPN 2025 plays but never read by the replay. Grouped for the profile report.
EXCLUDED_PLAY_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "betting": ("game_spread", "home_favorite", "game_spread_available", "home_team_spread"),
    "rebuilt or final-informed scores": ("home_score", "away_score", "score_source"),
    "repair hints": ("order_repair",),
    "look-ahead timing": (
        "lead_qtr",
        "lead_half",
        "end_quarter_seconds_remaining",
        "end_half_seconds_remaining",
        "end_game_seconds_remaining",
    ),
    "retrospective possession and context": (
        "possession_number",
        "offense_team_id",
        "chance_number",
        "possession_start_type",
        "seconds_into_possession",
        "is_garbage_time",
        "is_clutch",
        "is_transition",
        "is_ato",
        "is_second_chance_possession",
        "is_second_chance_play",
        "sc_play_pts",
        "two_for_one",
        "is_foul_to_give",
    ),
    "narrative and coordinates": (
        "text",
        "short_description",
        "coordinate_x",
        "coordinate_y",
        "coordinate_x_raw",
        "coordinate_y_raw",
    ),
}
SAMPLE_COLUMNS = (
    "game_play_number",
    "order_index",
    "period_number",
    "clock_display_value",
    "type_text",
    "scoring_play",
    "score_value",
)
REGULAR_SEASON_TYPE = 2
REGULAR_GAME_CODE = "STD"


def _category(data_type: pa.DataType) -> str:
    if pa.types.is_dictionary(data_type):
        return _category(data_type.value_type)
    if pa.types.is_boolean(data_type):
        return "bool"
    if pa.types.is_integer(data_type):
        return "int"
    if pa.types.is_floating(data_type):
        return "float"
    if pa.types.is_string(data_type) or pa.types.is_large_string(data_type):
        return "str"
    if pa.types.is_string_view(data_type):
        return "str"
    if pa.types.is_timestamp(data_type):
        return "timestamp"
    return "other"


def _column_drift(provider: str, role: str, schema: pa.Schema) -> list[str]:
    problems = []
    by_name = {f.name: f.type for f in schema}
    required = REQUIRED_COLUMNS.get((provider, role), {})
    optional = OPTIONAL_COLUMNS.get((provider, role), {})
    for name, kind in {**required, **optional}.items():
        if name not in by_name:
            if name in required:
                problems.append(f"{role}: required column {name} is missing")
            continue
        data_type = by_name[name]
        if _category(data_type) not in _ACCEPT[kind]:
            problems.append(f"{role}: column {name} has type {data_type}, expected {kind}")
        elif kind == _TS and getattr(data_type, "tz", None) is None:
            problems.append(f"{role}: column {name} has no time zone")
    return problems


def _field_profiles(path: Path, rows: int) -> tuple[FieldProfile, ...]:
    with pq.ParquetFile(path) as parquet:
        schema = parquet.schema_arrow
        nulls = [0] * len(schema)
        for batch in parquet.iter_batches(batch_size=65_536):
            for index, column in enumerate(batch.columns):
                nulls[index] += column.null_count
    return tuple(
        FieldProfile(
            name=f.name,
            arrow_type=str(f.type),
            null_count=nulls[i],
            null_fraction=round(nulls[i] / rows, 6) if rows else 0.0,
        )
        for i, f in enumerate(schema)
    )


def _columns(path: Path, names: Sequence[str]) -> dict[str, list[object]]:
    present = set(pq.read_schema(path).names)
    table = pq.read_table(path, columns=[n for n in names if n in present])
    return {name: table.column(name).to_pylist() for name in table.column_names}


def _text_id(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool | float):
        raise IntegrityError("identifier column holds a non-integer number")
    return str(value)


def _counter_dict(counter: Counter[object]) -> dict[str, int]:
    return {str(key): count for key, count in sorted(counter.items(), key=lambda kv: str(kv[0]))}


@dataclass(slots=True)
class _Game:
    game_id: str
    season: int
    season_type: int
    code: str
    tip: datetime | None
    home_id: str
    away_id: str
    home_name: str
    away_name: str
    completed: bool
    status: str
    status_period: int | None
    home_total: int
    away_total: int
    home_lines: tuple[int, ...] | None
    away_lines: tuple[int, ...] | None


def _schedule_probe(path: Path) -> tuple[dict[str, _Game], dict[str, object], list[str]]:
    names = [*REQUIRED_COLUMNS[("espn", "schedule")], "id", "format_regulation_periods"]
    cols = _columns(path, names)
    rows = len(cols["game_id"])
    games: dict[str, _Game] = {}
    linescore_failures: list[str] = []
    duplicates = 0
    for i in range(rows):
        game_id = _text_id(cols["game_id"][i]) or ""
        if game_id in games:
            duplicates += 1
            continue
        try:
            home_lines: tuple[int, ...] | None = parse_linescores(cols["home_linescores"][i])
            away_lines: tuple[int, ...] | None = parse_linescores(cols["away_linescores"][i])
        except LinescoreError:
            home_lines = away_lines = None
            linescore_failures.append(game_id)
        tip = cols["game_date_time"][i]
        period = cols["status_period"][i]
        games[game_id] = _Game(
            game_id=game_id,
            season=int(cols["season"][i]),  # type: ignore[call-overload]
            season_type=int(cols["season_type"][i]),  # type: ignore[call-overload]
            code=str(cols["type_abbreviation"][i]),
            tip=tip.astimezone(UTC) if isinstance(tip, datetime) else None,
            home_id=_text_id(cols["home_id"][i]) or "",
            away_id=_text_id(cols["away_id"][i]) or "",
            home_name=str(cols["home_display_name"][i]),
            away_name=str(cols["away_display_name"][i]),
            completed=bool(cols["status_type_completed"][i]),
            status=str(cols["status_type_name"][i]),
            status_period=int(period) if isinstance(period, int | float) else None,
            home_total=int(cols["home_score"][i] or 0),  # type: ignore[call-overload]
            away_total=int(cols["away_score"][i] or 0),  # type: ignore[call-overload]
            home_lines=home_lines,
            away_lines=away_lines,
        )

    values = list(games.values())
    by_type: dict[str, Counter[str]] = defaultdict(Counter)
    for game in values:
        by_type[str(game.season_type)][game.code] += 1
    scope = [g for g in values if _in_scope(g)]
    parsed = [g for g in values if g.home_lines is not None and g.away_lines is not None]
    sums_ok = [
        g
        for g in parsed
        if sum(g.home_lines or ()) == g.home_total and sum(g.away_lines or ()) == g.away_total
    ]
    lengths_ok = [g for g in parsed if g.status_period == len(g.home_lines or ())]
    same_team = [g.game_id for g in values if g.home_id == g.away_id]
    id_agreement = None
    if "id" in cols:
        id_agreement = sum(
            1
            for a, b in zip(cols["id"], cols["game_id"], strict=True)
            if _text_id(a) == _text_id(b)
        )
    excluded_regular = Counter(
        g.code for g in values if g.season_type == REGULAR_SEASON_TYPE and g.code != "STD"
    )
    metrics: dict[str, object] = {
        "rows": rows,
        "games": len(games),
        "duplicate_game_rows": duplicates,
        "id_equals_game_id": id_agreement,
        "seasons": _counter_dict(Counter(g.season for g in values)),
        "season_types": _counter_dict(Counter(g.season_type for g in values)),
        "game_codes_by_season_type": {k: _counter_dict(v) for k, v in sorted(by_type.items())},
        "status_names": _counter_dict(Counter(g.status for g in values)),
        "completed": sum(g.completed for g in values),
        "missing_tip_time": sum(g.tip is None for g in values),
        "same_team_both_sides": same_team[:10],
        "linescores_parsed": len(parsed),
        "linescore_failures": linescore_failures[:10],
        "linescore_period_counts": _counter_dict(Counter(len(g.home_lines or ()) for g in parsed)),
        "linescore_sums_match_totals": len(sums_ok),
        "linescore_length_matches_status_period": len(lengths_ok),
        "regular_season_scope_games": len(scope),
        "regular_season_scope_overtime_games": sum(
            1 for g in scope if g.home_lines is not None and len(g.home_lines) > 4
        ),
        "excluded_from_scope_within_regular_type": _counter_dict(excluded_regular),
    }
    findings = []
    if excluded_regular:
        listed = ", ".join(f"{code} {n}" for code, n in sorted(excluded_regular.items()))
        findings.append(
            f"season_type {REGULAR_SEASON_TYPE} also contains non-standard games ({listed}); "
            f"regular-season scope must also require type_abbreviation == {REGULAR_GAME_CODE}."
        )
    if linescore_failures:
        findings.append(f"{len(linescore_failures)} schedule rows have unparseable period scores.")
    return games, metrics, findings


def _in_scope(game: _Game) -> bool:
    return game.season_type == REGULAR_SEASON_TYPE and game.code == REGULAR_GAME_CODE


@dataclass(slots=True)
class _Play:
    row: int
    game_id: str
    gpn: int
    order_index: int | None
    sequence: int
    period: int
    clock_text: str
    clock_ms: int | None
    kind: str
    scoring: bool
    points: int
    side: str | None


def _orders_clean(plays: list[_Play], key: str) -> bool | None:
    """True if ordering by ``key`` keeps periods non-decreasing and clocks non-increasing."""
    if any(p.clock_ms is None for p in plays):
        return None
    if key == "order_index" and any(p.order_index is None for p in plays):
        return None
    ordered = sorted(plays, key=lambda p: getattr(p, key))
    for before, after in itertools.pairwise(ordered):
        if after.period < before.period:
            return False
        if after.period == before.period and after.clock_ms > before.clock_ms:  # type: ignore[operator]
            return False
    return True


def _scoring_sequence(plays: Iterable[_Play], key: str) -> list[tuple[str | None, int]]:
    return [(p.side, p.points) for p in sorted(plays, key=lambda p: getattr(p, key)) if p.scoring]


def _plays_probe(
    path: Path, games: Mapping[str, _Game]
) -> tuple[dict[str, list[_Play]], dict[str, object], list[str]]:
    names = [*REQUIRED_COLUMNS[("espn", "plays")], "order_index"]
    cols = _columns(path, names)
    rows = len(cols["game_id"])
    has_order_index = "order_index" in cols
    by_game: dict[str, list[_Play]] = defaultdict(list)
    seen_ids: Counter[tuple[str, str]] = Counter()
    seen_gpn: Counter[tuple[str, int]] = Counter()
    clock_rows: Counter[str] = Counter()
    clock_values: dict[str, set[str]] = defaultdict(set)
    unparsed: list[str] = []
    out_of_range = 0
    scoring_values: Counter[int] = Counter()
    nonscoring_nonzero = 0
    scoring_unmapped = 0
    null_team_kinds: Counter[str] = Counter()
    games_by_type: dict[str, set[str]] = defaultdict(set)
    seasons: Counter[int] = Counter()
    control_kinds: set[str] = set()

    for i in range(rows):
        game_id = _text_id(cols["game_id"][i]) or ""
        team = _text_id(cols["team_id"][i])
        home, away = _text_id(cols["home_team_id"][i]), _text_id(cols["away_team_id"][i])
        side = (
            "H"
            if team is not None and team == home
            else "A"
            if team is not None and team == away
            else None
        )
        clock_text = str(cols["clock_display_value"][i])
        parsed = classify_clock(clock_text)
        period = int(cols["period_number"][i])  # type: ignore[call-overload]
        if parsed is None:
            clock_rows["unparsed"] += 1
            if len(unparsed) < 10 and clock_text not in unparsed:
                unparsed.append(clock_text)
            clock_ms = None
        else:
            form, clock_ms = parsed
            clock_rows[form] += 1
            clock_values[form].add(clock_text)
            if clock_ms > period_length_ms(period):
                out_of_range += 1
        scoring = bool(cols["scoring_play"][i])
        points = int(cols["score_value"][i] or 0)  # type: ignore[call-overload]
        kind = str(cols["type_text"][i])
        if not kind.isprintable():
            control_kinds.add(kind)
        if scoring:
            scoring_values[points] += 1
            if side is None:
                scoring_unmapped += 1
        elif points:
            nonscoring_nonzero += 1
        if team is None:
            null_team_kinds[kind] += 1
        play_id = _text_id(cols["id"][i]) or ""
        gpn = int(cols["game_play_number"][i])  # type: ignore[call-overload]
        seen_ids[(game_id, play_id)] += 1
        seen_gpn[(game_id, gpn)] += 1
        seasons[int(cols["season"][i])] += 1  # type: ignore[call-overload]
        games_by_type[str(cols["season_type"][i])].add(game_id)
        order_index = cols["order_index"][i] if has_order_index else None
        by_game[game_id].append(
            _Play(
                row=i,
                game_id=game_id,
                gpn=gpn,
                order_index=int(order_index) if isinstance(order_index, int) else None,
                sequence=int(cols["sequence_number"][i]),  # type: ignore[call-overload]
                period=period,
                clock_text=clock_text,
                clock_ms=clock_ms,
                kind=kind,
                scoring=scoring,
                points=points,
                side=side,
            )
        )

    clean: dict[str, Counter[str]] = {
        k: Counter() for k in ("game_play_number", "order_index", "sequence_number")
    }
    attr = {"game_play_number": "gpn", "order_index": "order_index", "sequence_number": "sequence"}
    contiguous = 0
    sequence_disagreements: list[str] = []
    both_side_groups = 0
    both_side_games: set[str] = set()
    ambiguous_games: set[str] = set()
    tick_groups = 0
    multi_score_groups = 0
    end_period: Counter[str] = Counter()
    end_game: Counter[str] = Counter()
    for game_id, plays in by_game.items():
        if sorted(p.gpn for p in plays) == list(range(1, len(plays) + 1)):
            contiguous += 1
        for label, key in attr.items():
            result = _orders_clean(plays, key)
            clean[label]["clean" if result else "unknown" if result is None else "violations"] += 1
        if has_order_index and _scoring_sequence(plays, "gpn") != _scoring_sequence(
            plays, "order_index"
        ):
            sequence_disagreements.append(game_id)
        groups: dict[tuple[int, str], list[_Play]] = defaultdict(list)
        for play in plays:
            groups[(play.period, play.clock_text)].append(play)
            if play.kind == "End Period":
                end_period[game_id] += 1
            elif play.kind == "End Game":
                end_game[game_id] += 1
        for group in groups.values():
            if len(group) < 2:
                continue
            tick_groups += 1
            scorers = [p for p in group if p.scoring]
            if len(scorers) >= 2:
                multi_score_groups += 1
            if len({p.side for p in scorers}) > 1:
                both_side_groups += 1
                both_side_games.add(game_id)
                if has_order_index:
                    by_gpn = [p.side for p in sorted(scorers, key=lambda p: p.gpn)]
                    by_index = [p.side for p in sorted(scorers, key=lambda p: p.order_index or 0)]
                    if by_gpn != by_index:
                        ambiguous_games.add(game_id)

    scope_ids = {g for g, meta in games.items() if _in_scope(meta)}
    present = set(pq.read_schema(path).names)
    excluded = {
        group: [c for c in group_columns if c in present]
        for group, group_columns in EXCLUDED_PLAY_COLUMNS.items()
    }
    metrics: dict[str, object] = {
        "rows": rows,
        "games": len(by_game),
        "seasons": _counter_dict(seasons),
        "games_by_season_type": {k: len(v) for k, v in sorted(games_by_type.items())},
        "duplicate_game_play_id_rows": sum(n - 1 for n in seen_ids.values() if n > 1),
        "duplicate_game_play_number_rows": sum(n - 1 for n in seen_gpn.values() if n > 1),
        "game_play_number_contiguous_games": contiguous,
        "order_checks": {label: _counter_dict(counts) for label, counts in clean.items()},
        "scoring_sequence_differs_gpn_vs_order_index": sorted(sequence_disagreements),
        "clock_rows_by_form": _counter_dict(clock_rows),
        "clock_distinct_by_form": {k: len(v) for k, v in sorted(clock_values.items())},
        "clock_unparsed_examples": unparsed,
        "clock_out_of_period_range_rows": out_of_range,
        "scoring_rows_by_value": _counter_dict(scoring_values),
        "nonscoring_rows_with_nonzero_value": nonscoring_nonzero,
        "scoring_rows_without_home_or_away_team": scoring_unmapped,
        "kinds_with_control_characters": sorted(repr(k) for k in control_kinds)[:10],
        "null_team_by_kind": _counter_dict(Counter(dict(null_team_kinds.most_common(12)))),
        "same_clock_groups": tick_groups,
        "same_clock_groups_with_multiple_scores": multi_score_groups,
        "same_clock_groups_scoring_both_sides": both_side_groups,
        "games_with_same_clock_scoring_both_sides": len(both_side_games),
        "games_with_opposite_side_order_disagreement": sorted(ambiguous_games),
        "scope_games_with_opposite_side_order_disagreement": sorted(ambiguous_games & scope_ids),
        "end_game_rows_per_game": _counter_dict(Counter(end_game.get(g, 0) for g in by_game)),
        "games_with_extra_end_game_rows": sorted(g for g, n in end_game.items() if n > 1),
        "excluded_columns_present": excluded,
    }
    findings = []
    seq_clean = clean["sequence_number"]["clean"]
    if seq_clean < len(by_game):
        findings.append(
            f"sequence_number is not a usable order: only {seq_clean}/{len(by_game)} games keep "
            "clocks monotone when sorted by it."
        )
    if has_order_index:
        findings.append(
            f"game_play_number and order_index both keep clocks monotone in "
            f"{clean['game_play_number']['clean']}/{clean['order_index']['clean']} games; they "
            f"differ on the scoring sequence in {_games(len(sequence_disagreements))} and on "
            f"opposite-side order at one clock in {_games(len(ambiguous_games))}."
        )
    if clock_values.get("0:S.f"):
        findings.append(
            "clocks under ten seconds use an unpadded form such as 0:3.1 (0:S.f), which the "
            "clock parser accepts."
        )
    if control_kinds:
        examples = ", ".join(sorted(repr(k) for k in control_kinds)[:3])
        findings.append(
            f"{len(control_kinds)} event type text(s) contain control characters ({examples}); "
            "whitespace is normalised before a type is matched."
        )
    if nonscoring_nonzero:
        findings.append(f"{nonscoring_nonzero} non-scoring rows carry a nonzero score_value.")
    if both_side_groups:
        findings.append(
            f"{both_side_groups} same-clock groups in {len(both_side_games)} games contain "
            "scoring by both teams; their order needs a defensible source before NEXT settlement."
        )
    if end_game and any(n > 1 for n in end_game.values()):
        findings.append("some games carry more than one End Game row; treat it as evidence only.")
    return by_game, metrics, findings


def _games(count: int) -> str:
    return f"{count} game" if count == 1 else f"{count} games"


def _reconcile(
    games: Mapping[str, _Game], plays: Mapping[str, list[_Play]]
) -> tuple[dict[str, object], list[str]]:
    schedule_ids, play_ids = set(games), set(plays)
    finals_ok, periods_ok, markers_ok = [], [], []
    mismatches: list[str] = []
    for game_id in sorted(schedule_ids & play_ids):
        game = games[game_id]
        totals = {"H": 0, "A": 0}
        by_period: dict[int, dict[str, int]] = defaultdict(lambda: {"H": 0, "A": 0})
        end_periods = 0
        for play in plays[game_id]:
            if play.scoring and play.side in totals:
                totals[play.side] += play.points
                by_period[play.period][play.side] += play.points
            if play.kind == "End Period":
                end_periods += 1
        final = totals["H"] == game.home_total and totals["A"] == game.away_total
        lines_ok = False
        if game.home_lines is not None and game.away_lines is not None:
            count = len(game.home_lines)
            home = tuple(by_period[p]["H"] for p in range(1, count + 1))
            away = tuple(by_period[p]["A"] for p in range(1, count + 1))
            lines_ok = (
                home == game.home_lines
                and away == game.away_lines
                and set(by_period) <= set(range(1, count + 1))
            )
            if end_periods == count:
                markers_ok.append(game_id)
        if final:
            finals_ok.append(game_id)
        if lines_ok:
            periods_ok.append(game_id)
        if not (final and lines_ok):
            mismatches.append(game_id)
    joined = len(schedule_ids & play_ids)
    scope = {g for g, meta in games.items() if _in_scope(meta)} & play_ids
    metrics: dict[str, object] = {
        "joined_games": joined,
        "plays_without_schedule": sorted(play_ids - schedule_ids)[:10],
        "schedule_without_plays": sorted(schedule_ids - play_ids)[:10],
        "final_totals_exact": len(finals_ok),
        "period_increments_exact": len(periods_ok),
        "end_period_rows_equal_periods": len(markers_ok),
        "mismatched_games": mismatches[:10],
        "scope_games_with_plays": len(scope),
        "scope_games_exact": len(scope & set(finals_ok) & set(periods_ok)),
    }
    findings = [
        "Reconciliation compares plays with the schedule from the same publisher; agreement "
        "checks the mapping, not the absence of missing plays. Demo games still need an "
        "independent game book."
    ]
    return metrics, findings


def _sample_rows(path: Path, game_id: str, limit: int = 6) -> list[dict[str, object]]:
    raw_id: object = int(game_id) if game_id.isdigit() else game_id
    present = set(pq.read_schema(path).names)
    columns = [c for c in ("game_id", *SAMPLE_COLUMNS) if c in present]
    table = pq.read_table(path, columns=columns, filters=[("game_id", "==", raw_id)])
    rows = table.to_pylist()
    rows.sort(key=lambda r: r["game_play_number"])  # type: ignore[arg-type,return-value]
    return [{k: v for k, v in row.items() if k != "game_id"} for row in rows[:limit]]


def profile_season(
    provider: str,
    season: int,
    *,
    paths: ArchivePaths,
    clock: Clock | None = None,
    sample_game: str | None = None,
) -> Profile:
    """Verify the locked files offline, then profile them. Nothing is changed or downloaded."""
    outcomes = fetch_locked(provider, season, mode="offline", paths=paths, clock=clock)
    return profile_files(
        provider, season, {o.role: o.path for o in outcomes}, sample_game=sample_game
    )


def profile_files(
    provider: str, season: int, files: Mapping[str, Path], *, sample_game: str | None = None
) -> Profile:
    """Profile one season's schedule and plays files that are already on disk."""
    file_profiles = []
    drift: list[str] = []
    for role in ROLES:
        path = files[role]
        summary = inspect_parquet(path)
        sha256, size = _hash_file(path)
        file_profiles.append(
            FileProfile(
                role=role,
                filename=path.name,
                sha256=sha256,
                size=size,
                rows=summary.rows,
                row_groups=summary.row_groups,
                schema_fingerprint=summary.schema_fingerprint,
                fields=_field_profiles(path, summary.rows),
            )
        )
        drift.extend(_column_drift(provider, role, pq.read_schema(path)))

    metrics: dict[str, object] = {}
    findings: list[str] = []
    if provider != "espn":
        findings.append(
            "Stats files receive a generic profile only. Their mapping stays gated until the "
            "fallback is activated in the decision log."
        )
    elif drift:
        findings.append("Required ESPN columns are missing or retyped; mapping work must stop.")
    else:
        games, schedule_metrics, schedule_findings = _schedule_probe(files["schedule"])
        plays, play_metrics, play_findings = _plays_probe(files["plays"], games)
        reconcile_metrics, reconcile_findings = _reconcile(games, plays)
        scope = sorted(
            (g for g in games.values() if _in_scope(g) and g.game_id in plays),
            key=lambda g: (g.tip or datetime.max.replace(tzinfo=UTC), g.game_id),
        )
        chosen = sample_game or (scope[0].game_id if scope else None)
        if chosen is not None and chosen not in plays:
            raise InvalidRequestError(f"game {chosen} is not in the {season} plays file")
        metrics = {
            "schedule": schedule_metrics,
            "plays": play_metrics,
            "reconciliation": reconcile_metrics,
            "sample": {
                "game_id": chosen,
                "rows": _sample_rows(files["plays"], chosen) if chosen else [],
            },
        }
        findings = schedule_findings + play_findings + reconcile_findings

    return Profile(
        provider=provider,
        season=season,
        files=tuple(file_profiles),
        metrics=metrics,
        findings=tuple(findings),
        drift=tuple(drift),
    )


def save_profile(profile: Profile, paths: ArchivePaths) -> Path:
    destination = paths.profiles / f"{profile.provider}_{profile.season}.json"
    _atomic_write_text(destination, _canonical_json(asdict(profile)))
    return destination


def period_rows(
    provider: str,
    season: int,
    game_id: str,
    period: int,
    *,
    paths: ArchivePaths,
    clock: Clock | None = None,
) -> list[dict[str, object]]:
    """Every play of one period in ``game_play_number`` order with a locally folded score."""
    if provider != "espn":
        raise InvalidRequestError("period listings are available for ESPN files only")
    if not game_id.isdigit() or not 1 <= period <= 9:
        raise InvalidRequestError("use GAME:PERIOD with a numeric ESPN game id and period 1-9")
    outcomes = {
        o.role: o for o in fetch_locked(provider, season, mode="offline", paths=paths, clock=clock)
    }
    path = outcomes["plays"].path
    present = set(pq.read_schema(path).names)
    wanted = [
        "game_play_number",
        "order_index",
        "sequence_number",
        "period_number",
        "clock_display_value",
        "type_text",
        "scoring_play",
        "score_value",
        "team_id",
        "home_team_id",
        "away_team_id",
    ]
    table = pq.read_table(
        path, columns=[c for c in wanted if c in present], filters=[("game_id", "==", int(game_id))]
    )
    rows = sorted(table.to_pylist(), key=lambda r: r["game_play_number"])  # type: ignore[arg-type,return-value]
    if not rows:
        raise InvalidRequestError(f"game {game_id} is not in the {season} plays file")
    home = away = 0
    listing = []
    previous_clock: tuple[int, str] | None = None
    for row in rows:
        team = _text_id(row["team_id"])
        side = (
            "H"
            if team is not None and team == _text_id(row["home_team_id"])
            else "A"
            if team is not None and team == _text_id(row["away_team_id"])
            else "-"
        )
        if row["scoring_play"]:
            if side == "H":
                home += int(row["score_value"])  # type: ignore[call-overload]
            elif side == "A":
                away += int(row["score_value"])  # type: ignore[call-overload]
        if row["period_number"] != period:
            previous_clock = (row["period_number"], row["clock_display_value"])  # type: ignore[assignment]
            continue
        tick = (row["period_number"], row["clock_display_value"])
        listing.append(
            {
                "gpn": row["game_play_number"],
                "order_index": row.get("order_index"),
                "sequence": row["sequence_number"],
                "clock": row["clock_display_value"],
                "same_clock": tick == previous_clock,
                "kind": " ".join(str(row["type_text"]).split()),
                "side": side,
                "points": row["score_value"] if row["scoring_play"] else 0,
                "score": f"{home}-{away}",
            }
        )
        previous_clock = tick  # type: ignore[assignment]
    return listing


# --------------------------------------------------------------------------------------------
# Report formatting
# --------------------------------------------------------------------------------------------


def _fmt(n: object) -> str:
    return f"{n:,}" if isinstance(n, int) else str(n)


def format_profile(profile: Profile) -> list[str]:
    """Compact, human-readable summary of a saved profile."""
    lines = [f"inspect {profile.provider} {profile.season}", "files"]
    for f in profile.files:
        lines.append(
            f"  {f.role:<9} {f.filename}  {_fmt(f.rows)} rows  {len(f.fields)} fields  "
            f"{_fmt(f.size)} B"
        )
        lines.append(f"            sha256 {f.sha256}")
        lines.append(f"            schema {f.schema_fingerprint}")
    m = profile.metrics
    if m:
        s, p, r = m["schedule"], m["plays"], m["reconciliation"]  # type: ignore[index]
        lines += [
            "schedule",
            f"  games {s['games']}  season_type {s['season_types']}  completed {s['completed']}",
            f"  codes by season_type {s['game_codes_by_season_type']}",
            f"  regular-season scope (type 2, STD) {s['regular_season_scope_games']} games, "
            f"{s['regular_season_scope_overtime_games']} with overtime; excluded within type 2: "
            f"{s['excluded_from_scope_within_regular_type'] or 'none'}",
            f"  period scores parsed {s['linescores_parsed']}/{s['games']}  "
            f"sums match totals {s['linescore_sums_match_totals']}  "
            f"periods {s['linescore_period_counts']}",
            "plays",
            f"  games {p['games']}  rows {_fmt(p['rows'])}  duplicates (game,id) "
            f"{p['duplicate_game_play_id_rows']}  (game,game_play_number) "
            f"{p['duplicate_game_play_number_rows']}",
            f"  order checks {p['order_checks']}",
            f"  clocks {p['clock_rows_by_form']}  distinct {p['clock_distinct_by_form']}  "
            f"unparsed examples {p['clock_unparsed_examples'] or 'none'}",
            f"  scoring rows by value {p['scoring_rows_by_value']}  non-scoring with value "
            f"{p['nonscoring_rows_with_nonzero_value']}  unmapped scorer "
            f"{p['scoring_rows_without_home_or_away_team']}",
            f"  same-clock scoring by both sides: {p['same_clock_groups_scoring_both_sides']} "
            f"groups in {p['games_with_same_clock_scoring_both_sides']} games; order "
            f"disagreement in {p['games_with_opposite_side_order_disagreement'] or 'none'}",
            f"  End Game rows per game {p['end_game_rows_per_game']}  extra in "
            f"{p['games_with_extra_end_game_rows'] or 'none'}",
            "reconciliation (same publisher)",
            f"  joined {r['joined_games']}  orphan plays {len(r['plays_without_schedule'])}  "
            f"orphan schedule {len(r['schedule_without_plays'])}",
            f"  finals exact {r['final_totals_exact']}  periods exact "
            f"{r['period_increments_exact']}  End Period == periods "
            f"{r['end_period_rows_equal_periods']}  scope exact {r['scope_games_exact']}/"
            f"{r['scope_games_with_plays']}",
            "excluded columns present: "
            + ", ".join(
                f"{group} {len(cols)}" for group, cols in p["excluded_columns_present"].items()
            ),
        ]
        sample = m["sample"]  # type: ignore[index]
        if sample["rows"]:
            lines.append(f"first rows of game {sample['game_id']} (approved columns)")
            for row in sample["rows"]:
                lines.append("  " + "  ".join(f"{k}={v}" for k, v in row.items()))
    if profile.findings:
        lines.append("findings")
        lines += [f"  - {finding}" for finding in profile.findings]
    if profile.drift:
        lines.append("schema drift (mapping must stop)")
        lines += [f"  ! {item}" for item in profile.drift]
    return lines


def format_period(game_id: str, period: int, rows: Sequence[Mapping[str, object]]) -> list[str]:
    lines = [
        f"game {game_id} period {period}: {len(rows)} rows in game_play_number order "
        "(= marks a repeated clock; score is folded locally, not read from the file)",
        f"  {'gpn':>4} {'oi':>4} {'seq':>4} {'clock':>6}   {'side':<4} {'pts':>3} "
        f"{'score':>7}  kind",
    ]
    for row in rows:
        lines.append(
            f"  {row['gpn']!s:>4} {row['order_index']!s:>4} {row['sequence']!s:>4} "
            f"{row['clock']!s:>6} {'=' if row['same_clock'] else ' '} {row['side']!s:<4} "
            f"{row['points']!s:>3} {row['score']!s:>7}  {row['kind']}"
        )
    return lines
