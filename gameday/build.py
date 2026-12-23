"""Offline pipeline: provider rows in, verified snapshot and audit evidence out.

Invariants:
- Every scheduled game is accounted for. Exclusions are counted before anything is dropped.
- Earlier-game form uses the schedule only and is computed separately from replay eligibility,
  so a quarantined play stream does not silently change another game's preview.
- Outcomes may decide admission, never selection: no game is chosen for its margin, drama,
  number of questions or model score.
- A public bundle is written to a fresh database from an allowlist. A private database is never
  copied and trimmed.
- The builder writes only where it is told, and a failed run leaves earlier files untouched.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gameday.audit import AuditRecord, admission, check_schedule, reference_problems
from gameday.domain import MAX_EVENTS, RULES_VERSION, SCHEMA_VERSION, Event
from gameday.normalize import Problem, ProblemCode, ordered_events, with_final
from gameday.preview import GameResult, Preview, freeze_preview
from gameday.providers import Candidate, GameMeta, Reference
from gameday.store import (
    BuildInfo,
    BundleDescriptor,
    GameRow,
    SnapshotError,
    SnapshotStore,
    TeamRow,
    build_db,
    open_bundle,
    sha256_file,
    write_descriptor,
)

__all__ = [
    "MAX_PUBLIC_BYTES",
    "MAX_PUBLIC_GAMES",
    "PUBLIC_CHANNELS",
    "Allowlist",
    "BuildError",
    "BuildSummary",
    "build_snapshot",
    "descriptor_path",
    "earlier_results",
    "export_bundle",
    "read_allowlist",
]

MAX_PUBLIC_BYTES = 5 * 1024 * 1024
MAX_PUBLIC_GAMES = 5
PUBLIC_CHANNELS = ("display", "api", "text_export", "redistribution")


class BuildError(Exception):
    """The pipeline cannot produce a trustworthy snapshot."""


class SourceProvider(Protocol):
    """What the builder needs from a provider adapter."""

    name: str

    def games(self) -> Iterable[tuple[GameMeta, Reference]]: ...

    def plays(self, game_id: str) -> Iterable[Candidate]: ...


@dataclass(frozen=True, slots=True)
class BuildSummary:
    """Counts for the whole schedule, before and after exclusions."""

    snapshot: str
    provider: str
    scheduled: int
    in_scope: int
    admitted: int
    excluded: dict[str, int]
    excluded_in_scope: dict[str, int]
    events: int
    counts: dict[str, int]
    logical_sha256: str
    db_sha256: str
    db_bytes: int
    output: str
    audit: str | None

    def to_json(self) -> dict[str, object]:
        return {name: getattr(self, name) for name in self.__slots__}


def descriptor_path(database: Path) -> Path:
    """``season.sqlite`` is described by ``season.json`` beside it."""
    return database.with_suffix(".json")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as out:
            out.write(text)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def earlier_results(games: Iterable[tuple[GameMeta, Reference]]) -> list[GameResult]:
    """Regular-season schedule entries for pregame form. Unverified ones keep zero totals."""
    results = []
    for meta, reference in games:
        if not meta.regular or meta.tip_utc is None:
            continue
        verified = not reference_problems(reference)
        results.append(
            GameResult(
                game_id=meta.game_id,
                league=meta.league,
                season=meta.season,
                tip_utc=meta.tip_utc,
                home_id=meta.home_id,
                away_id=meta.away_id,
                home_total=reference.home_total if verified else 0,
                away_total=reference.away_total if verified else 0,
                verified=verified,
            )
        )
    return results


def _out_of_scope(meta: GameMeta, reference: Reference, problems: Sequence[Problem]) -> AuditRecord:
    return AuditRecord(
        game_id=meta.game_id,
        provider_game_id=meta.provider_game_id,
        game_type=meta.game_type,
        tip_utc=meta.tip_utc,
        admitted=False,
        problems=tuple(problems),
        reference_status=reference.status,
        reference_home=reference.home_periods,
        reference_away=reference.away_periods,
        reference_total=(reference.home_total, reference.away_total),
    )


def _game_row(meta: GameMeta) -> GameRow:
    if meta.tip_utc is None:
        raise BuildError(f"{meta.game_id} has no tip time")
    return GameRow(
        id=meta.game_id,
        league=meta.league,
        season=meta.season,
        tip_utc=meta.tip_utc,
        home=TeamRow(meta.home_id, meta.home_name, meta.home_short),
        away=TeamRow(meta.away_id, meta.away_name, meta.away_short),
        neutral=meta.neutral,
    )


def _teams(games: Sequence[GameRow]) -> list[TeamRow]:
    teams: dict[str, TeamRow] = {}
    for game in games:
        for team in (game.home, game.away):
            if teams.setdefault(team.id, team) != team:
                raise BuildError(f"team {team.id} appears under two names")
    return list(teams.values())


def build_snapshot(
    provider: SourceProvider,
    output: Path,
    *,
    snapshot: str,
    attribution: str,
    display_mode: str,
    channels: Sequence[str],
    audit_path: Path | None = None,
    source_sha256: Sequence[str] = (),
) -> BuildSummary:
    """Audit every scheduled game and write the admitted ones as one snapshot."""
    schedule = list(provider.games())
    if not schedule:
        raise BuildError("the provider has no schedule")
    seen = Counter(meta.game_id for meta, _ in schedule)
    results = earlier_results(schedule)

    records: list[AuditRecord] = []
    rows: list[GameRow] = []
    streams: list[tuple[Event, ...]] = []
    previews: dict[str, Preview] = {}
    totals: Counter[str] = Counter()
    for meta, reference in schedule:
        problems = check_schedule(meta)
        if seen[meta.game_id] > 1:
            problems.append(Problem(ProblemCode.DUPLICATE_GAME, "the schedule repeats this game"))
        if problems:
            records.append(_out_of_scope(meta, reference, problems))
            continue
        game = ordered_events(
            meta.game_id,
            provider.plays(meta.game_id),
            home_id=meta.home_id,
            away_id=meta.away_id,
        )
        record = admission(meta, reference, game)
        records.append(record)
        totals.update({k: v for k, v in game.counts.items() if v})
        if not record.admitted:
            continue
        row = _game_row(meta)
        rows.append(row)
        streams.append(with_final(game.events))
        previews[row.id] = freeze_preview(
            league=row.league,
            season=row.season,
            tip_utc=row.tip_utc,
            home_id=row.home.id,
            away_id=row.away.id,
            results=results,
        )
    if audit_path is not None:
        _write_audit(audit_path, snapshot, records, previews)
    if not rows:
        leading = Counter(code for r in records for code in r.codes).most_common(3)
        raise BuildError(f"no game passed the audit; leading reasons: {leading}")

    info = BuildInfo(snapshot, provider.name, attribution, display_mode)
    logical = build_db(output, info, _teams(rows), rows, streams, previews)
    descriptor = BundleDescriptor(
        snapshot=snapshot,
        schema_v=SCHEMA_VERSION,
        rules_v=RULES_VERSION,
        mode=display_mode,  # type: ignore[arg-type]
        provider=provider.name,  # type: ignore[arg-type]
        db_sha256=sha256_file(output),
        logical_sha256=logical,
        games=sorted(row.id for row in rows),
        attribution=attribution,
        allowed_channels=list(channels),  # type: ignore[arg-type]
        source_sha256=sorted(source_sha256),
    )
    write_descriptor(descriptor_path(output), descriptor)

    in_scope = {meta.game_id for meta, _ in schedule if meta.regular}
    excluded = [r for r in records if not r.admitted]
    return BuildSummary(
        snapshot=snapshot,
        provider=provider.name,
        scheduled=len(schedule),
        in_scope=len(in_scope),
        admitted=len(rows),
        excluded=_by_leading_code(excluded),
        excluded_in_scope=_by_leading_code(r for r in excluded if r.game_id in in_scope),
        events=sum(len(stream) for stream in streams),
        counts=dict(sorted(totals.items())),
        logical_sha256=logical,
        db_sha256=descriptor.db_sha256,
        db_bytes=output.stat().st_size,
        output=str(output),
        audit=str(audit_path) if audit_path is not None else None,
    )


def _by_leading_code(records: Iterable[AuditRecord]) -> dict[str, int]:
    """Each rejected game counted once, under its first recorded reason."""
    return dict(sorted(Counter(record.codes[0] for record in records).items()))


def _write_audit(
    path: Path, snapshot: str, records: Sequence[AuditRecord], previews: dict[str, Preview]
) -> None:
    lines = []
    for record in sorted(records, key=lambda r: r.game_id):
        document = {"snapshot": snapshot, **record.to_json()}
        preview = previews.get(record.game_id)
        if preview is not None:
            document["history"] = {key: list(ids) for key, ids in preview.sources}
        lines.append(json.dumps(document, sort_keys=True, ensure_ascii=False))
    _write_text(path, "\n".join(lines) + "\n")


# --------------------------------------------------------------------------------------------
# Public export
# --------------------------------------------------------------------------------------------


class Allowlist(BaseModel):
    """The owner's written approval to publish specific games from one specific snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    allowlist_v: int = Field(ge=1, le=1)
    snapshot: str
    db_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    games: list[str] = Field(min_length=1, max_length=MAX_PUBLIC_GAMES)
    channels: list[str] = Field(min_length=1)
    reviewer_reference: str = Field(min_length=3, max_length=200)
    expires_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


