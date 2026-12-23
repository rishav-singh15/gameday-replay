"""Offline command-line tool for GameDay.

Run from the repository root:

    uv run --frozen --extra api python -m gameday.cli <command> [options]

Each command validates its arguments, prints one readable summary and saves detailed private
JSON under ``data/private`` where appropriate. Only this tool can select a private path; the
public app accepts preset bundle names.

Exit codes: 0 success, 2 invalid input, 3 unavailable or unapproved source, 4 integrity failure,
5 benchmark or release gate failure. A failed command leaves the last approved artifact intact.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from gameday import __version__
from gameday.build import (
    BuildError,
    BuildSummary,
    build_snapshot,
    descriptor_path,
    export_bundle,
    read_allowlist,
)
from gameday.config import DATA_DIR, PRIVATE_DIR, REPO_ROOT
from gameday.preview import rank_key
from gameday.providers import PROVIDERS, ROLES, ProviderError
from gameday.providers.archive import (
    ATTRIBUTION,
    USES,
    ArchiveError,
    ArchivePaths,
    Clock,
    HttpClient,
    InvalidRequestError,
    RightsRecord,
    SystemClock,
    Transport,
    UrllibTransport,
    fetch_locked,
    format_period,
    format_profile,
    parse_seasons,
    period_rows,
    profile_season,
    read_lock,
    read_rights,
    record_rights,
    require_rights,
    save_profile,
)
from gameday.store import SnapshotError, SnapshotStore, open_bundle, read_descriptor

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_UNAVAILABLE = 3
EXIT_INTEGRITY = 4
EXIT_GATE = 5
FIXTURE_SOURCE = REPO_ROOT / "tests" / "fixtures" / "games.json"
SYNTHETIC_CHANNELS = ("display", "api", "text_export", "screenshots", "video", "redistribution")
HISTORICAL_ATTRIBUTION = (
    f"{ATTRIBUTION}. Upstream data originates with ESPN; transformed by GameDay."
)


@dataclass(frozen=True, slots=True)
class Context:
    """Everything a command may touch. Tests replace the outside world here."""

    paths: ArchivePaths
    clock: Clock
    transport: Transport | None
    out: TextIO
    launch: Callable[[Sequence[str]], int]

    def say(self, text: str = "") -> None:
        print(text, file=self.out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gameday.cli",
        description="GameDay offline tools: data, snapshots, checks and local viewing.",
    )
    parser.add_argument("--version", action="version", version=f"gameday {__version__}")
    parser.add_argument(
        "--private-dir",
        type=Path,
        default=PRIVATE_DIR,
        help="private data directory (default: data/private in this checkout)",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    _add_data_commands(commands)
    _add_snapshot_commands(commands)
    _add_check_commands(commands)
    return parser


def _add_data_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    rights = commands.add_parser(
        "rights", help="record or show the owner's basis for each use of a provider's data"
    )
    rights.add_argument("--show", action="store_true", help="list recorded rights and exit")
    rights.add_argument("--provider", choices=PROVIDERS)
    rights.add_argument("--use", choices=USES)
    rights.add_argument("--status", choices=("unknown", "allowed", "prohibited"))
    rights.add_argument("--seasons", help="scope, e.g. 2025 or 2019-2025")
    rights.add_argument("--basis", help="where the permission comes from (10-500 characters)")
    rights.add_argument("--reviewer", help="who made the decision (kept private)")
    rights.add_argument("--territory", default="unspecified")
    rights.add_argument("--expires", help="YYYY-MM-DD after which the basis no longer applies")
    rights.add_argument("--next-check", help="YYYY-MM-DD for the next review")
    rights.set_defaults(run=_cmd_rights)

    fetch = commands.add_parser("fetch", help="download and lock, or verify, one season")
    fetch.add_argument("--provider", choices=PROVIDERS, required=True)
    fetch.add_argument("--season", type=int, required=True)
    mode = fetch.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record-lock", action="store_true", help="resolve, download and lock")
    mode.add_argument("--locked", action="store_true", help="serve only the locked bytes")
    fetch.add_argument("--offline", action="store_true", help="with --locked: no network at all")
    fetch.add_argument(
        "--accept-change",
        action="store_true",
        help="with --record-lock: replace a locked asset that changed upstream, after review",
    )
    fetch.set_defaults(run=_cmd_fetch)

    inspect = commands.add_parser(
        "inspect", help="profile one locked season, or list a snapshot in pregame order"
    )
    inspect.add_argument("--provider", choices=PROVIDERS)
    inspect.add_argument("--season", type=int)
    inspect.add_argument("--sample-game", help="game id for the six-row sample")
    inspect.add_argument(
        "--show-period", metavar="GAME:PERIOD", help="also list every play of one period"
    )
    inspect.add_argument("--snapshot", type=Path, help="list this snapshot's audited games")
    inspect.add_argument(
        "--freeze",
        type=int,
        metavar="N",
        help="with --snapshot: save the first N games as the featured choice, before watching",
    )
    inspect.set_defaults(run=_cmd_inspect)


def _add_snapshot_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    fixture = commands.add_parser("fixture", help="build the fictional public bundle, offline")
    fixture.add_argument("--output", type=Path, default=DATA_DIR / "demo.sqlite")
    fixture.add_argument("--source", type=Path, default=FIXTURE_SOURCE)
    fixture.add_argument("--snapshot-id", default="demo1")
    fixture.set_defaults(run=_cmd_fixture)

    build = commands.add_parser("build", help="audit one locked season into a private snapshot")
    build.add_argument("--provider", choices=PROVIDERS, required=True)
    build.add_argument("--season", type=int, required=True)
    build.add_argument(
        "--locked", action="store_true", required=True, help="required: use the lock"
    )
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--snapshot-id")
    build.set_defaults(run=_cmd_build)

    history = commands.add_parser("history", help="build one private snapshot per locked season")
    history.add_argument("--provider", choices=PROVIDERS, required=True)
    history.add_argument("--start", type=int, required=True)
    history.add_argument("--end", type=int, required=True)
    history.add_argument(
        "--reuse-locked",
        action="store_true",
        help="keep verified files; fetch only what is missing",
    )
    history.set_defaults(run=_cmd_history)

    export = commands.add_parser(
        "export", help="write approved games from a private snapshot into a public bundle"
    )
    export.add_argument("--snapshot", type=Path, required=True)
    export.add_argument("--allowlist", type=Path, required=True)
    export.add_argument("--output", type=Path, default=DATA_DIR / "demo.sqlite")
    export.add_argument("--snapshot-id", default="demo2")
    export.set_defaults(run=_cmd_export)

    serve = commands.add_parser(
        "serve-local", help="open a private snapshot in the dashboard on this computer only"
    )
    serve.add_argument("--snapshot", type=Path, required=True)
    serve.add_argument("--port", type=int, default=8501)
    serve.set_defaults(run=_cmd_serve_local)


def _add_check_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    evaluate = commands.add_parser(
        "evaluate", help="compare a private snapshot with an independent scan of its source"
    )
    evaluate.add_argument("--snapshot", type=Path, required=True)
    evaluate.add_argument("--seed", type=int, default=173)
    evaluate.set_defaults(run=_cmd_evaluate)

    benchmark = commands.add_parser("benchmark", help="time the engine, the drafts and the API")
    benchmark.add_argument("--bundle", type=Path, default=DATA_DIR / "demo.sqlite")
    benchmark.add_argument("--repeats", type=int, default=100)
    benchmark.set_defaults(run=_cmd_benchmark)

    study = commands.add_parser(
        "study", help="run the probability study (needs the ml extra and private history)"
    )
    study.add_argument("--seed", type=int, default=173)
    stage = study.add_mutually_exclusive_group(required=True)
    stage.add_argument("--through", type=int, metavar="2024", help="fit, select and calibrate")
    stage.add_argument("--sealed-test", type=int, metavar="2025", help="score once, then close")
    study.set_defaults(run=_cmd_study)

    verify = commands.add_parser("verify-release", help="check everything that would be published")
    verify.add_argument("--bundle", type=Path, default=DATA_DIR / "demo.sqlite")
    verify.add_argument(
        "--denylist", type=Path, help="private file with one forbidden word or phrase per line"
    )
    verify.set_defaults(run=_cmd_verify_release)

    contract = commands.add_parser("openapi", help="write the public API contract as sorted JSON")
    contract.add_argument("--output", type=Path, default=REPO_ROOT / "docs" / "openapi.json")
    contract.set_defaults(run=_cmd_openapi)


# --------------------------------------------------------------------------------------------
# Data commands
# --------------------------------------------------------------------------------------------


def _cmd_rights(args: argparse.Namespace, ctx: Context) -> int:
    if args.show:
        records = read_rights(ctx.paths.rights)
        if not records:
            ctx.say("no rights recorded")
        for record in records.values():
            ctx.say(
                f"{record.provider:<6} {record.use:<18} {record.status:<10} seasons "
                f"{record.seasons}  reviewed {record.reviewed_on}"
                + (f"  expires {record.expires_on}" if record.expires_on else "")
            )
            ctx.say(f"       basis: {record.basis}")
        return EXIT_OK
    missing = [
        flag
        for flag, value in (
            ("--provider", args.provider),
            ("--use", args.use),
            ("--status", args.status),
            ("--seasons", args.seasons),
            ("--basis", args.basis),
            ("--reviewer", args.reviewer),
        )
        if not value
    ]
    if missing:
        raise InvalidRequestError("recording rights needs " + ", ".join(missing))
    try:
        record = RightsRecord(
            provider=args.provider,
            use=args.use,
            status=args.status,
            seasons=parse_seasons(args.seasons, args.provider),
            basis=args.basis.strip(),
            reviewer=args.reviewer.strip(),
            reviewed_on=ctx.clock.now().date().isoformat(),
            territory=args.territory.strip(),
            expires_on=args.expires,
            next_check=args.next_check,
        )
    except ValueError as exc:
        raise InvalidRequestError(f"invalid rights record: {_short(exc)}") from None
    record_rights(ctx.paths.rights, record)
    ctx.say(
        f"recorded {record.provider} {record.use} = {record.status} for seasons "
        f"{record.seasons} in {ctx.paths.rights}"
    )
    return EXIT_OK


def _cmd_fetch(args: argparse.Namespace, ctx: Context) -> int:
    if args.offline and not args.locked:
        raise InvalidRequestError("--offline requires --locked")
    if args.accept_change and not args.record_lock:
        raise InvalidRequestError("--accept-change requires --record-lock")
    mode = "record" if args.record_lock else "offline" if args.offline else "locked"
    client = None
    if mode != "offline":
        client = HttpClient(
            ctx.transport if ctx.transport is not None else UrllibTransport(), ctx.clock
        )
    outcomes = fetch_locked(
        args.provider,
        args.season,
        mode=mode,
        paths=ctx.paths,
        client=client,
        clock=ctx.clock,
        accept_change=args.accept_change,
    )
    label = {"record": "record-lock", "locked": "locked", "offline": "locked, offline"}[mode]
    ctx.say(f"fetch {args.provider} {args.season} ({label})")
    for outcome in outcomes:
        entry = outcome.entry
        ctx.say(f"  {outcome.role:<9} {entry.filename:<28} {entry.size:>12,} B  {outcome.status}")
        ctx.say(f"            sha256 {entry.sha256}")
        published = "matches" if entry.published_sha256 == entry.sha256 else "not published"
        if entry.published_sha256 and entry.published_sha256 != entry.sha256:
            published = "DIFFERS"
        ctx.say(
            f"            asset {entry.asset_id} updated {entry.asset_updated_at}; "
            f"published digest {published}"
        )
        for note in outcome.notes:
            ctx.say(f"            note: {note}")
    if mode == "record":
        ctx.say(f"lock: {ctx.paths.lock}")
    ctx.say(f"credit: {ATTRIBUTION}")
    return EXIT_OK


def _cmd_inspect(args: argparse.Namespace, ctx: Context) -> int:
    if args.snapshot is not None:
        if args.provider or args.season:
            raise InvalidRequestError("use either --snapshot or --provider with --season")
        return _inspect_snapshot(args, ctx)
    if not args.provider or args.season is None:
        raise InvalidRequestError("inspect needs --provider and --season, or --snapshot")
    if args.freeze is not None:
        raise InvalidRequestError("--freeze needs --snapshot")
    period_request: tuple[str, int] | None = None
    if args.show_period:
        game, _, period = args.show_period.partition(":")
        if not game.isdigit() or not period.isdigit():
            raise InvalidRequestError("--show-period expects GAME:PERIOD, e.g. 401736326:1")
        period_request = (game, int(period))
    profile = profile_season(
        args.provider,
        args.season,
        paths=ctx.paths,
        clock=ctx.clock,
        sample_game=args.sample_game,
    )
    saved = save_profile(profile, ctx.paths)
    for line in format_profile(profile):
        ctx.say(line)
    if period_request is not None:
        rows = period_rows(
            args.provider,
            args.season,
            period_request[0],
            period_request[1],
            paths=ctx.paths,
            clock=ctx.clock,
        )
        for line in format_period(period_request[0], period_request[1], rows):
            ctx.say(line)
    ctx.say(f"profile saved: {saved}")
    return EXIT_INTEGRITY if profile.drift else EXIT_OK


def _inspect_snapshot(args: argparse.Namespace, ctx: Context) -> int:
    """List audited games in pregame matchup order. Results are deliberately not printed."""
    descriptor = read_descriptor(descriptor_path(args.snapshot))
    channel = "local" if "local" in descriptor.allowed_channels else "display"
    store, descriptor = open_bundle(
        args.snapshot,
        descriptor_path(args.snapshot),
        mode=descriptor.mode,
        channel=channel,
        today=ctx.clock.now().date(),
    )
    ranked = []
    for game in store.list_games():
        stored = store.get_preview(game.id)
        if stored is not None:
            ranked.append((rank_key(stored[1], game.tip_utc, game.id), game, stored[1]))
    ranked.sort(key=lambda item: item[0])
    ctx.say(
        f"snapshot {descriptor.snapshot} ({descriptor.mode}, rules {descriptor.rules_v}): "
        f"{len(ranked)} audited games in pregame order"
    )
    ctx.say(f"  db sha256 {descriptor.db_sha256}")
    ctx.say(f"  logical   {descriptor.logical_sha256}")
    ctx.say("  rank  gap   n(h/a)  close  tip (UTC)             game")
    for position, (key, game, preview) in enumerate(ranked[:20], start=1):
        gap = f"{key[1]:.1f}" if key[0] == 0 else "  -"
        ctx.say(
            f"  {position:>4}  {gap:>4}  {preview.home.n}/{preview.away.n}     "
            f"{preview.pair.close if preview.pair else 0:>3}    {game.tip_utc}  {game.id}  "
            f"{game.home.short} v {game.away.short}"
        )
    if len(ranked) > 20:
        ctx.say(f"  ... {len(ranked) - 20} more")
    if args.freeze is not None:
        if not 1 <= args.freeze <= min(5, len(ranked)):
            raise InvalidRequestError("--freeze takes 1 to 5 games")
        target = ctx.paths.private_dir / "featured.json"
        if target.exists():
            raise InvalidRequestError(
                f"{target.name} already exists. A frozen choice is not replaced after the fact."
            )
        document = {
            "frozen_utc": ctx.clock.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "snapshot": descriptor.snapshot,
            "logical_sha256": descriptor.logical_sha256,
            "rule": "smallest gap between recent mean margins, then close meetings, tip, id",
            "games": [
                {
                    "rank": position,
                    "game_id": game.id,
                    "tip_utc": game.tip_utc,
                    "gap": str(key[1]),
                    "features": preview.to_json(),
                }
                for position, (key, game, preview) in enumerate(ranked[: args.freeze], start=1)
            ],
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        ctx.say(f"frozen before watching: {target}")
    return EXIT_OK


# --------------------------------------------------------------------------------------------
# Snapshot commands
# --------------------------------------------------------------------------------------------


def _print_summary(summary: BuildSummary, ctx: Context) -> None:
    ctx.say(
        f"snapshot {summary.snapshot}: {summary.admitted} of {summary.in_scope} in-scope games "
        f"admitted ({summary.scheduled} scheduled), {summary.events:,} events"
    )
    if summary.excluded:
        ctx.say(f"  excluded by first reason: {summary.excluded}")
    if summary.counts:
        ctx.say(f"  counts: {summary.counts}")
    ctx.say(f"  db       {summary.output}  {summary.db_bytes:,} B")
    ctx.say(f"  sha256   {summary.db_sha256}")
    ctx.say(f"  logical  {summary.logical_sha256}")
    if summary.audit:
        ctx.say(f"  audit    {summary.audit}")


def _cmd_fixture(args: argparse.Namespace, ctx: Context) -> int:
    from gameday.providers.fixture import ATTRIBUTION as FICTIONAL
    from gameday.providers.fixture import FixtureProvider

    existing = descriptor_path(args.output)
    if existing.exists() and read_descriptor(existing).mode == "historical":
        raise InvalidRequestError(
            f"{args.output} holds a historical release. Write the fictional bundle to another "
            "path, check it, then replace the release yourself."
        )
    summary = build_snapshot(
        FixtureProvider(args.source),
        args.output,
        snapshot=args.snapshot_id,
        attribution=FICTIONAL,
        display_mode="synthetic",
        channels=SYNTHETIC_CHANNELS,
    )
    _print_summary(summary, ctx)
    ctx.say(f"  {FICTIONAL}")
    return EXIT_OK


def _private_output(path: Path, ctx: Context) -> Path:
    """Private snapshots may only be written inside the private directory."""
    resolved = path.resolve()
    if not resolved.is_relative_to(ctx.paths.private_dir):
        raise InvalidRequestError(f"private snapshots belong under {ctx.paths.private_dir}")
    if resolved.suffix != ".sqlite":
        raise InvalidRequestError("the output file must end in .sqlite")
    return resolved


def _cmd_build(args: argparse.Namespace, ctx: Context) -> int:
    output = _private_output(args.output, ctx)
    summary = build_season(args.provider, args.season, output, args.snapshot_id, ctx)
    _print_summary(summary, ctx)
    ctx.say(f"  credit: {ATTRIBUTION}")
    return EXIT_OK


def build_season(
    provider: str, season: int, output: Path, snapshot_id: str | None, ctx: Context
) -> BuildSummary:
    """Verify the lock offline, then audit and build one season."""
    if provider != "espn":
        raise InvalidRequestError(
            "only ESPN is mapped. The Stats fallback stays closed until the decision log opens it."
        )
    from gameday.providers.espn import EspnProvider

    outcomes = {
        o.role: o
        for o in fetch_locked(provider, season, mode="offline", paths=ctx.paths, clock=ctx.clock)
    }
    return build_snapshot(
        EspnProvider(outcomes["schedule"].path, outcomes["plays"].path, season),
        output,
        snapshot=snapshot_id or f"{provider}{season}-b1",
        attribution=HISTORICAL_ATTRIBUTION,
        display_mode="historical",
        channels=("local",),
        audit_path=output.with_suffix(".audit.jsonl"),
        source_sha256=[o.entry.sha256 for o in outcomes.values()],
    )


def _cmd_history(args: argparse.Namespace, ctx: Context) -> int:
    """Verify or fetch every season first, then build. A changed digest stops the command."""
    seasons = parse_seasons(f"{args.start}-{args.end}", args.provider)
    client = HttpClient(
        ctx.transport if ctx.transport is not None else UrllibTransport(), ctx.clock
    )
    if not args.reuse_locked:
        raise InvalidRequestError("history needs --reuse-locked; locks are never replaced here")
    for season in seasons:
        present = all((args.provider, season, role) in read_lock(ctx.paths.lock) for role in ROLES)
        fetch_locked(
            args.provider,
            season,
            mode="offline" if present else "record",
            paths=ctx.paths,
            client=None if present else client,
            clock=ctx.clock,
        )
        ctx.say(f"{season}: {'verified locked files' if present else 'downloaded and locked'}")
    for season in seasons:
        output = ctx.paths.private_dir / "history" / f"{args.provider}-{season}.sqlite"
        _print_summary(build_season(args.provider, season, output, None, ctx), ctx)
    ctx.say(f"credit: {ATTRIBUTION}")
    return EXIT_OK


def _cmd_export(args: argparse.Namespace, ctx: Context) -> int:
    source = _private_output(args.snapshot, ctx)
    if args.output.resolve().is_relative_to(ctx.paths.private_dir):
        raise InvalidRequestError("write the public bundle outside the private directory")
    summary = export_bundle(
        source,
        read_allowlist(args.allowlist),
        args.output,
        snapshot=args.snapshot_id,
        today=ctx.clock.now().date(),
        announce=ctx.say,
    )
    _print_summary(summary, ctx)
    ctx.say("Next: verify-release, then review the bundle yourself before you publish it.")
    return EXIT_OK


def _cmd_serve_local(args: argparse.Namespace, ctx: Context) -> int:
    snapshot = _private_output(args.snapshot, ctx)
    if not 1024 <= args.port <= 65535:
        raise InvalidRequestError("use a port from 1024 to 65535")
    today = ctx.clock.now().date()
    store, descriptor = open_bundle(
        snapshot, descriptor_path(snapshot), mode="historical", channel="local", today=today
    )
    for season in sorted({game.season for game in store.list_games()}):
        require_rights(ctx.paths.rights, descriptor.provider, "research", season, today)
    ctx.say(f"private snapshot {descriptor.snapshot}: {len(descriptor.games)} games")
    ctx.say(f"opening http://127.0.0.1:{args.port} on this computer only. Press Ctrl+C to stop.")
    return ctx.launch(
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            str(REPO_ROOT / "app.py"),
            "--server.address",
            "127.0.0.1",
            "--server.port",
            str(args.port),
            "--",
            "--local-snapshot",
            str(snapshot),
        ]
    )


def _launch(command: Sequence[str]) -> int:
    try:
        return subprocess.call(list(command), cwd=REPO_ROOT)  # noqa: S603 - fixed program and flags
    except KeyboardInterrupt:
        return EXIT_OK


# --------------------------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------------------------


def _save_json(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")


def _ratio(value: dict[str, object]) -> str:
    return f"{value['n']:,} of {value['of']:,}" if value["of"] else "not evaluable"


def _cmd_evaluate(args: argparse.Namespace, ctx: Context) -> int:
    from gameday.evaluate import historical_report, load_reference

    snapshot = _private_output(args.snapshot, ctx)
    today = ctx.clock.now().date()
    store, descriptor = open_bundle(
        snapshot, descriptor_path(snapshot), mode="historical", channel="local", today=today
    )
    seasons = {game.season for game in store.list_games()}
    if len(seasons) != 1:
        raise InvalidRequestError("evaluate one season at a time")
    provider, season = descriptor.provider, seasons.pop()
    require_rights(ctx.paths.rights, provider, "research", season, today)
    outcomes = {
        o.role: o
        for o in fetch_locked(provider, season, mode="offline", paths=ctx.paths, clock=ctx.clock)
    }
    if sorted(o.entry.sha256 for o in outcomes.values()) != descriptor.source_sha256:
        raise BuildError("this snapshot was built from other files; build it again first")
    schedule, plays = load_reference(outcomes["schedule"].path, outcomes["plays"].path)
    report, passed = historical_report(
        snapshot,
        schedule,
        plays,
        seed=args.seed,
        now=ctx.clock.now(),
        featured=_featured(ctx, descriptor.snapshot),
        rebuild=lambda path: build_season(provider, season, path, descriptor.snapshot, ctx),
    )
    name = "evaluation" if snapshot.stem == "season" else f"evaluation-{snapshot.stem}"
    target = snapshot.parent / f"{name}.json"
    _save_json(target, report)
    ctx.say(f"evaluation of {descriptor.snapshot} against an independent scan of the same source")
    for label, value in (
        ("games admitted, of the regular-season schedule", report["ingest"]["admitted_games"]),
        ("admitted games rebuilt exactly", report["reconstruction"]["exact_of_admitted"]),
        ("questions settled exactly", report["settlement"]["exact"]),
        ("report claims supported", report["claims"]["supported"]),
        ("pregame records recomputed exactly", report["claims"]["previews"]["exact"]),
        ("open questions unchanged after 10 s", report["waiting"]["unchanged"]),
    ):
        ctx.say(f"  {label:<48} {_ratio(value)}")
    ctx.say(f"  report: {target}")
    ctx.say("  still pending: comparison with official game books, by a person")
    ctx.say("passed" if passed else "FAILED: see the problems listed in the report")
    return EXIT_OK if passed else EXIT_GATE


def _featured(ctx: Context, snapshot: str) -> list[str]:
    """Games frozen by ``inspect --freeze`` for this snapshot name, if any."""
    path = ctx.paths.private_dir / "featured.json"
    if not path.is_file():
        return []
    document = json.loads(path.read_text(encoding="utf-8"))
    if document["snapshot"] != snapshot:
        return []
    return [game["game_id"] for game in document["games"]]


def _cmd_benchmark(args: argparse.Namespace, ctx: Context) -> int:
    from gameday.evaluate import benchmark

    if not 1 <= args.repeats <= 1000:
        raise InvalidRequestError("use 1 to 1000 repeats")
    report, passed = benchmark(args.bundle, repeats=args.repeats, now=ctx.clock.now())
    target = ctx.paths.private_dir / "benchmark.json"
    _save_json(target, report)
    ctx.say(f"benchmark of {report['snapshot']} ({report['mode']}), {args.repeats} repeats")
    for label, name in (
        ("15 events with storage reads", "engine_batch_of_15"),
        ("whole game to its final", "project_whole_game"),
        ("one draft", "drafts"),
        ("open and verify the bundle", "open_and_verify"),
    ):
        row = report[name]
        ctx.say(
            f"  {label:<30} p50 {row['p50_ms']:>8.2f} ms  p95 {row['p95_ms']:>8.2f} ms  "
            f"({row['samples']:,} samples)"
        )
    for row in report["http"].get("routes", []):
        label = f"GET {row['route']}, {row['clients']} client{'s' if row['clients'] > 1 else ''}"
        ctx.say(
            f"  {label:<30} p50 {row['p50_ms']:>8.2f} ms  p95 {row['p95_ms']:>8.2f} ms  "
            f"({row['samples']:,} samples, {row['failures']} failed)"
        )
    if "note" in report["http"]:
        ctx.say(f"  HTTP {report['http']['note']}")
    ctx.say(f"  report: {target}")
    ctx.say("passed" if passed else "FAILED: a limit was exceeded")
    return EXIT_OK if passed else EXIT_GATE


def _cmd_study(args: argparse.Namespace, ctx: Context) -> int:
    from importlib.util import find_spec

    if find_spec("sklearn") is None:
        raise InvalidRequestError("the study needs the ml extra: uv sync --frozen --all-extras")
    from gameday.ml import train

    plan = train.PROTOCOL["seasons"]
    if args.seed != train.SEED:
        raise InvalidRequestError(f"the protocol fixes the seed at {train.SEED}")
    if args.through not in (None, plan["calibrate"]) or args.sealed_test not in (
        None,
        plan["test"],
    ):
        raise InvalidRequestError(
            f"the protocol allows --through {plan['calibrate']} or --sealed-test {plan['test']}"
        )
    today = ctx.clock.now().date()
    for season in [*plan["fit"], plan["select"], plan["calibrate"], plan["test"]]:
        require_rights(ctx.paths.rights, "espn", "model_training", season, today)

    def load(season: int) -> train.Season:
        return train.load_season(ctx.paths.private_dir / "history", season, today)

    folder = ctx.paths.private_dir / "study"
    try:
        if args.through is not None:
            report = train.run_development(folder, load, now=ctx.clock.now(), say=ctx.say)
            for trial in sorted(report["trials"], key=lambda t: t["brier"])[:5]:
                ctx.say(f"  {trial['name']:<20} Brier {trial['brier']:.4f} on {plan['select']}")
            ctx.say(f"frozen: {folder / 'frozen.json'}")
            return EXIT_OK
        report = train.run_sealed_test(folder, load, now=ctx.clock.now(), say=ctx.say)
    except train.StudyError as exc:
        raise BuildError(str(exc)) from None
    for role, row in report["models"].items():
        ctx.say(
            f"  {role:<14} Brier {row['brier']:.4f}  log loss {row['log_loss']:.4f}  "
            f"ECE {row['ece']:.3f}  ({row['games']} games)"
        )
    for name, held in report["promotion"]["conditions"].items():
        ctx.say(f"  {'yes' if held else 'no ':<4} {name}")
    ctx.say(
        "promoted" if report["promotion"]["promoted"] else "not promoted: the app stays rules only"
    )
    ctx.say(f"report: {folder / 'sealed.json'}")
    return EXIT_OK


def _cmd_verify_release(args: argparse.Namespace, ctx: Context) -> int:
    from gameday.evaluate import verify_release

    path = args.denylist if args.denylist else ctx.paths.private_dir / "denylist.txt"
    if args.denylist and not path.is_file():
        raise InvalidRequestError(f"{path} does not exist")
    words = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    checks = verify_release(REPO_ROOT, args.bundle, today=ctx.clock.now().date(), denylist=words)
    for check in checks:
        detail = f": {check.detail}" if check.detail else ""
        ctx.say(f"  {'ok  ' if check.ok else 'FAIL'}  {check.name}{detail}")
    failed = sum(not check.ok for check in checks)
    ctx.say(f"{len(checks) - failed} of {len(checks)} release checks passed")
    return EXIT_GATE if failed else EXIT_OK


def _cmd_openapi(args: argparse.Namespace, ctx: Context) -> int:
    from gameday.evaluate import openapi_text

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(openapi_text(), encoding="utf-8")
    ctx.say(f"wrote {args.output}")
    return EXIT_OK


# --------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------


def _short(exc: Exception) -> str:
    text = str(exc).splitlines()
    return text[-1][:200] if text else type(exc).__name__


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    clock: Clock | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    launch: Callable[[Sequence[str]], int] | None = None,
) -> int:
    """Run one command and return its exit code. Keyword arguments exist for tests."""
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID
    ctx = Context(
        paths=ArchivePaths(args.private_dir.resolve()),
        clock=clock if clock is not None else SystemClock(),
        transport=transport,
        out=out,
        launch=launch if launch is not None else _launch,
    )
    try:
        return int(args.run(args, ctx))
    except ArchiveError as exc:
        print(f"error: {exc}", file=err)
        return exc.exit_code
    except (BuildError, SnapshotError, ProviderError) as exc:
        print(f"error: {exc}", file=err)
        return EXIT_INTEGRITY


__all__ = ["SnapshotStore", "build_parser", "build_season", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
