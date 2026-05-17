"""census.py — 60-second RF neighborhood demographic scan.

The fastest "wow demo" for RTL-SDR: point at the antenna, wait a minute,
get back a one-line summary of how many homes, cars, and weather stations
are quietly broadcasting around you.

Aggregates rtl_433 JSONL detections (live via ism_scan.py subprocess, or
from an existing capture) into demographic buckets:
  - Smart utility meters  -> approximate occupied units
  - TPMS sensors          -> cars within ~100 m
  - Compustar remotes     -> car-starter owners
  - Weather / sensor IDs  -> active weather setups
  - Acurite-986 fridge    -> fridge / freezer monitors

Usage:
    python census.py                                 # live 60 sec scan
    python census.py --duration 300                  # 5 min scan
    python census.py --input tests/census_sample.jsonl  # offline replay

Requires rtl_433 (via ism_scan.py) for live mode; stdlib only otherwise.
"""
from __future__ import annotations
import argparse, json, subprocess, sys, time
from collections import defaultdict
from pathlib import Path

# Best-effort UTF-8 stdout (so the · bullet and unit signs render on Windows).
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)

# ── Device taxonomy ──────────────────────────────────────────────────────────
SMART_METER_MODELS = {"SCMplus", "SCM", "ERT-SCM", "IDM", "NetIDM"}
TPMS_MODELS = {"Citroen", "Schrader", "Renault", "Ford", "Toyota", "Hyundai",
               "Jansite", "Truck", "Abarth124Spider", "PMV-107J", "Steelmate"}
REMOTE_STARTER_MODELS = {"Compustar-1WG3R", "Compustar"}
WEATHER_MODELS = {"Oregon-THGR810", "Oregon-WGR800", "Oria", "Acurite-Tower",
                  "Acurite-5n1", "Acurite-606TX", "Acurite-609TXC",
                  "Bresser-3CH", "Bresser-5in1", "LaCrosse-TX141Bv2",
                  "LaCrosse-TX", "Nexus-TH", "Fineoffset-WHx080",
                  "Ambient-F007TH", "TFA-Pool"}
FRIDGE_MODELS = {"Acurite-986"}  # 1R/2F channels = refrigerator/freezer probes

# Each smart-meter ID = one utility account; assume ~1.5 IDs per residence
# (most homes have a water meter; ~half also broadcast a gas meter on this band).
METERS_PER_RESIDENCE = 1.5


def classify(model: str) -> str | None:
    if model in SMART_METER_MODELS:
        return "meter"
    if model in TPMS_MODELS:
        return "tpms"
    if model in REMOTE_STARTER_MODELS:
        return "remote"
    if model in FRIDGE_MODELS:
        return "fridge"
    if model in WEATHER_MODELS:
        return "weather"
    return None


def aggregate(lines):
    """Walk JSONL lines, return demographic counts."""
    unique_meter_ids: set[str] = set()
    unique_tpms_ids: set[str] = set()
    unique_remote_ids: set[str] = set()
    unique_weather_ids: set[str] = set()
    unique_fridge_ids: set[str] = set()
    model_counts: dict[str, int] = defaultdict(int)
    unknown_keys: set[str] = set()
    total_packets = 0
    first_ts: str | None = None
    last_ts: str | None = None

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            pkt = json.loads(raw)
        except json.JSONDecodeError:
            continue
        total_packets += 1
        ts = pkt.get("time")
        if ts:
            if first_ts is None:
                first_ts = ts
            last_ts = ts
        model = pkt.get("model", "?")
        dev_id = str(pkt.get("id", "?"))
        model_counts[model] += 1
        bucket = classify(model)
        key = f"{model}/{dev_id}"
        if bucket == "meter":
            unique_meter_ids.add(key)
        elif bucket == "tpms":
            unique_tpms_ids.add(key)
        elif bucket == "remote":
            unique_remote_ids.add(key)
        elif bucket == "fridge":
            unique_fridge_ids.add(key)
        elif bucket == "weather":
            unique_weather_ids.add(key)
        else:
            unknown_keys.add(key)

    approx_units = max(1, round(len(unique_meter_ids) / METERS_PER_RESIDENCE)) \
        if unique_meter_ids else 0

    return {
        "approx_units": approx_units,
        "unique_meters": len(unique_meter_ids),
        "cars": len(unique_tpms_ids),
        "remotes": len(unique_remote_ids),
        "weather": len(unique_weather_ids),
        "fridges": len(unique_fridge_ids),
        "unknown_devices": len(unknown_keys),
        "total_packets": total_packets,
        "total_devices": (len(unique_meter_ids) + len(unique_tpms_ids)
                          + len(unique_remote_ids) + len(unique_weather_ids)
                          + len(unique_fridge_ids) + len(unknown_keys)),
        "model_counts": dict(model_counts),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "meter_ids": sorted(unique_meter_ids),
        "tpms_ids": sorted(unique_tpms_ids),
        "remote_ids": sorted(unique_remote_ids),
        "weather_ids": sorted(unique_weather_ids),
        "fridge_ids": sorted(unique_fridge_ids),
        "unknown_ids": sorted(unknown_keys),
    }


