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
import os
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

import airwave_config
import airwave_db

# --- Backends -------------------------------------------------------------
# NVIDIA NIM free tier is the default: a 550B nemotron costs nothing and writes
# better prose than anything that fits in local VRAM. Ollama stays available as
# an offline fallback for when the box has no internet.
NIM_BASE = "https://integrate.api.nvidia.com/v1/chat/completions"
NIM_POOL = {                      # aliases mirror E:\Sherpa\tools\reviewers\yak.py
    "nemotron": "nvidia/nemotron-3-ultra-550b-a55b",
    "super":    "nvidia/nemotron-3-super-120b-a12b",
    "deepseek": "deepseek-ai/deepseek-v4-pro",
    "glm":      "z-ai/glm-5.2",
    "step":     "stepfun-ai/step-3.7-flash",
    "gptoss":   "openai/gpt-oss-120b",
}
DEFAULT_NIM = "nemotron"

# Ollama fallback only. Measured here on a one-sentence prompt: qwen3:14b never
# finished (kept "thinking" even with think off), qwen2.5:14b-instruct 62s,
# llama3.1:8b-instruct-q8_0 12s but ignored the system prompt entirely and
# described the JSON schema back instead of narrating.
DEFAULT_OLLAMA = "qwen2.5:14b-instruct"


def nvapi_key() -> str:
    """NVAPI_KEY from process env, falling back to HKCU\\Environment, because
    a non-interactive shell does not always inherit user env vars."""
    k = os.environ.get("NVAPI_KEY", "").strip()
    if k:
        return k
    try:
        import winreg
        reg = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment")
        return winreg.QueryValueEx(reg, "NVAPI_KEY")[0].strip()
    except (OSError, ImportError):
        return ""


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


def load_categories(conn) -> dict:
    """Categories from airwave_identify.py, which derives them from rtl_433's
    own decoder catalog. Ground truth beats guessing at the model string:
    'CodeAlarm-FRDPC2002' contains no word this file could match, so the naive
    heuristic filed three car remotes under 'other', left car_remotes empty,
    and the narrator reported them as having disappeared."""
    try:
        return {r["model"]: r["category"] for r in conn.execute(
            "SELECT model, category FROM device_models "
            "WHERE category IS NOT NULL").fetchall()}
    except Exception:                                       # noqa: BLE001
        return {}      # identify has not been run yet; fall back below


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


def build_state(conn, since_h: int, location: str, top: int = 12) -> dict:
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
    catmap = load_categories(conn)
    for info in cur.values():
        # Catalog category wins; the local heuristic is only a fallback for
        # models identify has not seen yet. Meters keep the water/gas split
        # because that comes from the packet's own MeterType field.
        cat = catmap.get(info["model"])
        local = categorize(info["model"], info)
        if local.startswith("meter_") or not cat:
            cat = local
        by_cat.setdefault(cat, []).append(info)

    # A 60-device dump is thousands of tokens and a 14B model just times out.
    # Keep the busiest per category and report the remainder as a count, so the
    # narrator still knows the true scale without reading every packet.
    trimmed_note = {}
    for cat, lst in by_cat.items():
        lst.sort(key=lambda i: i.get("packets", 0), reverse=True)
        if len(lst) > top:
            trimmed_note[cat] = f"showing busiest {top} of {len(lst)}"
            by_cat[cat] = lst[:top]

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
        "truncated": trimmed_note,
        "known_but_absent_this_window": missing_detail,
        # Only categories actually heard appear here. The previous version
        # emitted a fixed set of keys, so a category with nothing in it looked
        # like evidence those devices had vanished, and the narrator duly
        # reported car remotes as "turned off or no longer in use" while three
        # of them were transmitting.
        "note_on_categories":
            "Only categories heard in this window are listed. A category not "
            "present here was simply not heard; do NOT claim such devices "
            "disappeared, were switched off, or are no longer in use.",
        "devices_by_category": {k: v for k, v in sorted(by_cat.items())},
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


def _extract(payload: dict) -> str:
    """nemotron-class models stream thinking into reasoning_content and can
    leave content empty, so never report a blank narrative without checking."""
    msg = (payload.get("choices", [{}])[0].get("message")
           if payload.get("choices") else payload.get("message")) or {}
    text = (msg.get("content") or "").strip()
    if not text:
        text = (msg.get("reasoning_content") or "").strip()
    if "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    return text


