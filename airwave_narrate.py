#!/usr/bin/env python3
"""airwave_narrate.py - history-aware narrator.

narrate.py narrates ONE scan from ONE JSONL. This narrates the SQLite index,
so it can see across every scan ever ingested: consumption rates, devices that
went quiet, devices that are brand new, batteries that have been dying for
months. Read-only. Never opens the radio.

  python airwave_narrate.py                       # last 24h
  python airwave_narrate.py --since 168           # last week
  python airwave_narrate.py --json                # state only, no LLM
  python airwave_narrate.py --model qwen3:14b
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

import airwave_config
import airwave_db

DEFAULT_MODEL = "qwen3:14b"
TS = "%Y-%m-%d %H:%M:%S"


def utcnow() -> datetime:
    """rtl_433 timestamps packets in UTC. Comparing them against local time
    yields negative ages (MDT is UTC-6), so every age here is computed in UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_ts(value):
    try:
        return datetime.strptime(str(value)[:19], TS)
    except (ValueError, TypeError):
        return None


def categorize(model: str, fields: dict) -> str:
    m = (model or "").lower()
    if "scm" in m:
        mt = str(fields.get("MeterType", "")).lower()
        if "water" in mt:
            return "meter_water"
        if "gas" in mt or "elec" in mt:
            return "meter_gas"
        return "meter_other"
    if any(k in m for k in ("oregon", "acurite", "ambient", "lacrosse", "thgr", "wh")):
        return "weather_sensor"
    if "tpms" in m or fields.get("pressure_PSI") is not None:
        return "tpms"
    if any(k in m for k in ("remote", "keyfob", "fob", "honeywell", "door")):
        return "car_remote"
    return "other"


def collect(conn: sqlite3.Connection, since_h: int) -> dict:
    """Roll every packet in the window up per device, with rates and gaps."""
    now = utcnow()
    cutoff = (now - timedelta(hours=since_h)).strftime(TS)
    rows = conn.execute(
        "SELECT ts, model, dev_id, model || ':' || dev_id AS dev_key, raw_json "
        "FROM packets WHERE ts >= ? ORDER BY ts ASC", (cutoff,)).fetchall()

    devs: dict[str, dict] = {}
    for r in rows:
        try:
            d = json.loads(r["raw_json"])
        except (json.JSONDecodeError, TypeError):
            d = {}
        e = devs.setdefault(r["dev_key"], {
            "model": r["model"], "id": r["dev_id"], "packets": 0,
            "first_seen": r["ts"], "last_seen": r["ts"],
            "readings": [], "fields": {}})
        e["packets"] += 1
        e["last_seen"] = r["ts"]
        for k in ("MeterType", "temperature_C", "humidity", "battery_ok",
                  "pressure_PSI", "channel"):
            if k in d:
                e["fields"][k] = d[k]
        if d.get("Consumption") is not None:
            e["readings"].append((r["ts"], d["Consumption"]))
    return devs


def enrich(devs: dict, now: datetime) -> dict:
    """Turn raw rollups into the things a narrator can actually say."""
    out = {}
    for key, e in devs.items():
        info = {"model": e["model"], "id": e["id"], "packets": e["packets"],
                "first_seen": e["first_seen"], "last_seen": e["last_seen"],
                **e["fields"]}

        last = parse_ts(e["last_seen"])
        if last:
            quiet_min = round((now - last).total_seconds() / 60, 1)
            info["quiet_for_minutes"] = quiet_min
            info["status"] = "active" if quiet_min < 90 else "silent"

        rs = e["readings"]
        if len(rs) > 1:
            first_ts, first_v = rs[0]
            last_ts, last_v = rs[-1]
            try:
                delta = float(last_v) - float(first_v)
            except (TypeError, ValueError):
                delta = None
            if delta is not None:
                info["consumption_first"] = first_v
                info["consumption_last"] = last_v
                info["consumption_delta"] = round(delta, 3)
                a, b = parse_ts(first_ts), parse_ts(last_ts)
                if a and b and b > a:
                    hrs = (b - a).total_seconds() / 3600
                    info["consumption_per_hour"] = round(delta / hrs, 3)
                info["usage"] = "in use" if delta > 0 else "no measurable usage"
        elif rs:
            info["consumption_last"] = rs[0][1]
        if e["fields"].get("battery_ok") == 0:
            info["battery"] = "LOW"
        elif e["fields"].get("battery_ok") == 1:
            info["battery"] = "ok"
        out[key] = info
    return out


