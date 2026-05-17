"""narrate.py — AIRwave: AI narrator for the RF environment.

Scans the airwaves (ISM bands via rtl_433), then asks a local LLM (Ollama on
OnTopDesk @ port 11535) to narrate what's happening in plain English. The
killer demo: turn raw RF data into "Mary in 304 just got home, ran the
dishwasher; a Citroen pulled into the lot; weather sensor battery is dying."

Two modes:
    ONE-SHOT (default): scan, narrate, exit
    --watch: scan + narrate every N minutes, forever, remembering prior
             narratives so it can note changes over time

Usage:
    python narrate.py                                # one-shot: 120s scan + narrate
    python narrate.py --duration 300                 # 5 min scan
    python narrate.py --input captures/ism_x.jsonl   # skip scan, narrate existing log
    python narrate.py --model qwen2.5:14b-instruct   # different LLM
    python narrate.py --location "Apt 3B, downtown"  # geographic context

    python narrate.py --watch                        # continuous: scan + narrate forever
    python narrate.py --watch --interval 600         # narrate every 10 min (default)
    python narrate.py --watch --duration 60 --interval 300  # 1-min scans every 5 min

Requires:
    - rtl_433.exe + RTL-SDR connected (for new scans; --input bypasses this)
    - Ollama running at http://localhost:11535 with a chat model loaded
"""
from __future__ import annotations
import argparse, json, subprocess, sys, time, urllib.request, urllib.error
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)

OLLAMA_URL = "http://localhost:11535"
DEFAULT_MODEL = "qwen3:14b"


# ── Device taxonomy (model name -> friendly category) ────────────────────────
WEATHER_MODELS = {"oregon-thgr810", "oregon-thgr122n", "oria-wa150km",
                  "acurite-986", "acurite-tower", "bresser-3ch", "lacrosse-tx141"}
TPMS_MODELS = {"schrader", "citroen", "renault", "ford", "toyota", "honda",
               "subaru", "ave-tpms", "gm-tpms"}
CAR_REMOTE_MODELS = {"compustar-1wg3r", "compustar-2way", "ford-keyfob",
                     "honda-keyfob", "toyota-keyfob", "subaru-keyfob"}


# ── Run an ISM scan ──────────────────────────────────────────────────────────
def run_ism_scan(duration: int) -> Path:
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_path = CAPTURES / f"narrate_ism_{ts}.jsonl"
    print(f"[1/3] Capturing ISM band for {duration}s ...", flush=True)
    cmd = [sys.executable, str(HERE / "ism_scan.py"),
           "--duration", str(duration),
           "--bands", "433", "915",
           "--hop", "45",
           "--log", str(log_path)]
    subprocess.run(cmd, check=False, cwd=str(HERE))
    return log_path


