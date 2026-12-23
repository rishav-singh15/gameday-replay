"""Settings validation, unsafe input, environment and import smoke checks."""

from __future__ import annotations

import importlib
import socket
import sqlite3
import sys
import tomllib

import pytest

import gameday
from gameday.config import DATA_DIR, ENV_KEYS, REPO_ROOT, ConfigError, Mode, Settings


def test_defaults_are_safe() -> None:
    settings = Settings.from_env({})
    assert settings.mode is Mode.SYNTHETIC
    assert settings.bundle == "demo"
    assert settings.log_level == "INFO"
    assert settings.model == "off"
    assert settings.port is None


def test_explicit_values_are_accepted() -> None:
    settings = Settings.from_env(
        {
            "GAMEDAY_MODE": "historical",
            "GAMEDAY_BUNDLE": "demo",
            "GAMEDAY_LOG_LEVEL": "debug",
            "GAMEDAY_MODEL": "off",
            "PORT": "8000",
        }
    )
    assert settings.mode is Mode.HISTORICAL
    assert settings.log_level == "DEBUG"
    assert settings.port == 8000


def test_blank_values_fall_back_to_defaults() -> None:
    settings = Settings.from_env({"GAMEDAY_MODE": "   ", "GAMEDAY_LOG_LEVEL": ""})
    assert settings.mode is Mode.SYNTHETIC
    assert settings.log_level == "INFO"


def test_reads_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GAMEDAY_MODE", "historical")
    assert Settings.from_env().mode is Mode.HISTORICAL


@pytest.mark.parametrize(
    "value", ["production", "HISTORICAL", "live", "synthetic;rm", "../historical"]
)
def test_unsafe_mode_is_rejected(value: str) -> None:
    with pytest.raises(ConfigError, match="mode"):
        Settings.from_env({"GAMEDAY_MODE": value})


@pytest.mark.parametrize(
    "value",
    ["../private/season", "/etc/passwd", "demo.sqlite", "data/demo", "private", "DEMO"],
)
def test_bundle_must_be_a_preset_name_not_a_path(value: str) -> None:
    with pytest.raises(ConfigError, match="bundle"):
        Settings.from_env({"GAMEDAY_BUNDLE": value})


def test_bundle_paths_resolve_inside_data_directory() -> None:
    settings = Settings.from_env({})
    assert settings.bundle_db_path == DATA_DIR / "demo.sqlite"
    assert settings.bundle_descriptor_path == DATA_DIR / "demo.json"
    assert settings.bundle_db_path.parent == REPO_ROOT / "data"


@pytest.mark.parametrize("value", ["on", "wp1", "pickle:///tmp/model.pkl"])
def test_model_must_stay_off_until_promoted(value: str) -> None:
    with pytest.raises(ConfigError, match="model"):
        Settings.from_env({"GAMEDAY_MODEL": value})


def test_log_level_is_allowlisted() -> None:
    with pytest.raises(ConfigError, match="log_level"):
        Settings.from_env({"GAMEDAY_LOG_LEVEL": "TRACE"})


@pytest.mark.parametrize("value", ["+80", "0", "70000", "8_0", "eighty", "80.0", "-1", "123456"])
def test_port_must_be_canonical_and_in_range(value: str) -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({"PORT": value})


def test_unknown_gameday_variable_is_rejected() -> None:
    with pytest.raises(ConfigError, match="unknown GameDay setting"):
        Settings.from_env({"GAMEDAY_MOD": "historical"})


def test_unrelated_variables_are_ignored() -> None:
    settings = Settings.from_env({"HOME": "/Users/someone", "PATH": "/usr/bin", "OTHER_MODE": "x"})
    assert settings.mode is Mode.SYNTHETIC


def test_error_messages_do_not_echo_long_input() -> None:
    long_name = "GAMEDAY_" + "X" * 500
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({long_name: "1"})
    assert len(str(excinfo.value)) < 300
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({"GAMEDAY_MODE": "y" * 5_000})
    assert "y" * 50 not in str(excinfo.value)


def test_settings_are_immutable() -> None:
    settings = Settings.from_env({})
    with pytest.raises(Exception, match="frozen"):
        settings.mode = Mode.HISTORICAL  # type: ignore[misc]


def test_env_example_documents_exactly_the_supported_keys() -> None:
    documented = set()
    for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            key, _, value = stripped.partition("=")
            documented.add(key)
            # Every documented default must itself be valid.
            Settings.from_env({key: value})
    assert documented == set(ENV_KEYS)


def test_example_defaults_are_the_safe_defaults() -> None:
    values = {}
    for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.strip().partition("=")
            values[key] = value
    assert Settings.from_env(values) == Settings.from_env({})


def test_package_version_matches_pyproject() -> None:
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]
    assert gameday.__version__ == project["version"]
    assert project["requires-python"] == ">=3.12,<3.13"


def test_interpreter_and_sqlite_meet_the_runtime_contract() -> None:
    assert sys.version_info[:2] == (3, 12)
    assert sqlite3.sqlite_version_info >= (3, 37), "STRICT tables need SQLite 3.37 or newer"


def test_python_version_file_pins_the_same_minor() -> None:
    assert (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.12"


@pytest.mark.parametrize("module", ["streamlit", "plotly", "pyarrow", "pandas", "pydantic"])
def test_base_dependencies_import(module: str) -> None:
    importlib.import_module(module)


@pytest.mark.parametrize("module", ["fastapi", "uvicorn", "httpx2"])
def test_api_extra_imports_when_installed(module: str) -> None:
    pytest.importorskip(module)


def test_gitignore_protects_private_material() -> None:
    patterns = {
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    required = {
        ".env",
        "!.env.example",
        "data/private/",
        "PROJECT_STATE.md",
        "BLUEPRINT.md",
        ".venv/",
        "*.parquet",
        "*.sqlite",
        "!data/demo.sqlite",
        "*.pkl",
        "*.log",
        ".DS_Store",
    }
    assert required <= patterns


def test_tests_cannot_reach_the_network() -> None:
    with pytest.raises(RuntimeError, match="must not open network connections"):
        socket.create_connection(("example.com", 443), timeout=1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="must not open network connections"):
            sock.connect(("127.0.0.1", 9))
    finally:
        sock.close()
