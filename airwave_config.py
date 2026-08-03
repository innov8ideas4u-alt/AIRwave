"""airwave_config.py — the only place AIRwave is allowed to know a path (A5).

Every path used by the daemon, the ingest layer and the MCP server resolves
through `load()`. There are no path literals anywhere downstream of this file;
if you find one, it is a bug.

`config.json` lives at the repo root and is gitignored. `config.example.json`
is committed as the template. Missing config.json is a clear, actionable error
(A6 step 2 wants FATAL-with-a-message, never a silent default).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = HERE / "config.json"
EXAMPLE_CONFIG_PATH = HERE / "config.example.json"

#: Keys that must be present and non-empty in config.json.
REQUIRED_KEYS = (
    "venv_python", "rtl433_dir", "data_dir", "captures_dir",
    "ollama_url", "bind_host", "bind_port", "allow_lan",
)


class ConfigError(RuntimeError):
    """Raised for a missing/unparseable/incomplete config.json."""


@dataclass(frozen=True)
class Config:
    """Resolved AIRwave configuration. All paths absolute."""

    source: Path

    venv_python: Path
    rtl433_dir: Path
    data_dir: Path
    captures_dir: Path
    ollama_url: str
    bind_host: str
    bind_port: int
    allow_lan: bool

    # ── Derived paths (never spelled out anywhere else) ──────────────────────
    @property
    def db_path(self) -> Path:
        return self.data_dir / "airwave.db"

    @property
    def scans_dir(self) -> Path:
        """Per-scan JSONL written by daemon-managed subprocesses (A4)."""
        return self.data_dir / "scans"

    @property
    def runs_dir(self) -> Path:
        """Per-scan stdout/stderr capture (spec section 6)."""
        return self.data_dir / "runs"

    @property
    def lock_path(self) -> Path:
        """Cross-process radio pidfile (AW-001 / A3)."""
        return self.data_dir / "radio.lock"

    @property
    def static_dir(self) -> Path:
        return HERE / "static"

    @property
    def repo_root(self) -> Path:
        return HERE

    @property
    def rtl433_exe(self) -> Path:
        return self.rtl433_dir / "rtl_433.exe"

    @property
    def effective_host(self) -> str:
        """Section 9: allow_lan=false pins the bind to loopback."""
        return self.bind_host if self.allow_lan else "127.0.0.1"

    @property
    def base_url(self) -> str:
        """URL the MCP server and the gate script use to reach the daemon."""
        host = "127.0.0.1" if self.effective_host in ("0.0.0.0", "::") else self.effective_host
        return f"http://{host}:{self.bind_port}"


def config_path() -> Path:
    """Honour AIRWAVE_CONFIG for tests / alternate deployments."""
    override = os.environ.get("AIRWAVE_CONFIG")
    return Path(override).resolve() if override else DEFAULT_CONFIG_PATH


def load(path: Path | None = None) -> Config:
    """Read and validate config.json. Raises ConfigError with a usable message."""
    p = Path(path).resolve() if path else config_path()

    if not p.is_file():
        raise ConfigError(
            f"config.json not found at {p}\n"
            f"  Copy the template and edit the paths:\n"
            f"    copy \"{EXAMPLE_CONFIG_PATH}\" \"{p}\""
        )

    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config.json at {p} is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"config.json at {p} must contain a JSON object")

    missing = [k for k in REQUIRED_KEYS if k not in raw or raw[k] in (None, "")]
    if missing:
        raise ConfigError(
            f"config.json at {p} is missing required key(s): {', '.join(missing)}\n"
            f"  See {EXAMPLE_CONFIG_PATH} for the full shape."
        )

    try:
        port = int(raw["bind_port"])
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"bind_port must be an integer, got {raw['bind_port']!r}") from exc
    if not (1 <= port <= 65535):
        raise ConfigError(f"bind_port out of range: {port}")

    if not isinstance(raw["allow_lan"], bool):
        raise ConfigError(f"allow_lan must be true or false, got {raw['allow_lan']!r}")

    return Config(
        source=p,
        venv_python=Path(raw["venv_python"]),
        rtl433_dir=Path(raw["rtl433_dir"]),
        data_dir=Path(raw["data_dir"]),
        captures_dir=Path(raw["captures_dir"]),
        ollama_url=str(raw["ollama_url"]).rstrip("/"),
        bind_host=str(raw["bind_host"]),
        bind_port=port,
        allow_lan=bool(raw["allow_lan"]),
    )


if __name__ == "__main__":  # quick sanity dump
    cfg = load()
    print(f"config       {cfg.source}")
    print(f"venv_python  {cfg.venv_python}")
    print(f"rtl433_exe   {cfg.rtl433_exe}")
    print(f"db_path      {cfg.db_path}")
    print(f"captures_dir {cfg.captures_dir}")
    print(f"bind         {cfg.effective_host}:{cfg.bind_port}  (allow_lan={cfg.allow_lan})")
    print(f"base_url     {cfg.base_url}")
