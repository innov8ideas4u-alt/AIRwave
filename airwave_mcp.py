"""airwave_mcp.py — stdio MCP server for Claude Desktop (spec section 7).

HTTP client to the daemon, and nothing else. There is NO radio code path in
this file: no subprocess, no rtl_433, no dongle. If the daemon is down every
tool says so plainly rather than falling back to running a scan itself
(AW-001 — the daemon is the sole radio owner).

P0 exposes the READ half of section 7 only:
    airwave_devices, airwave_recent_packets, airwave_scan_history,
    airwave_events, airwave_query_history, airwave_health

Deliberately absent in P0:
  - airwave_request_scan / airwave_scan_status — RADIO, P1.
  - airwave_analyze — section 7 files it under "read", but every analyzer runs
    through the daemon's subprocess runner, which is P1. POST /api/analyze
    returns 501 today, so shipping the tool would only ship a guaranteed
    failure. It lands with the runner.

Wire into Claude Desktop:
    "airwave": {
      "command": "D:\\\\Dev\\\\Projects\\\\SDR\\\\.venv\\\\Scripts\\\\python.exe",
      "args": ["D:\\\\Dev\\\\Projects\\\\SDR\\\\airwave_mcp.py"]
    }
"""
from __future__ import annotations

import json
import sys
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

import airwave_config

try:
    CFG = airwave_config.load()
    BASE_URL = CFG.base_url
    CONFIG_ERROR: str | None = None
except airwave_config.ConfigError as exc:
    CFG = None
    BASE_URL = ""
    CONFIG_ERROR = str(exc)

TIMEOUT = httpx.Timeout(10.0, connect=3.0)

mcp = FastMCP("airwave")


def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """One GET against the daemon. Every failure comes back as a readable
    dict rather than an exception, so Claude gets a sentence it can relay."""
    if CONFIG_ERROR:
        return {"error": "config", "detail": CONFIG_ERROR}

    clean = {k: v for k, v in (params or {}).items() if v is not None}
    url = f"{BASE_URL}{path}"
    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            r = client.get(url, params=clean)
    except httpx.ConnectError:
        return {
            "error": "daemon_unreachable",
            "detail": (
                f"No AIRwave daemon answering at {BASE_URL}. Start it on "
                f"OnTopDesk with: python airwave_daemon.py\n"
                f"This MCP server never touches the radio itself, so there is "
                f"no fallback — the daemon has to be up."
            ),
        }
    except httpx.HTTPError as exc:
        return {"error": "http", "detail": f"{type(exc).__name__}: {exc}"}

    if r.status_code == 501:
        try:
            return {"error": "not_implemented", **r.json()}
        except json.JSONDecodeError:
            return {"error": "not_implemented", "detail": r.text}
    if r.status_code >= 400:
        return {"error": f"http_{r.status_code}", "detail": r.text[:2000]}

    try:
        return r.json()
    except json.JSONDecodeError:
        return {"error": "bad_json", "detail": r.text[:2000]}


@mcp.tool()
def airwave_devices(since: str | None = None, model: str | None = None) -> dict[str, Any]:
    """List every RF device AIRwave has indexed, newest sighting first.

    Args:
        since: only devices last seen at/after this timestamp ("YYYY-MM-DD HH:MM:SS").
        model: substring match on the rtl_433 model name, e.g. "SCMplus".

    Note the rtl_433 model for Itron SCM+ utility meters is literally "SCMplus".
    """
    return _get("/api/devices", {"since": since, "model": model})


@mcp.tool()
def airwave_recent_packets(limit: int = 50, dev_key: str | None = None) -> dict[str, Any]:
    """Most recent decoded packets from the index.

    Args:
        limit: how many packets to return (1-5000).
        dev_key: restrict to one device, formatted "model:id" e.g. "SCMplus:75623378".
    """
    return _get("/api/packets", {"limit": limit, "dev_key": dev_key})


@mcp.tool()
def airwave_query_history(
    since: str | None = None,
    until: str | None = None,
    model: str | None = None,
    dev_id: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Search captured RF history by time window, model and/or device id.

    The SQL-backed equivalent of `timemachine.py query`, over everything
    backfilled from captures/.

    Args:
        since: window start, "YYYY-MM-DD HH:MM:SS" or "YYYY-MM-DD".
        until: window end, same format.
        model: substring match on model.
        dev_id: substring match on device id.
        limit: max packets to return (1-5000).
    """
    return _get("/api/packets", {
        "since": since, "until": until, "model": model,
        "dev_id": dev_id, "limit": limit,
    })


@mcp.tool()
def airwave_scan_history(limit: int = 25) -> dict[str, Any]:
    """Scan records and their status (pending/running/done/failed/cancelled).

    Empty in P0: the daemon does not run scans yet.
    """
    return _get("/api/scans", {"limit": limit})


@mcp.tool()
def airwave_events(severity: str | None = None, limit: int = 50) -> dict[str, Any]:
    """New-device / missing-device / anomaly events.

    Args:
        severity: filter to "info", "warn" or "alert".
        limit: max events to return.
    """
    return _get("/api/events", {"severity": severity, "limit": limit})


@mcp.tool()
def airwave_health() -> dict[str, Any]:
    """Daemon health: radio lock state, database row counts, uptime, warnings.

    `radio` is one of: idle, scanning, unavailable (no rtl_433.exe found),
    locked-foreign (something outside AIRwave holds the dongle).
    """
    return _get("/api/health")


def main() -> int:
    if CONFIG_ERROR:
        print(f"FATAL: {CONFIG_ERROR}", file=sys.stderr)
        return 2
    mcp.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
