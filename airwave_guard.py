#!/usr/bin/env python3
"""airwave_guard.py - restart AIRwave services if they are not running.

Runs every few minutes from a Scheduled Task. Both services have been killed
twice by unrelated work on this box (Claude Desktop restarting, and a Ctrl-C
broadcast from a concurrent session: both tasks exited 3221225786, which is
STATUS_CONTROL_C_EXIT). Rather than noticing hours later that the dashboard is
dead, this notices within minutes and brings it back.

Deliberately dumb: it starts tasks, it never kills anything. If a service is
up, it does nothing at all.
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import airwave_config
import airwave_lock

DAEMON_TASK = "AIRwave Daemon"
WATCH_TASK = "AIRwave Watch"


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def start_task(name: str) -> None:
    r = subprocess.run(["schtasks", "/run", "/tn", name],
                       capture_output=True, text=True)
    log(f"started '{name}' rc={r.returncode} {r.stdout.strip()[:120]}")


def daemon_alive(cfg) -> bool:
    url = f"http://127.0.0.1:{cfg.bind_port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            json.loads(r.read())
        return True
    except Exception:                                       # noqa: BLE001
        return False


def watch_alive(cfg) -> bool:
    """The watch owns data/radio.lock while it runs. sweep() clears a lock
    whose pid is gone, so a surviving lock means a live process. Never steal
    it (A3): if something else legitimately holds the radio, that is not a
    dead watch and starting another one would only fail."""
    airwave_lock.sweep(cfg.lock_path)
    return airwave_lock.read_lock(cfg.lock_path) is not None


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    cfg = airwave_config.load()

    if daemon_alive(cfg):
        d_msg = "daemon ok"
    else:
        d_msg = "daemon DOWN, restarting"
        log(d_msg)
        start_task(DAEMON_TASK)

    if watch_alive(cfg):
        w_msg = "watch ok"
    else:
        w_msg = "watch DOWN (radio lock free), restarting"
        log(w_msg)
        start_task(WATCH_TASK)

    # One quiet line when all is well, so the log is scannable rather than
    # thousands of identical heartbeats.
    if d_msg == "daemon ok" and w_msg == "watch ok":
        log("all ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