def build_state(conn, since_h: int, location: str) -> dict:
    """Current window, plus what changed against all prior history."""
    now = utcnow()
    cur = enrich(collect(conn, since_h), now)

    # Lifetime view, so "new" means genuinely never heard before this window.
    all_keys = {r["dev_key"] for r in conn.execute(
        "SELECT DISTINCT model || ':' || dev_id AS dev_key FROM packets").fetchall()}
    cutoff = (now - timedelta(hours=since_h)).strftime(TS)
    prior_keys = {r["dev_key"] for r in conn.execute(
        "SELECT DISTINCT model || ':' || dev_id AS dev_key FROM packets "
        "WHERE ts < ?", (cutoff,)).fetchall()}

    new_devices = sorted(set(cur) - prior_keys)
    missing = sorted(prior_keys - set(cur))
    missing_detail = []
    for k in missing[:20]:
        r = conn.execute(
            "SELECT model, dev_id, last_seen FROM devices WHERE dev_key = ?",
            (k,)).fetchone()
        if r:
            missing_detail.append({"model": r["model"], "id": r["dev_id"],
                                   "last_seen": r["last_seen"]})

    by_cat: dict[str, list] = {}
    for info in cur.values():
        by_cat.setdefault(categorize(info["model"], info), []).append(info)

    span = conn.execute(
        "SELECT MIN(ts) a, MAX(ts) b FROM packets").fetchone()

    return {
        "timestamp": now.isoformat(timespec="seconds"),
        "location": location,
        "window_hours": since_h,
        "total_unique_devices": len(cur),
        "total_packets": sum(i["packets"] for i in cur.values()),
        "index_covers": {"earliest_packet": span["a"], "latest_packet": span["b"],
                         "lifetime_devices": len(all_keys)},
        "new_since_before_window": new_devices,
        "known_but_absent_this_window": missing_detail,
        "meters_water": by_cat.get("meter_water", []),
        "meters_gas": by_cat.get("meter_gas", []),
        "meters_other": by_cat.get("meter_other", []),
        "weather_sensors": by_cat.get("weather_sensor", []),
        "tpms_sensors": by_cat.get("tpms", []),
        "car_remotes": by_cat.get("car_remote", []),
        "other_devices": by_cat.get("other", []),
    }


SYSTEM_PROMPT = """You are AIRwave, narrating the radio-frequency environment \
around the user from software-defined-radio captures.

You receive structured JSON covering a TIME WINDOW, not a single scan, plus \
what changed relative to everything recorded before it.

Write 3-6 sentences, vivid but factual. Priorities, in order:
1. Change over time. Consumption deltas and per-hour rates are the story: a \
meter climbing means somebody is home and using something. Say so.
2. Devices newly heard, and known devices that have gone quiet.
3. Batteries reported LOW, and how long that device has been transmitting.
4. Ambient conditions from weather sensors.

Rules: never invent a device, reading or trend that is not in the JSON. If a \
field is absent, say nothing about it rather than guessing. Do not list every \
device; pick what is interesting. No preamble, no bullet points, no headings, \
just the paragraph. Do not mention JSON, fields, or that you were given data."""


def narrate(state: dict, model: str, ollama_url: str, timeout: int = 180) -> str:
    body = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content":
                "Structured RF observations:\n```json\n"
                + json.dumps(state, indent=2) + "\n```"},
        ],
        "stream": False,
        "options": {"temperature": 0.7},
    }).encode()
    req = urllib.request.Request(
        f"{ollama_url}/api/chat", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read())
    except Exception as e:                                  # noqa: BLE001
        return f"[Ollama unreachable at {ollama_url}: {e}]"

    msg = payload.get("message", {}) or {}
    # Nemotron-class and reasoning models leave content empty and stream into
    # reasoning_content. Fall back so we never print a blank narrative.
    text = (msg.get("content") or "").strip()
    if not text:
        text = (msg.get("reasoning_content") or "").strip()
    if "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    return text or "[model returned an empty narrative]"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", type=int, default=24, help="window in hours")
    ap.add_argument("--location", default="basement suite, SE Calgary")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--ollama-url", default=None)
    ap.add_argument("--json", action="store_true", help="print state, skip LLM")
    ap.add_argument("--out", default=None, help="also write narrative here")
    args = ap.parse_args()

    cfg = airwave_config.load()
    conn = airwave_db.connect(cfg.db_path)
    state = build_state(conn, args.since, args.location)

    if args.json:
        print(json.dumps(state, indent=2))
        return 0

    if state["total_unique_devices"] == 0:
        print(f"Nothing heard in the last {args.since}h. "
              f"Index holds {state['index_covers']['lifetime_devices']} device(s) "
              f"overall; widen with --since.")
        return 0

    print(f">> {state['total_unique_devices']} device(s), "
          f"{state['total_packets']} packet(s) in the last {args.since}h")
    print(f">> asking {args.model} via Ollama ...", flush=True)
    text = narrate(state, args.model, args.ollama_url or cfg.ollama_url)
    print()
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
