"""airwave_lock.py — radio pidfile + stale-lock recovery (AW-001, A3).

The dongle has exactly one owner. `data/radio.lock` holds
`{pid, scan_id, started}` and is the cross-process half of that guarantee;
the in-process asyncio lock is the other half and lands in P1.

A3, exactly:
  - lockfile absent                          -> FREE
  - present, pid not running                 -> DELETE it, warn, FREE
  - present, pid running, not our child      -> LOCKED_FOREIGN, refuse scans
Never silently steal the lock.

P0 owns no subprocesses, so any live pid in the lockfile is by definition
foreign. The `owned_pids` argument is the seam P1 plugs its children into.
"""
from __future__ import annotations

import ctypes
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# Lock states surfaced through /api/health.
FREE = "free"
LOCKED_OWNED = "locked-owned"
LOCKED_FOREIGN = "locked-foreign"

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5        # the pid exists, we just may not inspect it
_ERROR_INVALID_PARAMETER = 87   # the only code that actually means "no such pid"


@dataclass
class LockState:
    state: str
    pid: int | None = None
    scan_id: int | None = None
    started: str | None = None
    warning: str | None = None

    @property
    def is_free(self) -> bool:
        return self.state == FREE

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "pid": self.pid,
            "scan_id": self.scan_id,
            "started": self.started,
            "warning": self.warning,
        }


def pid_running(pid: int) -> bool:
    """True if `pid` is a live process.

    Biased towards True on purpose. A3's rule is "never silently steal the
    lock", so every ambiguous answer has to mean "still held" — reporting a
    live owner as dead deletes a lock that something else is really using, and
    P1 would then hand the dongle to a second process.

    Two Windows traps this has to dodge:
      - a terminated-but-unreaped process still opens, so the exit code is
        checked for STILL_ACTIVE;
      - OpenProcess fails with ACCESS_DENIED for a process owned by SYSTEM or
        another user (an elevated SDR++ or a service-hosted rtl_433). That
        means the pid EXISTS and we merely cannot inspect it. Only
        ERROR_INVALID_PARAMETER actually means "no such pid".
    """
    if pid is None or pid <= 0:
        return False

    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.SetLastError(0)
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            if err == _ERROR_INVALID_PARAMETER:
                return False       # genuinely gone
            if err == _ERROR_ACCESS_DENIED:
                return True        # exists, owned by someone we can't inspect
            return True            # unknown failure -> assume held
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True        # can't tell -> assume held
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:  # POSIX, for completeness
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_lock(lock_path: Path) -> dict[str, Any] | None:
    """Parse the pidfile. A corrupt file is treated as absent-but-noteworthy."""
    if not lock_path.is_file():
        return None
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"pid": None, "scan_id": None, "started": None, "_corrupt": True}
    if not isinstance(data, dict):
        return {"pid": None, "scan_id": None, "started": None, "_corrupt": True}
    return data


def write_lock(lock_path: Path, pid: int, scan_id: int | None) -> None:
    """P1 uses this on confirm. Present in P0 so the file format has one author."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": int(pid),
        "scan_id": scan_id,
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    lock_path.write_text(json.dumps(payload), encoding="utf-8")


def release_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def sweep(lock_path: Path, owned_pids: Iterable[int] | None = None) -> LockState:
    """A3 stale-lock recovery. Runs at daemon startup and before every scan."""
    owned = set(int(p) for p in (owned_pids or ()))
    data = read_lock(lock_path)

    if data is None:
        return LockState(state=FREE)

    if data.get("_corrupt"):
        release_lock(lock_path)
        return LockState(
            state=FREE,
            warning=f"radio.lock at {lock_path} was unreadable; deleted it",
        )

    raw_pid = data.get("pid")
    try:
        pid = int(raw_pid) if raw_pid is not None else None
    except (TypeError, ValueError):
        pid = None

    scan_id = data.get("scan_id")
    started = data.get("started")

    if pid is None:
        release_lock(lock_path)
        return LockState(
            state=FREE,
            warning=f"radio.lock at {lock_path} carried no pid; deleted it",
        )

    if not pid_running(pid):
        release_lock(lock_path)
        return LockState(
            state=FREE,
            pid=pid,
            scan_id=scan_id,
            started=started,
            warning=f"stale radio.lock (pid {pid} not running) deleted",
        )

    if pid in owned:
        return LockState(state=LOCKED_OWNED, pid=pid, scan_id=scan_id, started=started)

    return LockState(
        state=LOCKED_FOREIGN,
        pid=pid,
        scan_id=scan_id,
        started=started,
        warning=(
            f"pid {pid} holds the radio and is not a child of this daemon — "
            f"something else has the dongle (SDR++, a stray rtl_433, aetherlink). "
            f"Refusing scans; not stealing the lock."
        ),
    )
