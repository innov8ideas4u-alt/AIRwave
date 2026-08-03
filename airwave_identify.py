#!/usr/bin/env python3
"""airwave_identify.py - turn rtl_433 decoder names into plain English.

The JSON `model` field is a decoder shorthand ("Oria-WA150KM"), but rtl_433
already ships the full product name in its own protocol catalog ("Oria WA150KM
freezer and fridge thermometer"). That catalog is ground truth, so it is layer
one. Layer two optionally asks a local LLM for a short "what is this and why is
it transmitting" blurb, stored separately and clearly marked as inferred.

  python airwave_identify.py                 # catalog match only
  python airwave_identify.py --describe      # + LLM blurbs for new models
  python airwave_identify.py --show          # print what is known
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import airwave_config
import airwave_db

DEFAULT_MODEL = "qwen3:14b"
CATALOG_RE = re.compile(r"^\s*\[(\d+)\]\*?\s+(.*\S)\s*$")


def norm(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(s or "")).upper()


def tokens(s: str) -> list[str]:
    return [t for t in re.split(r"[^A-Za-z0-9]+", str(s or "")) if t]


SCHEMA = """
CREATE TABLE IF NOT EXISTS device_models (
    model         TEXT PRIMARY KEY,
    protocol      INTEGER,
    catalog_name  TEXT,
    match_quality TEXT,      -- exact | tokens | partial | none
    category      TEXT,
    blurb         TEXT,      -- LLM-written, INFERRED, may be wrong
    blurb_model   TEXT,
    updated       TEXT
);
"""


def load_catalog(rtl433_exe: str) -> list[tuple[int, str]]:
    """rtl_433 -R help prints every decoder it knows. It does not open the
    radio, so this is safe while a watch holds the dongle."""
    try:
        r = subprocess.run([rtl433_exe, "-R", "help"], capture_output=True,
                           text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"could not run rtl_433: {e}", file=sys.stderr)
        return []
    out = []
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        m = CATALOG_RE.match(line)
        if m:
            out.append((int(m.group(1)), m.group(2)))
    return out


def match(model: str, catalog: list[tuple[int, str]]):
    """Exact substring first, then all-tokens-present, then best partial.
    Returns (protocol, catalog_name, quality)."""
    nm = norm(model)
    for pid, name in catalog:
        if nm and nm in norm(name):
            return pid, name, "exact"

    toks = [t.upper() for t in tokens(model)]
    if toks:
        for pid, name in catalog:
            nn = norm(name)
            if all(t in nn for t in toks):
                return pid, name, "tokens"

    best, best_score = None, 0
    for pid, name in catalog:
        nn = norm(name)
        score = sum(1 for t in toks if t in nn)
        if score > best_score:
            best, best_score = (pid, name), score
    if best and best_score:
        return best[0], best[1], "partial"
    return None, None, "none"


# Curated blurbs outrank the LLM. These are either too important to leave to a
# guess, or the catalog name is vague enough that a model will confabulate.
# FS20 is the cautionary example: qwen called it a temperature/humidity sensor.
# It is actually ELV's German home-automation switching and heating-control
# radio system, which is a completely different thing.
CURATED = {
    "SCMplus": ("utility meter",
        "A utility smart meter (gas, water or electric) bolted to a building, "
        "broadcasting its running consumption total in the clear so the utility "
        "can read it from the street."),
    "SCM": ("utility meter",
        "An older-format utility smart meter broadcasting its consumption total "
        "unencrypted for drive-by meter reading."),
    "IDM": ("utility meter",
        "A utility smart meter sending interval data, a series of recent usage "
        "readings rather than one running total."),
    "FS20": ("home automation",
        "ELV FS20 home-automation gear, a German system for wireless light "
        "switches, sockets and heating control. Not a weather sensor."),
    "FHT": ("home automation",
        "ELV FHT heating control, a wireless thermostat and radiator valve "
        "system used with FS20 home automation."),
}


def categorize(catalog_name: str, model: str) -> str:
    s = (str(catalog_name or "") + " " + str(model or "")).lower()
    pairs = [
        ("tpms", "tyre pressure sensor"),
        ("consumption message", "utility meter"),
        ("interval data", "utility meter"),
        ("water meter", "utility meter"),
        ("remote", "remote control / key fob"),
        ("key fob", "remote control / key fob"),
        ("doorbell", "doorbell"),
        ("smoke", "smoke / safety alarm"),
        ("alarm", "alarm / security"),
        ("security", "alarm / security"),
        ("thermometer", "thermometer"),
        ("fridge", "fridge / freezer probe"),
        ("freezer", "fridge / freezer probe"),
        ("weather", "weather sensor"),
        ("temperature", "temperature sensor"),
        ("humid", "temperature sensor"),
        ("rain", "weather sensor"),
        ("wind", "weather sensor"),
        ("soil", "garden sensor"),
        ("pool", "pool / spa sensor"),
        ("switch", "remote switch"),
        ("blind", "blinds / shades"),
        ("scale", "scale"),
        ("tracker", "tracker"),
    ]
    for needle, label in pairs:
        if needle in s:
            return label
    return "unclassified"


BLURB_PROMPT = """You are labelling radio devices for a dashboard.

