"""airwave_ingest.py — JSONL -> SQLite (spec section 3, amendment A2).

Two entry points, one code path:

  backfill(cfg)          walk captures_dir, index every .jsonl found
  ingest_lines(conn, …)  what the P1 tailer will call per batch of live lines

Both go through INSERT OR IGNORE, so re-running backfill over the same
captures/ is a no-op (A2). Backfill deliberately writes NO `events` rows:
backfill is index construction, not observation, and emitting a "new device"
event for a device first heard three months ago would be a lie. The `new`
event path lives in ingest_lines() where P1 will pick it up for free.

Run standalone:  python airwave_ingest.py [--rebuild]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import airwave_config
import airwave_db as db


@dataclass
class FileReport:
    path: Path
    lines: int = 0
    parsed: int = 0
    inserted: int = 0
    skipped: int = 0
    error: str | None = None


@dataclass
class BackfillReport:
    files: list[FileReport] = field(default_factory=list)
    inserted: int = 0
    skipped: int = 0
    devices_new: int = 0

    @property
    def file_count(self) -> int:
        return len(self.files)

    def summary(self) -> str:
        return (f"{self.inserted} packet(s) inserted, {self.skipped} line(s) skipped, "
                f"{self.devices_new} new device(s), across {self.file_count} file(s)")


def iter_capture_files(captures_dir: Path) -> list[Path]:
    """Every .jsonl under captures_dir, recursively.

    Spec section 3 says `captures/*.jsonl`. This walks RECURSIVELY instead,
    because timemachine.py writes its corpus to
    captures/timemachine/YYYY-MM-DD/HH.jsonl (timemachine.py:41,54) and a
    non-recursive glob would silently miss the entire recorded history — which
    breaks section 3's own promise that the DB is rebuildable from JSONL.
    Strictly a superset of the spec'd behaviour; A2 makes it safe.
    """
    if not captures_dir.is_dir():
        return []
    return sorted(p for p in captures_dir.rglob("*.jsonl") if p.is_file())


def ingest_lines(
    conn: sqlite3.Connection,
    lines: Iterable[str],
    scan_id: int | None = None,
    emit_events: bool = False,
) -> tuple[int, int, set[str], list[dict]]:
    """Index a batch of raw JSONL lines.

    Returns (inserted, skipped, newly_seen_dev_keys, parsed_rows).
    `parsed_rows` is what the SSE hub broadcasts as `packet` frames.
    """
    rows, skipped = [], 0
    for line in lines:
        parsed = db.parse_line(line)
        if parsed is None:
            if line.strip():
                skipped += 1
            continue
        rows.append(parsed)

    if not rows:
        return 0, skipped, set(), []

    inserted, touched = db.insert_packets(conn, rows, scan_id=scan_id)
    newly_seen = db.refresh_devices(conn, touched)

    if emit_events and newly_seen:
        for key in sorted(newly_seen):
            ts = conn.execute(
                "SELECT first_seen FROM devices WHERE dev_key = ?", (key,)
            ).fetchone()
            db.insert_event(
                conn,
                ts=(ts["first_seen"] if ts else ""),
                kind="new",
                severity="info",
                dev_key=key,
                message=f"new device {key}",
            )

    return inserted, skipped, newly_seen, rows


def backfill(cfg: airwave_config.Config, rebuild: bool = False) -> BackfillReport:
    """Walk captures_dir and index everything. Idempotent (A2)."""
    report = BackfillReport()
    conn = db.connect(cfg.db_path)
    try:
        if rebuild:
            conn.execute("DELETE FROM packets")
            conn.execute("DELETE FROM devices")
            conn.commit()

        for path in iter_capture_files(cfg.captures_dir):
            fr = FileReport(path=path)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fp:
                    batch = fp.readlines()
            except OSError as exc:
                fr.error = str(exc)
                report.files.append(fr)
                continue

            fr.lines = len(batch)
            inserted, skipped, newly_seen, rows = ingest_lines(
                conn, batch, scan_id=None, emit_events=False
            )
            fr.parsed = len(rows)
            fr.inserted = inserted
            fr.skipped = skipped

            report.inserted += inserted
            report.skipped += skipped
            report.devices_new += len(newly_seen)
            report.files.append(fr)

        conn.commit()
    finally:
        conn.close()
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill AIRwave's SQLite index from captures/.")
    ap.add_argument("--rebuild", action="store_true",
                    help="wipe packets+devices first (JSONL on disk is untouched)")
    args = ap.parse_args()

    cfg = airwave_config.load()
    db.init_schema(cfg.db_path)
    print(f">> captures_dir {cfg.captures_dir}")
    print(f">> db           {cfg.db_path}")

    report = backfill(cfg, rebuild=args.rebuild)
    for fr in report.files:
        rel = fr.path.relative_to(cfg.captures_dir) if fr.path.is_relative_to(cfg.captures_dir) else fr.path
        if fr.error:
            print(f"   !! {rel}: {fr.error}")
        else:
            print(f"   {rel}: {fr.lines} line(s), {fr.inserted} inserted, {fr.skipped} skipped")
    print(f">> {report.summary()}")

    conn = db.connect(cfg.db_path)
    try:
        c = db.counts(conn)
        print(f">> totals: {c}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