# ── Parse rtl_433 JSONL ──────────────────────────────────────────────────────
def parse_ism_log(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


# ── Aggregate packets into structured state ──────────────────────────────────
def categorize(model: str, fields: dict) -> str:
    m = (model or "").lower()
    if fields.get("MeterType") == "Water":
        return "meter_water"
    if fields.get("MeterType") == "Gas":
        return "meter_gas"
    if m in WEATHER_MODELS or m.startswith("oregon") or m.startswith("acurite") or m.startswith("oria"):
        return "weather_sensor"
    if m in TPMS_MODELS:
        return "tpms"
    if m in CAR_REMOTE_MODELS or m.startswith("compustar"):
        return "car_remote"
    return "other"


def build_state(packets: list[dict], location: str, duration_s: int) -> dict:
    devices: dict[str, dict] = defaultdict(
        lambda: {"count": 0, "first_time": None, "last_time": None,
                 "readings": [], "fields": {}})
    for p in packets:
        key = f"{p.get('model', '?')}/{p.get('id', '?')}"
        d = devices[key]
        d["count"] += 1
        if d["first_time"] is None:
            d["first_time"] = p.get("time")
        d["last_time"] = p.get("time")
        for k in ("MeterType", "temperature_C", "humidity", "battery_ok",
                  "pressure_PSI", "Consumption"):
            if k in p:
                d["fields"][k] = p[k]
        if "Consumption" in p:
            d["readings"].append(p["Consumption"])

    by_category = defaultdict(list)
    for key, d in devices.items():
        model, dev_id = key.split("/", 1)
        info = {"model": model, "id": dev_id, "packets": d["count"],
                "first_seen": d["first_time"], "last_seen": d["last_time"],
                **d["fields"]}
        if d["readings"] and len(d["readings"]) > 1:
            delta = d["readings"][-1] - d["readings"][0]
            info["consumption_delta"] = delta
            info["consumption_first"] = d["readings"][0]
            info["consumption_last"] = d["readings"][-1]
        cat = categorize(model, d["fields"])
        by_category[cat].append(info)

    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "location": location,
        "scan_duration_seconds": duration_s,
        "total_unique_devices": len(devices),
        "total_packets": sum(d["count"] for d in devices.values()),
        "meters_water": by_category["meter_water"],
        "meters_gas": by_category["meter_gas"],
        "weather_sensors": by_category["weather_sensor"],
        "tpms_sensors": by_category["tpms"],
        "car_remotes": by_category["car_remote"],
        "other_devices": by_category["other"],
    }


# ── LLM call ─────────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are AIRwave, an AI narrator for the radio-frequency \
environment around the user. You receive structured JSON describing every \
wireless device, smart meter, TPMS, weather sensor, etc. detected by a \
software-defined radio in a short scan.

Your job: produce a SHORT (3-5 sentences), engaging, vivid paragraph that \
tells the user what's happening in their RF neighborhood right now. Like a \
friendly narrator with x-ray hearing.