def read_allowlist(path: Path) -> Allowlist:
    try:
        return Allowlist.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BuildError(f"allowlist {path.name} does not exist") from None
    except (OSError, UnicodeDecodeError, ValidationError):
        raise BuildError(f"allowlist {path.name} is not valid") from None


def export_bundle(
    source: Path,
    allowlist: Allowlist,
    output: Path,
    *,
    snapshot: str,
    today: date | None = None,
    announce: Callable[[str], None] = lambda _text: None,
) -> BuildSummary:
    """Write only the approved games to a fresh public database.

    Provider play identifiers are replaced by neutral keys; player and wall-clock fields stay
    empty. The new file is verified as a public bundle before the caller sees a summary.
    """
    today = today if today is not None else datetime.now(UTC).date()
    missing = [c for c in PUBLIC_CHANNELS if c not in allowlist.channels]
    if missing:
        raise BuildError(f"the allowlist does not approve: {', '.join(missing)}")
    if date.fromisoformat(allowlist.expires_on) < today:
        raise BuildError(f"the allowlist expired on {allowlist.expires_on}")
    if sha256_file(source) != allowlist.db_sha256:
        raise BuildError("the allowlist was written for a different snapshot file")
    store = SnapshotStore(source)
    info = store.info()
    if info.snapshot != allowlist.snapshot:
        raise BuildError("the allowlist names a different snapshot")
    if snapshot == info.snapshot:
        raise BuildError("a public bundle needs its own snapshot name")
    catalog = {game.id: game for game in store.list_games()}
    unknown = sorted(set(allowlist.games) - set(catalog))
    if unknown:
        raise BuildError(f"not in the snapshot: {', '.join(unknown)}")

    rows = [catalog[game_id] for game_id in sorted(set(allowlist.games))]
    streams, previews = [], {}
    for row in rows:
        events = store.read_range(row.id, 0, MAX_EVENTS)
        streams.append(
            tuple(
                replace(e, source_key=f"e{e.seq}", player=None, observed_utc=None) for e in events
            )
        )
        stored = store.get_preview(row.id)
        if stored is None:
            raise SnapshotError(f"{row.id} has no preview")
        previews[row.id] = stored[1]
        announce(f"exporting {row.id}: {len(events)} events")

    public = BuildInfo(snapshot, info.provider, info.attribution, info.display_mode)
    logical = build_db(output, public, _teams(rows), rows, streams, previews)
    size = output.stat().st_size
    if size > MAX_PUBLIC_BYTES:
        output.unlink()
        raise BuildError(f"the public database is {size} bytes, above {MAX_PUBLIC_BYTES}")
    descriptor = BundleDescriptor(
        snapshot=snapshot,
        schema_v=SCHEMA_VERSION,
        rules_v=RULES_VERSION,
        mode=info.display_mode,  # type: ignore[arg-type]
        provider=info.provider,  # type: ignore[arg-type]
        db_sha256=sha256_file(output),
        logical_sha256=logical,
        games=sorted(row.id for row in rows),
        attribution=info.attribution,
        allowed_channels=sorted(set(allowlist.channels) - {"local"}),  # type: ignore[arg-type]
        expires_on=allowlist.expires_on,
    )
    write_descriptor(descriptor_path(output), descriptor)
    open_bundle(
        output, descriptor_path(output), mode=info.display_mode, channel="display", today=today
    )
    return BuildSummary(
        snapshot=snapshot,
        provider=info.provider,
        scheduled=len(rows),
        in_scope=len(rows),
        admitted=len(rows),
        excluded={},
        excluded_in_scope={},
        events=sum(len(stream) for stream in streams),
        counts={},
        logical_sha256=logical,
        db_sha256=descriptor.db_sha256,
        db_bytes=size,
        output=str(output),
        audit=None,
    )
