"""airwave_db.py — SQLite schema + store (spec section 3, amendments A1/A2).

JSONL on disk is canonical. This database is a DERIVED INDEX and is safe to
delete: `backfill` rebuilds it from captures/.

SCHEMA IS LOCKED AT THE P0 GATE (HALT trigger, section 11). Anything that needs
a column later must be added BEFORE the gate passes — which is exactly why A1
added `battery_ok` and why `scans.requested` is present here (see note below).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = "p0.1"

#: Bands ism_scan.py knows how to hop (ism_scan.py:61).
KNOWN_BANDS = (315, 433, 868, 915)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- Raw packet index. UNIQUE(...) is A2: backfill is idempotent, re-running it
-- over the same captures/ is a no-op instead of doubling every rate stat.
CREATE TABLE IF NOT EXISTS packets (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT    NOT NULL,
    scan_id   INTEGER NULL REFERENCES scans(scan_id) ON DELETE SET NULL,
    model     TEXT    NOT NULL,
    dev_id    TEXT    NOT NULL,
    band_mhz  INTEGER NULL,
    raw_json  TEXT    NOT NULL,
    raw_hash  TEXT    NOT NULL,       -- sha1 of the raw JSONL line (A2)
    UNIQUE(ts, model, dev_id, raw_hash)
);
CREATE INDEX IF NOT EXISTS ix_packets_ts   ON packets(ts DESC);
CREATE INDEX IF NOT EXISTS ix_packets_dev  ON packets(model, dev_id);
CREATE INDEX IF NOT EXISTS ix_packets_scan ON packets(scan_id);

-- Device rollup. Column set is A1, final and locked.
-- label / meter_type / battery_ok are NULLable on purpose; the UI renders NULL
-- as "unknown" and must never blank-crash (A1).
CREATE TABLE IF NOT EXISTS devices (
    dev_key          TEXT    PRIMARY KEY,   -- model + ':' + dev_id
    model            TEXT    NOT NULL,
    dev_id           TEXT    NOT NULL,
    first_seen       TEXT    NULL,
    last_seen        TEXT    NULL,
    packet_count     INTEGER NOT NULL DEFAULT 0,
    label            TEXT    NULL,          -- user-owned, never derived
    meter_type       TEXT    NULL,
    notes            TEXT    NULL,          -- user-owned, never derived
    battery_ok       INTEGER NULL,          -- 1 ok, 0 low, NULL unknown
    last_consumption TEXT    NULL,
    band_mhz         INTEGER NULL
);
CREATE INDEX IF NOT EXISTS ix_devices_last_seen ON devices(last_seen DESC);
CREATE INDEX IF NOT EXISTS ix_devices_model     ON devices(model);

-- Scan lifecycle. `requested` is NOT in spec section 3; it is added here,
-- pre-gate, because section 4's "pending jobs expire after 10 minutes" has
-- nothing to measure against otherwise (`started` is only set on confirm).
-- Adding it after the P0 gate would trip HALT trigger 3. Same reasoning A1
-- used for battery_ok. Unused in P0.
CREATE TABLE IF NOT EXISTS scans (
    scan_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    requested  TEXT    NULL,
    started    TEXT    NULL,
    ended      TEXT    NULL,
    kind       TEXT    NOT NULL,
    duration_s INTEGER NULL,
    bands      TEXT    NULL,       -- comma-joined, e.g. "315,433,915"
    jsonl_path TEXT    NULL,
    status     TEXT    NOT NULL,   -- pending|running|done|failed|cancelled|expired
    exit_code  INTEGER NULL
);
CREATE INDEX IF NOT EXISTS ix_scans_status ON scans(status);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    kind     TEXT NOT NULL,       -- new|missing|anomaly
    severity TEXT NOT NULL,       -- info|warn|alert
    dev_key  TEXT NULL,
    message  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_ts  ON events(ts DESC);
CREATE INDEX IF NOT EXISTS ix_events_sev ON events(severity);

-- Bookkeeping so "schema changed after the gate" is detectable, not a vibe.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


# ── Connection ───────────────────────────────────────────────────────────────

def connect(db_path: Path) -> sqlite3.Connection:
    """Open a short-lived connection. Callers close it; nothing is shared
    across threads, which keeps the async daemon out of sqlite3 threading
    trouble entirely."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(db_path: Path) -> str:
    """Create the schema if absent. Returns the stored schema version."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        cur = conn.execute("SELECT value FROM meta WHERE key='schema_version'")
        row = cur.fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            stored = SCHEMA_VERSION
        else:
            stored = row["value"]
        conn.commit()
        return stored
    finally:
        conn.close()


# ── Packet normalisation ─────────────────────────────────────────────────────

def raw_hash(line: str) -> str:
    """A2: sha1 of the raw JSONL line."""
    return hashlib.sha1(line.encode("utf-8", errors="replace")).hexdigest()


def band_from_packet(pkt: dict[str, Any]) -> int | None:
    """Snap rtl_433's `freq` (MHz) onto the band ism_scan.py was hopping.

    Returns None rather than guessing when the packet carries no frequency or
    it sits nowhere near a known band.
    """
    for key in ("freq", "freq1", "freq2"):
        val = pkt.get(key)
        if val is None:
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        best = min(KNOWN_BANDS, key=lambda b: abs(f - b))
        if abs(f - best) <= 12.0:
            return best
    return None


def normalise_ts(value: Any) -> str | None:
    """rtl_433 emits 'YYYY-MM-DD HH:MM:SS' under -M time:utc (ism_scan.py:68).

    Normalise the ISO-with-T / trailing-Z variants onto the same shape so plain
    string comparison keeps sorting chronologically — which is what
    timemachine.py already assumes (timemachine.py:44).
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1]
    if len(s) > 10 and s[10] == "T":
        s = s[:10] + " " + s[11:]
    return s


