#!/usr/bin/env python3
"""airwave_export.py - export what AIRwave has heard.

Writes a timestamped bundle to exports/ containing CSVs you can open in Excel
and a Markdown report you can read or hand to someone.

  python airwave_export.py                    # last 24h
  python airwave_export.py --since 168        # last week
  python airwave_export.py --all              # everything in the index
  python airwave_export.py --redact           # safe to share: IDs masked
  python airwave_export.py --zip              # bundle it into one file

REDACTION MATTERS. Utility meter IDs and consumption totals identify specific
households on your street. --redact replaces each device ID with a stable
pseudonym (Water-01, Gas-03) and drops absolute consumption while KEEPING the
deltas, so the interesting part survives and the identifying part does not.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import airwave_config
import airwave_db

TS = "%Y-%m-%d %H:%M:%S"
LOCAL_OFFSET = None      # resolved at runtime from the OS


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_local(ts: str) -> str:
    """Stored timestamps are UTC (rtl_433). Exports are for humans, so they get
    local time, with the UTC value kept in its own column for traceability."""
    try:
        dt = datetime.strptime(str(ts)[:19], TS).replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime(TS)
    except (ValueError, TypeError):
        return str(ts or "")


class Redactor:
    """Stable pseudonyms within one export. The same physical device keeps the
    same alias across every file in the bundle, so the data stays analysable,
    but the alias is meaningless outside this bundle and cannot be reversed."""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self._seen: dict[str, str] = {}
        self._counts: dict[str, int] = defaultdict(int)

    def dev_id(self, model: str, dev_id: str, meter_type: str | None = None) -> str:
        if not self.enabled:
            return str(dev_id or "")
        key = f"{model}:{dev_id}"
        if key not in self._seen:
            kind = (meter_type or model or "dev").split()[0]
            self._counts[kind] += 1
            self._seen[key] = f"{kind}-{self._counts[kind]:02d}"
        return self._seen[key]

    def consumption(self, value):
        # Absolute readings are the identifying part and are also what a meter
        # is billed on. Deltas carry the story without carrying the identity.
        return "" if self.enabled else ("" if value is None else value)

    def raw(self, blob: str) -> str:
        return "" if self.enabled else blob


def fetch(conn, since_h: int | None):
    where, params = "", []
    if since_h is not None:
        cutoff = (utcnow() - timedelta(hours=since_h)).strftime(TS)
        where, params = "WHERE ts >= ?", [cutoff]
    packets = conn.execute(
        f"SELECT ts, model, dev_id, band_mhz, raw_json FROM packets {where} "
        f"ORDER BY ts ASC", params).fetchall()

    models = {}
    try:
        models = {r["model"]: dict(r) for r in conn.execute(
            "SELECT model, protocol, catalog_name, category, blurb, blurb_model "
            "FROM device_models").fetchall()}
    except Exception:                                       # noqa: BLE001
        pass

    brief = None
    try:
        brief = conn.execute(
            "SELECT created, model, text FROM narratives "
            "ORDER BY created DESC LIMIT 1").fetchone()
    except Exception:                                       # noqa: BLE001
        pass
    return packets, models, brief


def rollup(packets, red: Redactor) -> dict:
    """One row per physical device, with the consumption delta computed over
    the export window rather than lifted from the devices table (which holds
    the lifetime value and would misreport a 24h export)."""
    devs = {}
    for p in packets:
        try:
            d = json.loads(p["raw_json"])
        except (json.JSONDecodeError, TypeError):
            d = {}
        key = f"{p['model']}:{p['dev_id']}"
        e = devs.setdefault(key, {
            "model": p["model"], "dev_id": p["dev_id"],
            "meter_type": d.get("MeterType"), "packets": 0,
            "first_seen": p["ts"], "last_seen": p["ts"],
            "band_mhz": p["band_mhz"], "battery_ok": None,
            "first_c": None, "last_c": None,
            "temp_C": None, "humidity": None})
        e["packets"] += 1
        e["last_seen"] = p["ts"]
        if d.get("MeterType"):
            e["meter_type"] = d["MeterType"]
        if d.get("battery_ok") is not None:
            e["battery_ok"] = d["battery_ok"]
        for src, dst in (("temperature_C", "temp_C"), ("humidity", "humidity")):
            if d.get(src) is not None:
                e[dst] = d[src]
        c = d.get("Consumption")
        if c is not None:
            if e["first_c"] is None:
                e["first_c"] = c
            e["last_c"] = c

    for e in devs.values():
        delta = None
        try:
            if e["first_c"] is not None and e["last_c"] is not None:
                delta = float(e["last_c"]) - float(e["first_c"])
        except (TypeError, ValueError):
            delta = None
        e["delta"] = delta
        e["alias"] = red.dev_id(e["model"], e["dev_id"], e["meter_type"])
        hrs = None
        try:
            a = datetime.strptime(e["first_seen"][:19], TS)
            b = datetime.strptime(e["last_seen"][:19], TS)
            hrs = (b - a).total_seconds() / 3600
        except (ValueError, TypeError):
            pass
        e["per_hour"] = round(delta / hrs, 3) if (delta is not None and hrs) else None
    return devs


def write_devices_csv(path: Path, devs: dict, models: dict, red: Redactor):
    cols = ["device", "model", "product_name", "category", "meter_type",
            "packets", "first_seen_local", "last_seen_local", "band_mhz",
            "battery", "consumption_delta", "consumption_per_hour",
            "temperature_C", "humidity_pct"]
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for e in sorted(devs.values(), key=lambda x: -x["packets"]):
            m = models.get(e["model"], {})
            batt = {0: "LOW", 1: "ok"}.get(e["battery_ok"], "")
            w.writerow([
                e["alias"], e["model"], m.get("catalog_name", ""),
                m.get("category", ""), e["meter_type"] or "", e["packets"],
                to_local(e["first_seen"]), to_local(e["last_seen"]),
                e["band_mhz"] or "", batt,
                "" if e["delta"] is None else e["delta"],
                "" if e["per_hour"] is None else e["per_hour"],
                e["temp_C"] if e["temp_C"] is not None else "",
                e["humidity"] if e["humidity"] is not None else "",
            ])


def write_packets_csv(path: Path, packets, devs: dict, red: Redactor):
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp_local", "timestamp_utc", "device", "model",
                    "band_mhz", "consumption", "temperature_C", "humidity_pct",
                    "battery", "raw_json"])
        for p in packets:
            try:
                d = json.loads(p["raw_json"])
            except (json.JSONDecodeError, TypeError):
                d = {}
            key = f"{p['model']}:{p['dev_id']}"
            alias = devs.get(key, {}).get("alias", red.dev_id(p["model"], p["dev_id"]))
            batt = {0: "LOW", 1: "ok"}.get(d.get("battery_ok"), "")
            w.writerow([
                to_local(p["ts"]), p["ts"], alias, p["model"], p["band_mhz"] or "",
                red.consumption(d.get("Consumption")),
                d.get("temperature_C", ""), d.get("humidity", ""), batt,
                red.raw(p["raw_json"] or ""),
            ])


def write_report(path: Path, devs: dict, models: dict, brief, packets,
                 window: str, red: Redactor):
    by_cat = defaultdict(list)
    for e in devs.values():
        by_cat[models.get(e["model"], {}).get("category") or "unclassified"].append(e)

    L = []
    L.append("# AIRwave capture report\n")
    L.append(f"- Window: {window}")
    L.append(f"- Generated: {datetime.now().strftime(TS)} local")
    L.append(f"- Devices heard: {len(devs)}")
    L.append(f"- Packets: {len(packets)}")
    L.append(f"- Redacted: {'YES, safe to share' if red.enabled else 'NO, contains real device IDs'}")
    L.append("")
    if red.enabled:
        L.append("> Device IDs are replaced with pseudonyms that are stable within "
                 "this bundle only, and absolute meter readings are removed. "
                 "Consumption deltas are kept.\n")
    else:
        L.append("> This bundle contains real device identifiers and meter "
                 "readings for households other than your own. Do not publish "
                 "it. Re-run with --redact to produce a shareable version.\n")

    if brief:
        L.append("## Brief\n")
        L.append(brief["text"])
        L.append(f"\n*Written by {brief['model']} at {to_local(brief['created'])} local.*\n")

    L.append("## What was heard\n")
    for cat in sorted(by_cat):
        L.append(f"### {cat}\n")
        L.append("| device | product | packets | last heard | notes |")
        L.append("|---|---|---|---|---|")
        for e in sorted(by_cat[cat], key=lambda x: -x["packets"]):
            m = models.get(e["model"], {})
            notes = []
            if e["delta"] is not None:
                notes.append(f"+{e['delta']:.0f} over window")
            if e["per_hour"]:
                notes.append(f"{e['per_hour']:.1f}/hr")
            if e["battery_ok"] == 0:
                notes.append("battery LOW")
            if e["temp_C"] is not None:
                notes.append(f"{e['temp_C']}°C")
            if e["humidity"] is not None:
                notes.append(f"{e['humidity']}% RH")
            L.append(f"| {e['alias']} | {m.get('catalog_name') or e['model']} "
                     f"| {e['packets']} | {to_local(e['last_seen'])} "
                     f"| {', '.join(notes)} |")
        L.append("")

    L.append("## Files\n")
    L.append("- `devices.csv` one row per device, with window deltas")
    L.append("- `packets.csv` every packet in the window")
    L.append("- `report.md` this file\n")
    path.write_text("\n".join(L), encoding="utf-8")


def build_bundle(conn, since_h: int | None, redact: bool, outdir: Path) -> dict:
    """Generate a bundle into outdir. Importable so the daemon can serve an
    export in-process: this touches only SQLite and the filesystem, never the
    radio, so it does not conflict with AW-001 or spawn a subprocess."""
    packets, models, brief = fetch(conn, since_h)
    if not packets:
        return {"ok": False, "reason": "no packets in that window",
                "devices": 0, "packets": 0}
    red = Redactor(redact)
    devs = rollup(packets, red)
    outdir.mkdir(parents=True, exist_ok=True)
    window = "entire index" if since_h is None else f"last {since_h}h"
    write_devices_csv(outdir / "devices.csv", devs, models, red)
    write_packets_csv(outdir / "packets.csv", packets, devs, red)
    write_report(outdir / "report.md", devs, models, brief, packets, window, red)
    return {"ok": True, "devices": len(devs), "packets": len(packets),
            "window": window, "redacted": redact, "dir": str(outdir)}


def zip_dir(outdir: Path, zpath: Path) -> Path:
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(outdir.iterdir()):
            z.write(f, f.name)
    return zpath


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", type=int, default=24, help="window in hours")
    ap.add_argument("--all", action="store_true", help="everything in the index")
    ap.add_argument("--redact", action="store_true",
                    help="mask device IDs and drop absolute meter readings")
    ap.add_argument("--zip", action="store_true", help="bundle into one .zip")
    ap.add_argument("--out", default=None, help="output directory")
    args = ap.parse_args()

    cfg = airwave_config.load()
    conn = airwave_db.connect(cfg.db_path)
    since = None if args.all else args.since

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tag = "redacted" if args.redact else "full"
    root = Path(args.out) if args.out else Path(cfg.data_dir).parent / "exports"
    outdir = root / f"airwave_{stamp}_{tag}"

    # Same code path the daemon's Export button uses, so the two cannot drift.
    res = build_bundle(conn, since, args.redact, outdir)
    if not res["ok"]:
        print(f"nothing to export in that window (--since {args.since}); try --all")
        return 1

    print(f">> {res['devices']} device(s), {res['packets']} packet(s), {res['window']}")
    print(f">> {'REDACTED, safe to share' if args.redact else 'FULL, contains real device IDs'}")
    for f in sorted(outdir.iterdir()):
        print(f"   {f.name:14} {f.stat().st_size:>9,} bytes")

    if args.zip:
        zpath = zip_dir(outdir, root / f"{outdir.name}.zip")
        print(f">> zipped: {zpath}")
    print(f">> {outdir}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