def one_liner(stats: dict, duration_s: int) -> str:
    clock = time.strftime("%H:%M")
    parts = [f"~{stats['approx_units']} units",
             f"{stats['cars']} cars",
             f"{stats['weather']} weather sensors"]
    if stats["fridges"]:
        parts.append(f"{stats['fridges']} fridge monitor{'s' if stats['fridges'] != 1 else ''}")
    if stats["remotes"]:
        parts.append(f"{stats['remotes']} car remote{'s' if stats['remotes'] != 1 else ''}")
    parts.append(f"{stats['total_devices']} total devices")
    return f"[CENSUS @ {clock} in {duration_s}s] " + " · ".join(parts)


def marketing_sentence(stats: dict) -> str:
    bits = []
    if stats["approx_units"]:
        bits.append(f"approximately {stats['approx_units']} occupied unit"
                    + ("s" if stats["approx_units"] != 1 else ""))
    if stats["cars"]:
        bits.append(f"{stats['cars']} car"
                    + ("s" if stats["cars"] != 1 else "")
                    + " in the parking lot")
    if stats["weather"]:
        bits.append(f"{stats['weather']} active weather sensor setup"
                    + ("s" if stats["weather"] != 1 else ""))
    if stats["fridges"]:
        bits.append(f"{stats['fridges']} refrigerator/freezer monitor"
                    + ("s" if stats["fridges"] != 1 else ""))
    if stats["remotes"]:
        bits.append(f"{stats['remotes']} remote car-starter"
                    + ("s" if stats["remotes"] != 1 else ""))
    if not bits:
        return "Detected no recognizable devices in this RF neighborhood."
    if len(bits) == 1:
        body = bits[0]
    else:
        body = ", ".join(bits[:-1]) + ", and " + bits[-1]
    return f"Detected {body} in this RF neighborhood."


