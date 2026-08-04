#!/usr/bin/env python3
"""airwave_watch.py - continuous ISM watch with live DB ingest.

ism_scan.py --duration 0 already runs forever, but nothing indexes its log
while it runs. This supervises that process and tails its JSONL into SQLite
every few seconds, so the dashboard fills in live.

It takes data/radio.lock so /api/health honestly reports the dongle as busy
(A3 LOCKED-FOREIGN) instead of the daemon fighting it for the radio.

  python airwave_watch.py                       # 315/433/915, hop 60s
  python airwave_watch.py --bands 915 --hop 0   # park on one band
  Ctrl-C, or: python airwave_watch.py --stop
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import airwave_config
import airwave_db
import airwave_ingest
import airwave_lock

POLL_S = 15          # how often the tailer sweeps for new lines
STATUS_EVERY = 20    # print a heartbeat every N polls (~5 min)


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def stop_existing(cfg) -> int:
    """Kill a running watch and release the lock. Safe if nothing is running."""
    state = airwave_lock.sweep(cfg.lock_path)
    info = airwave_lock.read_lock(cfg.lock_path)
    if not info:
        print("no watch running (lock is free)")
        return 0
    pid = int(info.get("pid", 0))
    if pid and airwave_lock.pid_running(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"sent SIGTERM to watch pid {pid}")
        except OSError as e:
            print(f"could not signal pid {pid}: {e}")
            return 1
        for _ in range(20):
            time.sleep(0.5)
            if not airwave_lock.pid_running(pid):
                break
    airwave_lock.release_lock(cfg.lock_path)
    print(f"lock released (was {state})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bands", nargs="+", default=["315", "433", "915"],
                    choices=["315", "433", "868", "915"])
    ap.add_argument("--hop", type=int, default=60,
                    help="seconds per band; 0 parks on the first band")
    ap.add_argument("--stop", action="store_true", help="stop a running watch")
    args = ap.parse_args()

    cfg = airwave_config.load()
    if args.stop:
        return stop_existing(cfg)

    # A3: never steal a lock we do not own.
    airwave_lock.sweep(cfg.lock_path)
    held = airwave_lock.read_lock(cfg.lock_path)
    if held:
        log(f"radio already held: {held}. Refusing to start. "
            f"Use --stop, or clear whatever owns the dongle.")
        return 2

    # Under captures_dir, not data_dir, so a --rebuild backfill can restore
    # these runs from the JSONL like every other capture (spec S3).
    watch_dir = Path(cfg.captures_dir) / "watch"
    watch_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_path = watch_dir / f"watch_{stamp}.jsonl"
    log_path.touch()

    cmd = [sys.executable, str(Path(__file__).parent / "ism_scan.py"),
           "--duration", "0", "--bands", *args.bands,
           "--hop", str(args.hop if args.hop > 0 else 3600),
           "--log", str(log_path)]

    env = dict(os.environ)
    env["PATH"] = str(Path(cfg.rtl433_exe).parent) + os.pathsep + env.get("PATH", "")

    log(f"starting continuous watch on {'/'.join(args.bands)} MHz "
        f"(hop {args.hop}s)")
    log(f"log: {log_path}")
    # Keep the child's own output. Discarding it (DEVNULL) meant a failure to
    # open the dongle looked like a silent clean exit with nothing to debug.
    child_log = watch_dir / f"watch_{stamp}.child.log"
    child_fh = open(child_log, "w", encoding="utf-8", errors="replace")
    log(f"child output: {child_log}")
    proc = subprocess.Popen(cmd, env=env, stdout=child_fh,
                            stderr=subprocess.STDOUT,
                            cwd=str(Path(__file__).parent))
    airwave_lock.write_lock(cfg.lock_path, os.getpid(), None)
    log(f"radio lock taken by watch pid {os.getpid()} (child rtl_433 {proc.pid})")

    conn = airwave_db.connect(cfg.db_path)
    offset = 0
    polls = total_in = total_dev = 0
    try:
        while True:
            time.sleep(POLL_S)
            polls += 1
            if proc.poll() is not None:
                log(f"ism_scan exited with code {proc.returncode}. Stopping.")
                break

            # Read only what is new since last sweep. Partial trailing lines
            # are left for the next pass rather than parsed half-written.
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(offset)
                chunk = fh.read()
            if not chunk:
                continue
            if not chunk.endswith("\n"):
                cut = chunk.rfind("\n")
                if cut < 0:
                    continue
                chunk = chunk[:cut + 1]
            offset += len(chunk.encode("utf-8", errors="replace"))

            ins, skip, newly, _rows = airwave_ingest.ingest_lines(
                conn, chunk.splitlines(), scan_id=None, emit_events=True)
            conn.commit()
            total_in += ins
            total_dev += len(newly)
            for k in sorted(newly):
                log(f"NEW DEVICE  {k}")
            if polls % STATUS_EVERY == 0:
                log(f"alive · {total_in} packets indexed · "
                    f"{total_dev} new device(s) this run")
    except KeyboardInterrupt:
        log("interrupted")
    finally:
        log("stopping rtl_433 and releasing the radio lock")
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:                                   # noqa: BLE001
            proc.kill()
        airwave_lock.release_lock(cfg.lock_path)
        conn.close()
        log(f"done · {total_in} packets indexed this run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