def narrate(state: dict, model: str, backend: str, ollama_url: str,
            timeout: int = 900) -> str:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content":
            "Structured RF observations:\n```json\n"
            + json.dumps(state, indent=2) + "\n```\n\n"
            # Restated after the data on purpose. Smaller models weight the
            # tail of the prompt and will otherwise summarise the schema.
            "Now write the narrative paragraph described in your "
            "instructions. Describe what the radio environment DID: what "
            "changed, what is new, what went quiet. Do not describe the "
            "data structure, do not list field names, do not explain what "
            "the JSON contains. Prose only, 3-6 sentences."},
    ]

    if backend == "nim":
        key = nvapi_key()
        if not key:
            return "[NVAPI_KEY not found in env or HKCU\\Environment]"
        url, headers = NIM_BASE, {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }
        body = json.dumps({
            "model": NIM_POOL.get(model, model),
            "messages": messages,
            "temperature": 0.6,
            "max_tokens": 1200,
        }).encode()
    else:
        url, headers = f"{ollama_url}/api/chat", {"Content-Type": "application/json"}
        body = json.dumps({
            "model": model,
            "messages": messages,
            "stream": False,
            "think": False,          # reasoning buys nothing; build_state analysed
            "keep_alive": "30m",     # skip the cold VRAM load on a second run
            "options": {"temperature": 0.7},
        }).encode()

    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read())
    except Exception as e:                                  # noqa: BLE001
        return f"[{backend} call failed: {e}]"
    return _extract(payload) or "[model returned an empty narrative]"


NARRATIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS narratives (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created     TEXT NOT NULL,       -- UTC, like every other ts in this DB
    since_h     INTEGER,
    backend     TEXT,
    model       TEXT,
    devices     INTEGER,
    packets     INTEGER,
    text        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_narratives_created ON narratives(created DESC);
"""


def save_narrative(conn, state: dict, backend: str, model: str, text: str) -> int:
    conn.executescript(NARRATIVE_SCHEMA)
    cur = conn.execute(
        "INSERT INTO narratives (created, since_h, backend, model, devices, "
        "packets, text) VALUES (?,?,?,?,?,?,?)",
        (utcnow().strftime(TS), state.get("window_hours"), backend, model,
         state.get("total_unique_devices"), state.get("total_packets"), text))
    conn.commit()
    return cur.lastrowid


def main() -> int:
    # Big models emit real typography (U+2212 minus, en dashes, degree signs).
    # The default Windows console codepage is cp1252 and throws on them, which
    # would lose an otherwise perfectly good narrative at the very last step.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", type=int, default=24, help="window in hours")
    ap.add_argument("--location", default="basement suite, SE Calgary")
    ap.add_argument("--backend", choices=["nim", "ollama"], default="nim",
                    help="nim = free NVIDIA endpoints (default), ollama = local")
    ap.add_argument("--model", "--llm", dest="model", default=None,
                    help=f"NIM alias ({'/'.join(NIM_POOL)}) or an Ollama model")
    ap.add_argument("--top", type=int, default=12,
                    help="busiest N devices per category sent to the model")
    ap.add_argument("--ollama-url", default=None)
    ap.add_argument("--json", action="store_true", help="print state, skip LLM")
    ap.add_argument("--out", default=None, help="also write narrative here")
    ap.add_argument("--save", action="store_true",
                    help="store in the narratives table for the dashboard")
    args = ap.parse_args()
    if args.model is None:
        args.model = DEFAULT_NIM if args.backend == "nim" else DEFAULT_OLLAMA

    cfg = airwave_config.load()
    conn = airwave_db.connect(cfg.db_path)
    state = build_state(conn, args.since, args.location, top=args.top)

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
    print(f">> asking {args.model} via {args.backend} ...", flush=True)
    text = narrate(state, args.model, args.backend,
                   args.ollama_url or cfg.ollama_url)
    print()
    print(text)
    # A failed call returns a bracketed error string. Never store that as if it
    # were a brief, or the dashboard greets you with a stack trace at breakfast.
    failed = text.startswith("[") and text.endswith("]")
    if args.save and not failed:
        nid = save_narrative(conn, state, args.backend, args.model, text)
        print(f"\n>> saved as narrative #{nid}")
    elif args.save:
        print("\n>> NOT saved: the model call failed")
        return 1
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
