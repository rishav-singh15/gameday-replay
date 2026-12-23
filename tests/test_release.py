"""What would be published: files, notices, bundle, contract, container and the release commands.

The first half checks this checkout. The second half damages a copy on purpose, because a gate
that never closes proves nothing.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import sys
import tomllib
import zlib
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest
from conftest import Offline

from gameday import evaluate
from gameday.build import descriptor_path
from gameday.config import REPO_ROOT, Mode, Settings
from gameday.evaluate import NOTICE, publication_files, verify_release
from gameday.store import logical_digest, open_bundle, read_descriptor, sha256_file

TODAY = date(2026, 12, 23)
DOCS = ("README.md", *(f"docs/{p.name}" for p in sorted((REPO_ROOT / "docs").glob("*.md"))))
# The planned public tree. LICENSE is the owner's decision and may be absent.
MANIFEST: list[str] = """
.dockerignore .env.example .github/workflows/ci.yml .gitignore .python-version
.streamlit/config.toml Dockerfile README.md api/__init__.py api/main.py api/routes.py
api/schemas.py app.py data/demo.json data/demo.sqlite deploy/api-requirements.txt docs/api.md
docs/data.md docs/decisions.md docs/demo.md docs/deploy.md docs/media/replay.png
docs/model-card.md docs/openapi.json docs/validation.md gameday/__init__.py gameday/audit.py
gameday/build.py gameday/cli.py gameday/config.py gameday/content.py gameday/domain.py
gameday/evaluate.py gameday/ml/__init__.py gameday/ml/features.py gameday/ml/infer.py
gameday/ml/train.py gameday/normalize.py gameday/picks.py gameday/preview.py
gameday/providers/__init__.py gameday/providers/archive.py gameday/providers/espn.py
gameday/providers/fixture.py gameday/replay.py gameday/reports.py gameday/schema.sql
gameday/service.py gameday/settlement.py gameday/signals.py gameday/store.py pyproject.toml
tests/conftest.py tests/fixtures/expected.json tests/fixtures/games.json tests/test_api.py
tests/test_audit.py tests/test_content.py tests/test_evaluation.py tests/test_foundation.py
tests/test_leakage.py tests/test_ml.py tests/test_normalize.py tests/test_picks.py
tests/test_preview.py tests/test_release.py tests/test_replay.py tests/test_reports.py
tests/test_service.py tests/test_settlement.py tests/test_signals.py tests/test_source.py
tests/test_store.py tests/test_ui.py ui/__init__.py ui/components.py ui/developer.py ui/home.py
ui/replay.py ui/report.py uv.lock
""".split()  # noqa: SIM905 - easier to compare with a listing than eighty quoted lines


def failures(root: Path, **options: object) -> dict[str, str]:
    checks = verify_release(root, root / "data" / "demo.sqlite", today=TODAY, **options)
    return {check.name: check.detail for check in checks if not check.ok}


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """The files that would be published, in a folder that may be damaged."""
    root = tmp_path / "copy"
    for name in publication_files(REPO_ROOT):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / name, target)
    return root


# --------------------------------------------------------------------------------------------
# This checkout
# --------------------------------------------------------------------------------------------


def test_this_checkout_passes_every_release_check() -> None:
    assert failures(REPO_ROOT) == {}


def test_every_planned_file_is_published() -> None:
    assert sorted(set(MANIFEST) - set(publication_files(REPO_ROOT))) == []


def test_links_between_documents_work() -> None:
    def anchors(path: Path) -> set[str]:
        headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
        return {re.sub(r"[^\w\- ]", "", h.lower()).strip().replace(" ", "-") for h in headings}

    broken = []
    for name in DOCS:
        path = REPO_ROOT / name
        for target in re.findall(r"\]\(([^)\s]+)\)", path.read_text(encoding="utf-8")):
            if target.startswith(("http://", "https://")):
                continue
            file, _, anchor = target.partition("#")
            linked = (path.parent / file).resolve() if file else path
            if not linked.is_file() or (anchor and anchor not in anchors(linked)):
                broken.append(f"{name}: {target}")
    assert broken == []


def test_documented_commands_exist() -> None:
    """Every ``gameday.cli`` command in the documents parses with the options shown."""
    from gameday.cli import build_parser

    parser = build_parser()
    found = 0
    for name in DOCS:
        text = (REPO_ROOT / name).read_text(encoding="utf-8").replace("\\\n", " ")
        blocks = "\n".join(re.findall(r"^```bash\n(.+?)^```", text, re.MULTILINE | re.DOTALL))
        shortcut = r"^(?:uv run .*python -m gameday\.cli|gd) (.+)$"
        for line in re.findall(shortcut, blocks, re.MULTILINE):
            arguments = re.findall(r'"[^"]*"|\S+', line.split("   #")[0])
            parser.parse_args([argument.strip('"') for argument in arguments])
            found += 1
    assert found >= 15


def test_the_notice_is_the_same_everywhere() -> None:
    application = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    shown = "".join(re.findall(r'"([^"]*)"', application.split("NOTICE = (")[1].split(")\n")[0]))
    assert shown == NOTICE


def test_the_container_is_pinned_small_and_unprivileged() -> None:
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.12-slim@sha256:[0-9a-f]{64}$", text, flags=re.MULTILINE)
    assert "--require-hashes" in text
    assert re.search(r"^USER 10001$", text, flags=re.MULTILINE)
    copied = re.findall(r"^COPY (\S+) ", text, flags=re.MULTILINE)
    assert copied == ["deploy/api-requirements.txt", "gameday/", "api/", "data/"]
    ignored = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    rules = [line for line in ignored if line and not line.startswith("#")]
    assert rules[0] == "*"
    assert {"data/*", "deploy/*"} <= set(rules)


def test_the_workflow_is_read_only_and_pinned() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "contents: read" in text
    assert "secrets." not in text
    assert "pull_request_target" not in text
    for action in re.findall(r"uses: (\S+)", text):
        assert re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", action)
    assert text.count("timeout-minutes:") == text.count("runs-on:")


def test_the_container_group_repeats_the_application_pins() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pins = {
        *project["project"]["dependencies"],
        *project["project"]["optional-dependencies"]["api"],
    }
    assert set(project["dependency-groups"]["api-runtime"]) <= pins
    assert all(re.search(r"==\d", pin) for pin in pins)


def test_versions_agree() -> None:
    from gameday import __version__

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    contract = json.loads((REPO_ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    assert project["project"]["version"] == __version__ == contract["info"]["version"]


# --------------------------------------------------------------------------------------------
# A damaged copy
# --------------------------------------------------------------------------------------------


def write(name: str, text: str) -> Callable[[Path], None]:
    def change(root: Path) -> None:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")

    return change


def replace(name: str, old: str, new: str) -> Callable[[Path], None]:
    def change(root: Path) -> None:
        text = (root / name).read_text(encoding="utf-8")
        assert old in text
        (root / name).write_text(text.replace(old, new), encoding="utf-8")

    return change


def png_with_text(root: Path) -> None:
    path = root / "docs" / "media" / "replay.png"
    data = path.read_bytes()
    body = b"tEXtAuthor\0Somebody"
    chunk = struct.pack(">I", len(body) - 4) + body + struct.pack(">I", zlib.crc32(body))
    path.write_bytes(data[:33] + chunk + data[33:])


def other_database(root: Path) -> None:
    shutil.copy(root / "data" / "demo.sqlite", root / "data" / "season.sqlite")


def licence(text: str | None, statement: str) -> Callable[[Path], None]:
    """Put a licence file and the matching README sentence in place, whatever was there before."""

    def change(root: Path) -> None:
        readme = root / "README.md"
        kept = readme.read_text(encoding="utf-8").replace(evaluate.NO_LICENCE, "")
        readme.write_text(f"{kept}\n{statement}\n", encoding="utf-8")
        (root / "LICENSE").unlink(missing_ok=True)
        if text is not None:
            (root / "LICENSE").write_text(text, encoding="utf-8")

    return change


def edited_bundle(root: Path) -> None:
    """A consistent hash does not help if the content no longer matches the fixture."""
    import sqlite3

    database = root / "data" / "demo.sqlite"
    connection = sqlite3.connect(database)
    connection.execute("UPDATE team SET name = 'Harbour' WHERE name = 'Harbor'")
    connection.commit()
    connection.close()
    sidecar = descriptor_path(database)
    document = json.loads(sidecar.read_text(encoding="utf-8"))
    document |= {"db_sha256": sha256_file(database), "logical_sha256": logical_digest(database)}
    sidecar.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    ("change", "check"),
    [
        (write("PROJECT_STATE.md", "notes"), "no private files"),
        (write("docs/BLUEPRINT.md", "plan"), "no private files"),
        (write("data/plays.parquet", "PAR1"), "no private files"),
        (write("models/wp.pkl", "x"), "no private files"),
        (write(".env", "A=1"), "no private files"),
        (other_database, "no private files"),
        (write("notes.txt", "key " + "ghp_" + "a" * 36), "no secrets or personal details"),
        (write("notes.txt", "-----BEGIN " + "PRIVATE KEY-----"), "no secrets or personal details"),
        (write("notes.txt", "write to someone" + "@mail.test"), "no secrets or personal details"),
        (write("notes.txt", "/Users" + "/somebody/GameDay/x"), "no secrets or personal details"),
        (write("requirements.txt", "streamlit"), "one dependency definition for the host"),
        (write("big.txt", "x" * (5 * 1024 * 1024 + 1)), "no file above 5 MiB"),
        (replace("README.md", "Points have no financial value.", "Points!"),
         "README carries the notice and the data label"),
        (licence(None, "Free to use."), "licence is stated"),
        (licence("MIT License\n\nCopyright (c) [year] [fullname]", "MIT."), "licence is stated"),
        (licence("MIT License\n\nCopyright (c) 2026 A", evaluate.NO_LICENCE), "licence is stated"),
        (write("docs/openapi.json", "{}"), "docs/openapi.json matches the API"),
        (replace("deploy/api-requirements.txt", "uvicorn==0.58.0", "uvicorn==0.57.0"),
         "container requirements match the lock"),
        (png_with_text, "images carry no metadata"),
        (edited_bundle, "fictional games rebuild to the same content"),
        (lambda root: (root / "uv.lock").unlink(), "required files"),
        (lambda root: (root / "data" / "demo.json").unlink(),
         "bundle opens for every public use"),
    ],
)  # fmt: skip
def test_each_check_can_fail(copy: Path, change: Callable[[Path], None], check: str) -> None:
    change(copy)
    assert check in failures(copy)


def test_private_words_are_refused_but_not_revealed_by_the_repository(copy: Path) -> None:
    assert "private word list" not in failures(copy, denylist=["zebra " + "quartet", ""])
    found = failures(copy, denylist=["Lantern"])
    assert "data/demo.sqlite" in found["private word list"]


def test_either_licence_state_passes_when_it_is_stated(copy: Path) -> None:
    licence("MIT License\n\nCopyright (c) 2026 Somebody", "Released under the MIT licence.")(copy)
    assert failures(copy) == {}
    licence(None, f"{evaluate.NO_LICENCE}.")(copy)
    assert failures(copy) == {}


# --------------------------------------------------------------------------------------------
# Release commands
# --------------------------------------------------------------------------------------------


def test_the_fixture_command_reproduces_the_published_bundle(
    private_root: Path, frozen_clock: object, tmp_path: Path
) -> None:
    tool = Offline(private_root, frozen_clock)  # type: ignore[arg-type]
    output = tmp_path / "demo.sqlite"
    code, text = tool.run("fixture", "--output", str(output))
    assert code == 0, text
    published = read_descriptor(REPO_ROOT / "data" / "demo.json")
    assert read_descriptor(descriptor_path(output)).logical_sha256 == published.logical_sha256
    sidecar = descriptor_path(output)
    document = json.loads(sidecar.read_text(encoding="utf-8")) | {"mode": "historical"}
    sidecar.write_text(json.dumps(document), encoding="utf-8")
    code, text = tool.run("fixture", "--output", str(output))
    assert code == 2
    assert "holds a historical release" in text


def test_openapi_and_verify_release_commands(
    private_root: Path, frozen_clock: object, tmp_path: Path
) -> None:
    tool = Offline(private_root, frozen_clock)  # type: ignore[arg-type]
    output = tmp_path / "contract.json"
    assert tool.run("openapi", "--output", str(output))[0] == 0
    assert output.read_text(encoding="utf-8") == evaluate.openapi_text()
    code, text = tool.run("verify-release")
    assert code == 0, text
    assert "FAIL" not in text
    (private_root / "denylist.txt").write_text("Harbor\n", encoding="utf-8")
    code, text = tool.run("verify-release")
    assert code == 5
    assert "FAIL  private word list" in text
    assert tool.run("verify-release", "--denylist", str(tmp_path / "absent.txt"))[0] == 2


@pytest.fixture
def season(fictional_season: Offline) -> Offline:
    code, text = fictional_season.run(
        "build", "--provider", "espn", "--season", "2025", "--locked",
        "--output", str(fictional_season.private / "season.sqlite"),
    )  # fmt: skip
    assert code == 0, text
    return fictional_season


def allowlist(tool: Offline, **changes: object) -> Path:
    source = tool.private / "season.sqlite"
    descriptor = read_descriptor(descriptor_path(source))
    document: dict[str, object] = {
        "allowlist_v": 1,
        "snapshot": descriptor.snapshot,
        "db_sha256": descriptor.db_sha256,
        "games": descriptor.games[:1],
        "channels": ["display", "api", "text_export", "redistribution"],
        "reviewer_reference": "test approval",
        "expires_on": "2026-12-31",
    }
    path = tool.private / "approved.json"
    path.write_text(json.dumps(document | changes), encoding="utf-8")
    return path


def test_export_writes_only_approved_games(season: Offline, tmp_path: Path) -> None:
    output = tmp_path / "public" / "demo.sqlite"
    output.parent.mkdir()
    source = str(season.private / "season.sqlite")
    code, text = season.run(
        "export", "--snapshot", source, "--allowlist", str(allowlist(season)),
        "--output", str(output),
    )  # fmt: skip
    assert code == 0, text
    store, descriptor = open_bundle(
        output, descriptor_path(output), mode="historical", channel="api", today=TODAY
    )
    assert len(descriptor.games) == 1
    assert "local" not in descriptor.allowed_channels
    assert descriptor.source_sha256 == []
    events = store.read_range(descriptor.games[0], 0, 1500)
    assert {event.source_key for event in events} == {f"e{event.seq}" for event in events}
    names = {check.name: check.ok for check in verify_release(REPO_ROOT, output, today=TODAY)}
    assert names["historical approval has an end date"]
    assert names["every game replays to a settled final"]
    later = verify_release(REPO_ROOT, output, today=date(2027, 1, 1))
    assert "expired" in next(c.detail for c in later if c.name.startswith("bundle opens"))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expires_on": "2026-12-21"}, "expired"),
        ({"channels": ["display"]}, "does not approve"),
        ({"db_sha256": "0" * 64}, "different snapshot file"),
        ({"games": ["espn-1"]}, "not in the snapshot"),
        ({"games": []}, "not valid"),
    ],
)
def test_export_refuses_an_unsuitable_approval(
    season: Offline, tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    output = tmp_path / "demo.sqlite"
    code, text = season.run(
        "export", "--snapshot", str(season.private / "season.sqlite"),
        "--allowlist", str(allowlist(season, **changes)), "--output", str(output),
    )  # fmt: skip
    assert code == 4
    assert message in text
    assert not output.exists()


def test_the_default_process_starts_from_the_published_files_alone(copy: Path) -> None:
    """A fresh copy serves the dashboard's data without anything from this checkout."""
    program = (
        "from datetime import date\n"
        "from gameday.config import Settings\n"
        "from gameday.service import Service\n"
        "from gameday.store import open_bundle\n"
        "s = Settings.from_env({})\n"
        "assert s.bundle_db_path.parent.parent.name == 'copy'\n"
        "service = Service(*open_bundle(s.bundle_db_path, s.bundle_descriptor_path,\n"
        "    mode=s.mode.value, channel='display', today=date.today()))\n"
        "assert service.report_document('syn-1', 'demo1', 410)['h'] == 78\n"
    )
    subprocess.run([sys.executable, "-c", program], cwd=copy, check=True, timeout=60)  # noqa: S603
    assert Settings().mode is Mode.SYNTHETIC
