"""airwave_preflight.py — everything that must be true before the server binds (A6).

Order is A6's, exactly:
  1. mkdir data/, data/scans/, data/runs/
  2. venv_python exists              -> else FATAL, clear message
  3. rtl_433.exe resolves            -> else READ-ONLY mode, radio: unavailable
  4. stale-lock sweep (A3)
  5. create/verify schema, backfill if `packets` is empty

Step 3 is deliberately NOT fatal. Section 11 says "if rtl_433.exe is not found
at D:\\Tools\\rtl_433, STOP, do not guess" — A6 overrides that for the running
daemon: come up read-only and say so on /api/health rather than dying, so the
logging spine still serves history without a dongle.
"""
from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import airwave_config
import airwave_db as db
import airwave_ingest
import airwave_lock

# /api/health radio states.
RADIO_UNAVAILABLE = "unavailable"
RADIO_IDLE = "idle"
RADIO_LOCKED_FOREIGN = "locked-foreign"
RADIO_SCANNING = "scanning"  # P1


class PreflightFatal(RuntimeError):
    """A6 step 2: unrecoverable, the daemon must not bind."""


@dataclass
class PreflightResult:
    cfg: airwave_config.Config
    schema_version: str
    radio_state: str
    rtl433_exe: Path | None
    read_only: bool
    lock: airwave_lock.LockState
    counts: dict[str, int] = field(default_factory=dict)
    backfill: airwave_ingest.BackfillReport | None = None
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _resolve_rtl433(cfg: airwave_config.Config, warnings: list[str]) -> Path | None:
    """A6 step 3 + the A7 finding.

    ism_scan.py checks the hardcoded literal D:\\Tools\\rtl_433\\rtl_433.exe
    FIRST (ism_scan.py:30-34,37-45) and only falls back to PATH last. So A7's
    "daemon injects rtl433_dir into subprocess env PATH" is inert while that
    literal resolves — injection cannot override it. Harmless while config and
    literal agree; a silent wrong-binary scan if they ever diverge. Compare and
    warn rather than assume.
    """
    exe = cfg.rtl433_exe
    if exe.is_file():
        ism_literal = Path(r"D:\Tools\rtl_433\rtl_433.exe")
        if ism_literal.is_file() and ism_literal.resolve() != exe.resolve():
            warnings.append(
                f"config rtl433_dir resolves to {exe}, but ism_scan.py's first "
                f"hardcoded candidate {ism_literal} also exists and wins inside "
                f"that script. PATH injection cannot override it. Reconcile "
                f"before P1 runs a scan."
            )
        return exe

    found = shutil.which("rtl_433", path=str(cfg.rtl433_dir))
    if found:
        return Path(found)

    warnings.append(
        f"rtl_433.exe not found under {cfg.rtl433_dir} — starting READ-ONLY. "
        f"/api/health reports radio: unavailable and every RADIO tool will "
        f"refuse with a clear error instead of failing at scan time."
    )
    return None


def run(cfg: airwave_config.Config | None = None, do_backfill: bool = True) -> PreflightResult:
    cfg = cfg or airwave_config.load()
    warnings: list[str] = []
    notes: list[str] = []

    # 1. directories
    for d in (cfg.data_dir, cfg.scans_dir, cfg.runs_dir):
        d.mkdir(parents=True, exist_ok=True)
    notes.append(f"data dirs ready under {cfg.data_dir}")

    # 2. venv python — FATAL
    if not cfg.venv_python.is_file():
        raise PreflightFatal(
            f"venv_python does not exist: {cfg.venv_python}\n"
            f"  Fix the 'venv_python' key in {cfg.source} to point at the "
            f"interpreter that has this repo's dependencies installed."
        )
    notes.append(f"venv python ok: {cfg.venv_python}")

    # 3. rtl_433 — degrade to read-only, never die
    rtl433_exe = _resolve_rtl433(cfg, warnings)
    read_only = rtl433_exe is None
    if rtl433_exe:
        notes.append(f"rtl_433 ok: {rtl433_exe}")

    # 4. stale-lock sweep (A3). P0 owns no children, so any live pid is foreign.
    lock = airwave_lock.sweep(cfg.lock_path, owned_pids=())
    if lock.warning:
        warnings.append(lock.warning)

    if read_only:
        radio_state = RADIO_UNAVAILABLE
    elif lock.state == airwave_lock.LOCKED_FOREIGN:
        radio_state = RADIO_LOCKED_FOREIGN
    else:
        radio_state = RADIO_IDLE

    # 5. schema + conditional backfill
    schema_version = db.init_schema(cfg.db_path)
    if schema_version != db.SCHEMA_VERSION:
        warnings.append(
            f"database schema_version is {schema_version!r} but this build "
            f"expects {db.SCHEMA_VERSION!r} — HALT trigger 3 territory, "
            f"check before writing."
        )

    report = None
    conn = db.connect(cfg.db_path)
    try:
        c = db.counts(conn)
    finally:
        conn.close()

    if do_backfill and c["packets"] == 0:
        notes.append("packets table empty -> running backfill")
        report = airwave_ingest.backfill(cfg)
        notes.append(f"backfill: {report.summary()}")
        conn = db.connect(cfg.db_path)
        try:
            c = db.counts(conn)
        finally:
            conn.close()
    elif do_backfill:
        notes.append(f"packets table already has {c['packets']} row(s) -> backfill skipped")

    return PreflightResult(
        cfg=cfg,
        schema_version=schema_version,
        radio_state=radio_state,
        rtl433_exe=rtl433_exe,
        read_only=read_only,
        lock=lock,
        counts=c,
        backfill=report,
        warnings=warnings,
        notes=notes,
    )


def main() -> int:
    try:
        cfg = airwave_config.load()
    except airwave_config.ConfigError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    try:
        res = run(cfg)
    except PreflightFatal as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2

    for n in res.notes:
        print(f"   {n}")
    for w in res.warnings:
        print(f"!! {w}")
    print(f">> radio: {res.radio_state}   schema: {res.schema_version}   counts: {res.counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