def render_report(stats: dict, duration_s: int, source: str) -> str:
    lines = []
    lines.append(f"# RF Neighborhood Census")
    lines.append("")
    lines.append(f"- Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"- Source: `{source}`")
    lines.append(f"- Scan window: {duration_s}s")
    if stats["first_ts"] and stats["last_ts"]:
        lines.append(f"- Packet range: {stats['first_ts']} -> {stats['last_ts']}")
    lines.append(f"- Total packets: {stats['total_packets']}")
    lines.append(f"- Total unique devices: {stats['total_devices']}")
    lines.append("")
    lines.append("## Demographic summary")
    lines.append("")
    lines.append(f"> {marketing_sentence(stats)}")
    lines.append("")
    lines.append("| Category | Count | Notes |")
    lines.append("|---|---|---|")
    lines.append(f"| Approximate occupied units | **{stats['approx_units']}** "
                 f"| {stats['unique_meters']} unique smart-meter IDs ÷ ~{METERS_PER_RESIDENCE} per residence |")
    lines.append(f"| Cars (TPMS) | **{stats['cars']}** | unique tire-pressure sensor IDs |")
    lines.append(f"| Car-remote owners | **{stats['remotes']}** | unique Compustar IDs |")
    lines.append(f"| Weather / temp sensors | **{stats['weather']}** "
                 f"| Oregon / Acurite-Tower / Oria / Bresser / LaCrosse / Nexus / etc. |")
    lines.append(f"| Fridge / freezer monitors | **{stats['fridges']}** | Acurite-986 channels |")
    lines.append(f"| Unknown / unclassified | {stats['unknown_devices']} | not yet in taxonomy |")
    lines.append("")
    lines.append("## Model breakdown")
    lines.append("")
    lines.append("| Model | Packets |")
    lines.append("|---|---|")
    for model, n in sorted(stats["model_counts"].items(), key=lambda x: -x[1]):
        lines.append(f"| `{model}` | {n} |")
    lines.append("")

    def _id_list(title: str, ids: list[str]):
        if not ids:
            return
        lines.append(f"### {title}")
        lines.append("")
        for k in ids:
            lines.append(f"- `{k}`")
        lines.append("")

    lines.append("## Unique IDs by category")
    lines.append("")
    _id_list("Smart meters", stats["meter_ids"])
    _id_list("TPMS (cars)", stats["tpms_ids"])
    _id_list("Car remotes", stats["remote_ids"])
    _id_list("Weather sensors", stats["weather_ids"])
    _id_list("Fridge monitors", stats["fridge_ids"])
    _id_list("Unknown", stats["unknown_ids"])
    return "\n".join(lines)


def stream_live(duration_s: int):
    """Spawn ism_scan.py as a subprocess, yield JSONL lines until duration hits."""
    ism = HERE / "ism_scan.py"
    if not ism.is_file():
        raise FileNotFoundError(f"ism_scan.py not found alongside census.py at {ism}")
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = CAPTURES / f"census_scan_{timestamp}.jsonl"
    cmd = [sys.executable, str(ism), "--duration", str(duration_s),
           "--log", str(log_path), "--raw"]
    print(f">> spawning: {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    start = time.time()
    seen_offset = 0
    try:
        while True:
            elapsed = time.time() - start
            if elapsed >= duration_s + 2:
                break
            if log_path.is_file():
                with open(log_path, "r", encoding="utf-8", errors="replace") as fp:
                    fp.seek(seen_offset)
                    chunk = fp.read()
                    seen_offset = fp.tell()
                for line in chunk.splitlines():
                    if line.strip():
                        yield line
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n  (interrupted)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
    # Final flush
    if log_path.is_file():
        with open(log_path, "r", encoding="utf-8", errors="replace") as fp:
            fp.seek(seen_offset)
            for line in fp.read().splitlines():
                if line.strip():
                    yield line


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--duration", type=int, default=60,
                    help="seconds to scan (default 60, max 600)")
    ap.add_argument("--input", default=None,
                    help="read an existing JSONL capture instead of running ism_scan")
    args = ap.parse_args()

    if args.duration < 1 or args.duration > 600:
        ap.error("--duration must be between 1 and 600 seconds")

    if args.input:
        in_path = Path(args.input)
        if not in_path.is_file():
            ap.error(f"--input file not found: {in_path}")
        print(f">> reading capture: {in_path}")
        with open(in_path, "r", encoding="utf-8", errors="replace") as fp:
            lines = fp.readlines()
        source = str(in_path)
        # For replays, "duration" reflects scan window asked-for; actual span is in stats.
        duration_s = args.duration
    else:
        print(f">> live census: {args.duration}s scan via ism_scan.py")
        lines = list(stream_live(args.duration))
        source = "live rtl_433 via ism_scan.py"
        duration_s = args.duration

    stats = aggregate(lines)

    headline = one_liner(stats, duration_s)
    print()
    print(headline)
    print()
    print(marketing_sentence(stats))
    print()

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    report_path = CAPTURES / f"census_{timestamp}.md"
    report = render_report(stats, duration_s, source)
    report_path.write_text(report, encoding="utf-8")

    # Print the detail report to stdout as well
    print("-" * 80)
    print(report)
    print("-" * 80)
    print(f"\nFull report saved: {report_path}")


if __name__ == "__main__":
    main()