You are given a device's OFFICIAL product name, taken from the rtl_433 decoder
catalog. It is correct. Do not contradict it, do not rename it.

Write ONE sentence, 25 words or fewer, in plain English, answering: what is this
thing and where in a home or vehicle would it normally be. Then, if useful, a
very short second sentence on why it is transmitting.

Do not speculate about the owner. Do not mention radio frequencies, rtl_433,
decoders, or that you were given a name. No preamble, no quotes, no bullets.
If the official name is too vague to say anything useful, reply exactly:
NO_BLURB"""


def blurb(catalog_name: str, model: str, llm: str, url: str) -> str | None:
    body = json.dumps({
        "model": llm,
        "messages": [
            {"role": "system", "content": BLURB_PROMPT},
            {"role": "user", "content":
                f"Official name: {catalog_name}\nDecoder shorthand: {model}"},
        ],
        "stream": False,
        "options": {"temperature": 0.3},
    }).encode()
    req = urllib.request.Request(f"{url}/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            payload = json.loads(r.read())
    except Exception as e:                                  # noqa: BLE001
        print(f"  ! ollama: {e}", file=sys.stderr)
        return None
    msg = payload.get("message", {}) or {}
    text = (msg.get("content") or "").strip()
    if not text:
        text = (msg.get("reasoning_content") or "").strip()
    if "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    text = text.strip().strip('"')
    return None if (not text or "NO_BLURB" in text) else text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--describe", action="store_true",
                    help="ask the local LLM for a blurb on models lacking one")
    ap.add_argument("--redescribe", action="store_true",
                    help="regenerate blurbs even where one exists")
    ap.add_argument("--show", action="store_true", help="print and exit")
    ap.add_argument("--llm", default=DEFAULT_MODEL)
    ap.add_argument("--ollama-url", default=None)
    args = ap.parse_args()

    cfg = airwave_config.load()
    conn = airwave_db.connect(cfg.db_path)
    conn.executescript(SCHEMA)
    conn.commit()

    if args.show:
        rows = conn.execute(
            "SELECT model, protocol, catalog_name, match_quality, category, "
            "blurb FROM device_models ORDER BY model").fetchall()
        for r in rows:
            print(f"{r['model']}  [{r['protocol']}] {r['match_quality']}")
            print(f"   {r['catalog_name']}")
            print(f"   category: {r['category']}")
            if r["blurb"]:
                print(f"   blurb: {r['blurb']}")
        print(f"\n{len(rows)} model(s) known")
        return 0

    catalog = load_catalog(cfg.rtl433_exe)
    if not catalog:
        print("no catalog available; is rtl433_dir correct in config.json?")
        return 1
    print(f"catalog: {len(catalog)} decoders")

    models = [r[0] for r in conn.execute(
        "SELECT DISTINCT model FROM packets WHERE model IS NOT NULL").fetchall()]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for m in sorted(models):
        pid, name, quality = match(m, catalog)
        cat = categorize(name or "", m)
        conn.execute(
            "INSERT INTO device_models (model, protocol, catalog_name, "
            "match_quality, category, updated) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(model) DO UPDATE SET protocol=excluded.protocol, "
            "catalog_name=excluded.catalog_name, "
            "match_quality=excluded.match_quality, "
            "category=excluded.category, updated=excluded.updated",
            (m, pid, name, quality, cat, now))
        flag = "" if quality in ("exact", "tokens") else "  <-- weak match"
        print(f"  {m:22} [{pid}] {quality:8} {name}{flag}")

    # Curated wins over anything the LLM produced, and is never overwritten.
    for cm, (cat, text) in CURATED.items():
        conn.execute(
            "UPDATE device_models SET blurb=?, blurb_model='curated', "
            "category=?, updated=? WHERE model=?", (text, cat, now, cm))
    conn.commit()
    conn.commit()

    if args.describe or args.redescribe:
        url = args.ollama_url or cfg.ollama_url
        where = "" if args.redescribe else "AND (blurb IS NULL OR blurb = '')"
        todo = conn.execute(
            f"SELECT model, catalog_name FROM device_models "
            f"WHERE catalog_name IS NOT NULL "
            f"AND (blurb_model IS NULL OR blurb_model != 'curated') "
            f"{where}").fetchall()
        print(f"\ndescribing {len(todo)} model(s) via {args.llm} ...")
        for r in todo:
            b = blurb(r["catalog_name"], r["model"], args.llm, url)
            if b:
                conn.execute("UPDATE device_models SET blurb=?, blurb_model=?, "
                             "updated=? WHERE model=?", (b, args.llm, now, r["model"]))
                conn.commit()
                print(f"  {r['model']}: {b}")
            else:
                print(f"  {r['model']}: (no blurb)")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
