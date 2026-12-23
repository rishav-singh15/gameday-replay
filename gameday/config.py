"""Validated runtime settings read from the process environment.

Invariants:
- Settings come only from explicit environment variables. No file is loaded implicitly, so a
  stray ``.env`` cannot change behaviour.
- Every value is checked against an allowlist. Anything else raises :class:`ConfigError` with a
  bounded message that never echoes long input back.
- A visitor can never choose a file path. The bundle is a preset name resolved under ``data/``.
  Private paths are selected only by the local command-line tool, never by these settings.
- Unknown ``GAMEDAY_*`` variables are rejected so a typo cannot silently fall back to a default.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "DATA_DIR",
    "ENV_KEYS",
    "PRIVATE_DIR",
    "REPO_ROOT",
    "ConfigError",
    "Mode",
    "Settings",
]

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
PRIVATE_DIR = DATA_DIR / "private"

ENV_PREFIX = "GAMEDAY_"
# Environment variable -> settings field. PORT has no prefix because hosts set it.
ENV_KEYS: Mapping[str, str] = {
    "GAMEDAY_MODE": "mode",
    "GAMEDAY_BUNDLE": "bundle",
    "GAMEDAY_LOG_LEVEL": "log_level",
    "GAMEDAY_MODEL": "model",
}
PORT_KEY = "PORT"

_MAX_ECHO = 40
_PORT_PATTERN = re.compile(r"[0-9]{1,5}")


class ConfigError(ValueError):
    """Raised when the environment holds an unsupported or unsafe setting."""


class Mode(StrEnum):
    """What the public process is allowed to present."""

    SYNTHETIC = "synthetic"
    HISTORICAL = "historical"


def _echo(value: str) -> str:
    """Return a short, printable rendering of untrusted input for error messages."""
    printable = "".join(ch if ch.isprintable() else "?" for ch in value)
    if len(printable) > _MAX_ECHO:
        return repr(printable[:_MAX_ECHO] + "...")
    return repr(printable)


class Settings(BaseModel):
    """Immutable process settings.

    ``bundle`` names one preset snapshot. Its files are ``data/<bundle>.sqlite`` and the
    descriptor ``data/<bundle>.json``; whether they match ``mode`` is verified at startup by the
    code that opens them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Mode = Mode.SYNTHETIC
    bundle: Literal["demo"] = "demo"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    model: Literal["off"] = "off"
    port: int | None = Field(default=None, ge=1, le=65535)

    @property
    def bundle_db_path(self) -> Path:
        """Path of the read-only runtime database for the preset bundle."""
        return DATA_DIR / f"{self.bundle}.sqlite"

    @property
    def bundle_descriptor_path(self) -> Path:
        """Path of the descriptor that declares the bundle's mode, hashes and permissions."""
        return DATA_DIR / f"{self.bundle}.json"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        """Build settings from ``environ`` (default: ``os.environ``).

        Empty or whitespace-only values mean "use the default". Values are matched exactly,
        except the log level, which is case-insensitive.
        """
        env = os.environ if environ is None else environ

        unknown = sorted(key for key in env if key.startswith(ENV_PREFIX) and key not in ENV_KEYS)
        if unknown:
            names = ", ".join(_echo(key) for key in unknown[:5])
            allowed = ", ".join(sorted(ENV_KEYS))
            raise ConfigError(f"unknown GameDay setting(s) {names}; allowed: {allowed}")

        raw: dict[str, object] = {}
        for key, field_name in ENV_KEYS.items():
            value = env.get(key)
            if value is None or not value.strip():
                continue
            value = value.strip()
            raw[field_name] = value.upper() if field_name == "log_level" else value

        port_text = env.get(PORT_KEY)
        if port_text is not None and port_text.strip():
            port_text = port_text.strip()
            if not _PORT_PATTERN.fullmatch(port_text):
                raise ConfigError(f"PORT must be a decimal integer, got {_echo(port_text)}")
            raw["port"] = int(port_text)

        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            problems = []
            for error in exc.errors(include_url=False, include_input=False):
                location = ".".join(str(part) for part in error["loc"]) or "settings"
                problems.append(f"{location}: {error['msg']}")
            raise ConfigError("invalid settings: " + "; ".join(problems[:5])) from None