def battery_to_int(value: Any) -> int | None:
    """rtl_433 battery_ok is 1/0, sometimes a float, occasionally a string."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return 1 if float(value) >= 0.5 else 0
    s = str(value).strip().lower()
    if s in ("1", "ok", "true", "yes", "good"):
        return 1
    if s in ("0", "low", "false", "no", "bad"):
        return 0
    try:
        return 1 if float(s) >= 0.5 else 0
    except ValueError:
        return None


def dev_key_of(model: str, dev_id: str) -> str:
    """Spec section 3: dev_key = model + ':' + dev_id."""
    return f"{model}:{dev_id}"


def parse_line(line: str) -> dict[str, Any] | None:
    """Parse one rtl_433 JSONL line into packet columns. None if unusable."""
    line = line.strip()
    if not line or not line.startswith("{"):
        return None
    try:
        pkt = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(pkt, dict):
        return None

    ts = normalise_ts(pkt.get("time"))
    if ts is None:
        return None  # no timestamp = not indexable; counted as skipped

    model = str(pkt.get("model", "")).strip()
    if not model:
        return None
    dev_id = str(pkt.get("id", "")).strip()

    return {
        "ts": ts,
        "model": model,
        "dev_id": dev_id,
        "band_mhz": band_from_packet(pkt),
        "raw_json": line,
        "raw_hash": raw_hash(line),
        "pkt": pkt,
    }


# ── Writes ───────────────────────────────────────────────────────────────────

def insert_packets(
    conn: sqlite3.Connection,
    rows: Iterable[dict[str, Any]],
    scan_id: int | None = None,
) -> tuple[int, set[tuple[str, str]]]:
    """INSERT OR IGNORE the packets (A2). Returns (inserted_count, touched
    (model, dev_id) pairs). Touched includes duplicates so a device refresh
    after a partial re-run still converges."""
    inserted = 0
    touched: set[tuple[str, str]] = set()
    for r in rows:
        cur = conn.execute(
            "INSERT OR IGNORE INTO packets"
            " (ts, scan_id, model, dev_id, band_mhz, raw_json, raw_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (r["ts"], scan_id, r["model"], r["dev_id"],
             r["band_mhz"], r["raw_json"], r["raw_hash"]),
        )
        inserted += cur.rowcount or 0
        touched.add((r["model"], r["dev_id"]))
    return inserted, touched


def refresh_devices(
    conn: sqlite3.Connection,
    pairs: Iterable[tuple[str, str]] | None = None,
) -> set[str]:
    """Recompute the devices rollup FROM packets.

    Derived and order-independent, so backfilling files in any order converges
    on the same answer. User-owned columns (label, notes) are never touched.

    Returns the set of dev_keys that did not exist before this call.
    """
    if pairs is None:
        cur = conn.execute("SELECT DISTINCT model, dev_id FROM packets")
        pair_list = [(r["model"], r["dev_id"]) for r in cur.fetchall()]
    else:
        pair_list = sorted(set(pairs))

    newly_seen: set[str] = set()

    for model, dev_id in pair_list:
        key = dev_key_of(model, dev_id)

        agg = conn.execute(
            "SELECT MIN(ts) AS first_seen, MAX(ts) AS last_seen, COUNT(*) AS n"
            " FROM packets WHERE model = ? AND dev_id = ?",
            (model, dev_id),
        ).fetchone()
        if agg is None or agg["n"] == 0:
            continue

        latest = conn.execute(
            "SELECT raw_json, band_mhz FROM packets"
            " WHERE model = ? AND dev_id = ? ORDER BY ts DESC, id DESC LIMIT 1",
            (model, dev_id),
        ).fetchone()

        meter_type = battery_ok = last_consumption = None
        band_mhz = latest["band_mhz"] if latest else None
        if latest is not None:
            try:
                pkt = json.loads(latest["raw_json"])
            except json.JSONDecodeError:
                pkt = {}
            if isinstance(pkt, dict):
                mt = pkt.get("MeterType")
                meter_type = str(mt) if mt is not None else None
                battery_ok = battery_to_int(pkt.get("battery_ok"))
                cons = pkt.get("Consumption")
                last_consumption = str(cons) if cons is not None else None

        if band_mhz is None:
            fallback = conn.execute(
                "SELECT band_mhz FROM packets"
                " WHERE model = ? AND dev_id = ? AND band_mhz IS NOT NULL"
                " ORDER BY ts DESC, id DESC LIMIT 1",
                (model, dev_id),
            ).fetchone()
            band_mhz = fallback["band_mhz"] if fallback else None

        existed = conn.execute(
            "SELECT 1 FROM devices WHERE dev_key = ?", (key,)
        ).fetchone() is not None
        if not existed:
            newly_seen.add(key)

        conn.execute(
            "INSERT INTO devices"
            " (dev_key, model, dev_id, first_seen, last_seen, packet_count,"
            "  meter_type, battery_ok, last_consumption, band_mhz)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(dev_key) DO UPDATE SET"
            "   first_seen       = excluded.first_seen,"
            "   last_seen        = excluded.last_seen,"
            "   packet_count     = excluded.packet_count,"
            "   meter_type       = COALESCE(excluded.meter_type, devices.meter_type),"
            "   battery_ok       = COALESCE(excluded.battery_ok, devices.battery_ok),"
            "   last_consumption = COALESCE(excluded.last_consumption, devices.last_consumption),"
            "   band_mhz         = COALESCE(excluded.band_mhz, devices.band_mhz)",
            (key, model, dev_id, agg["first_seen"], agg["last_seen"], agg["n"],
             meter_type, battery_ok, last_consumption, band_mhz),
        )

    return newly_seen


def insert_event(
    conn: sqlite3.Connection,
    ts: str,
    kind: str,
    severity: str,
    dev_key: str | None,
    message: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO events (ts, kind, severity, dev_key, message) VALUES (?, ?, ?, ?, ?)",
        (ts, kind, severity, dev_key, message),
    )
    return int(cur.lastrowid or 0)


# ── Reads ────────────────────────────────────────────────────────────────────

def counts(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in ("packets", "devices", "scans", "events"):
        out[table] = int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
    return out


def query_devices(
    conn: sqlite3.Connection,
    since: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM devices"
    where, params = [], []
    if since:
        where.append("last_seen >= ?")
        params.append(since)
    if model:
        where.append("model LIKE ?")
        params.append(f"%{model}%")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY last_seen DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_packets(
    conn: sqlite3.Connection,
    limit: int = 200,
    dev_key: str | None = None,
    model: str | None = None,
    dev_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    sql = ("SELECT id, ts, scan_id, model, dev_id, band_mhz, raw_json,"
           " (model || ':' || dev_id) AS dev_key FROM packets")
    where, params = [], []
    if dev_key:
        where.append("(model || ':' || dev_id) = ?")
        params.append(dev_key)
    if model:
        where.append("model LIKE ?")
        params.append(f"%{model}%")
    if dev_id:
        where.append("dev_id LIKE ?")
        params.append(f"%{dev_id}%")
    if since:
        where.append("ts >= ?")
        params.append(since)
    if until:
        where.append("ts <= ?")
        params.append(until)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 5000)))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def query_scans(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM scans ORDER BY scan_id DESC LIMIT ?",
        (max(1, min(int(limit), 1000)),),
    ).fetchall()]


def query_events(
    conn: sqlite3.Connection,
    severity: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM events"
    params: list[Any] = []
    if severity:
        sql += " WHERE severity = ?"
        params.append(severity)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 1000)))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