Style rules:
- Plain English. No jargon. Skip device IDs unless one is notable.
- Make it human. If a water meter's reading went up, say "someone just ran \
the dishwasher" or "a shower finished". If a TPMS pinged, say "a car just \
pulled into the parking lot".
- Notice anomalies (low battery, strange temperatures, vacant-looking units).
- If nothing eventful happened, say so plainly.
- Be specific about counts ("seven smart meters in range").
- Don't list every device. Synthesize.
- NPR-weather-forecast cadence: calm, observational, mildly curious.
- In --watch mode, if previous narrations are provided, NOTICE CHANGES \
("a new car has arrived since last time", "the freezer sensor has gone silent") \
or note continuity ("still quiet, same as 20 minutes ago").
- Do NOT include "/no_think" tags, instructions, or meta-commentary. \
Just the narrative paragraph."""


def narrate(state: dict, model: str, ollama_url: str = OLLAMA_URL,
            prior_narratives: list[str] | None = None) -> str:
    prior_section = ""
    if prior_narratives:
        prior_section = "\n\nPrior narratives (most recent last):\n"
        for i, prev in enumerate(prior_narratives[-3:], 1):
            prior_section += f"  [{i}] {prev}\n"
        prior_section += "\nNotice any changes or continuity since these."

    user_prompt = (
        f"Scan timestamp: {state['timestamp']}\n"
        f"Location: {state['location']}\n"
        f"Scan duration: {state['scan_duration_seconds']}s\n"
        f"Total unique devices detected: {state['total_unique_devices']}\n"
        f"Total packets decoded: {state['total_packets']}\n\n"
        f"Structured device data:\n```json\n{json.dumps(state, indent=2)}\n```"
        f"{prior_section}\n\n"
        "Narrate this RF environment in 3-5 sentences. Make it vivid and human."
    )
    body = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0.7, "num_ctx": 8192},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{ollama_url}/api/chat", data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as e:
        return f"[Ollama unreachable at {ollama_url}: {e}]"
    return result.get("message", {}).get("content", "").strip()


# ── Main ─────────────────────────────────────────────────────────────────────
def one_shot(args, prior_narratives=None) -> str:
    """Run one scan + narrate cycle. Returns the narrative text."""
    if args.input:
        log_path = Path(args.input)
        print(f"[1/3] Using existing scan log: {log_path}", flush=True)
    else:
        log_path = run_ism_scan(args.duration)

    print(f"[2/3] Parsing detections from {log_path.name} ...", flush=True)
    packets = parse_ism_log(log_path)
    state = build_state(packets, args.location, args.duration)
    print(f"      {state['total_unique_devices']} unique devices, "
          f"{state['total_packets']} packets")

    print(f"[3/3] Asking {args.model} (via Ollama) to narrate ...", flush=True)
    t0 = time.time()
    narrative = narrate(state, args.model, args.ollama_url, prior_narratives)
    print(f"      LLM took {time.time() - t0:.1f}s")
    print()
    print("=" * 70)
    print("  AIRwave -- RF Environment Narrative")
    print("=" * 70)
    print(narrative)
    print("=" * 70)

    ts = time.strftime("%Y%m%d_%H%M%S")
    out_path = CAPTURES / f"narrate_{ts}.txt"
    out_path.write_text(
        f"[{state['timestamp']}] {state['location']}\n"
        f"Scan: {args.duration}s, {state['total_unique_devices']} devices, "
        f"{state['total_packets']} packets\n"
        f"Model: {args.model}\n\n{narrative}\n",
        encoding="utf-8",
    )
    state_path = CAPTURES / f"narrate_{ts}_state.json"
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(f"\nSaved narrative -> {out_path.name}")
    print(f"Saved state JSON -> {state_path.name}")

    return narrative


def watch_mode(args):
    """Loop forever: scan, narrate, log, sleep, repeat. Remember last 3 narrations."""
    rolling_log = CAPTURES / "narrate_watch_rolling.md"
    if not rolling_log.exists():
        rolling_log.write_text(
            f"# AIRwave continuous narration log — started "
            f"{datetime.now().isoformat(timespec='seconds')}\n\n"
            f"Location: {args.location}\n"
            f"Model: {args.model}\n"
            f"Scan: {args.duration}s every {args.interval}s\n\n---\n\n",
            encoding="utf-8")
    prior: list[str] = []
    iteration = 0
    try:
        while True:
            iteration += 1
            print(f"\n{'#' * 70}\n# AIRwave iteration {iteration} — "
                  f"{datetime.now().strftime('%H:%M:%S')}\n{'#' * 70}")
            t_start = time.time()
            narrative = one_shot(args, prior_narratives=prior)
            prior.append(narrative)
            prior = prior[-3:]  # keep last 3 only

            with rolling_log.open("a", encoding="utf-8") as f:
                f.write(f"## {datetime.now().isoformat(timespec='seconds')}\n\n"
                        f"{narrative}\n\n---\n\n")

            elapsed = time.time() - t_start
            sleep_for = max(0, args.interval - elapsed)
            if sleep_for > 0:
                print(f"\n[zzz] sleeping {sleep_for:.0f}s until next narration "
                      f"(next at {datetime.fromtimestamp(time.time() + sleep_for).strftime('%H:%M:%S')})")
                time.sleep(sleep_for)
    except KeyboardInterrupt:
        print(f"\n\nStopped after {iteration} narrations.")
        print(f"Rolling log: {rolling_log}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--duration", type=int, default=120,
                   help="seconds per scan (default 120)")
    p.add_argument("--interval", type=int, default=600,
                   help="seconds between narration cycles in --watch mode (default 600 = 10 min)")
    p.add_argument("--location", default="basement suite, SE Calgary")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--input", default=None,
                   help="Skip scan; use this existing rtl_433 JSONL log")
    p.add_argument("--ollama-url", default=OLLAMA_URL)
    p.add_argument("--watch", action="store_true",
                   help="Continuous mode: re-scan + re-narrate every --interval seconds")
    args = p.parse_args()

    if args.watch:
        if args.input:
            print("Note: --input ignored in --watch mode (each cycle does a fresh scan)")
            args.input = None
        watch_mode(args)
    else:
        one_shot(args)


if __name__ == "__main__":
    main()
