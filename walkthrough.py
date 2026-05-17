"""walkthrough.py — walk through a room/building with the SDR, get a wireless device inventory.

Wraps ism_scan.py (or re-analyzes an existing .jsonl) and produces a clean human-readable
markdown report grouping detections by device type with plain-English labels, key readings,
battery state, and anomaly flags.

Usage:
    python walkthrough.py                                    # 5 min default scan, all 3 bands
    python walkthrough.py --duration 600 --location "Apt 3B kitchen"
    python walkthrough.py --input tests/walkthrough_sample.jsonl
    python walkthrough.py --input captures/ism_20260516_173123.jsonl --location "Garage"

Writes a markdown report to captures/walkthrough_<timestamp>.md and prints it to stdout.
Python 3.13, stdlib only, no new dependencies.
"""
from __future__ import annotations
import argparse, json, subprocess, sys, time
from collections import defaultdict
from pathlib import Path

# Force stdout to UTF-8 so °, em-dashes etc. render cleanly on Windows consoles.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)
ISM_SCAN = HERE / "ism_scan.py"


# ----- device classification -----------------------------------------------------------
# Each entry: (clean_label, purpose). The label may be a callable taking the packet sample.
def _scmplus_label(s: dict) -> str:
    mt = (s.get("MeterType") or "?").lower()
    if mt == "water": return "Smart utility meter (water)"
    if mt == "gas":   return "Smart utility meter (gas)"
    if mt in ("electric", "elec", "electricity"): return "Smart utility meter (electric)"
    return f"Smart utility meter ({mt})"


def _scmplus_purpose(s: dict) -> str:
    mt = (s.get("MeterType") or "?").lower()
    return f"Itron SCM+ {mt} meter — utility consumption telemetry"


# Static mapping: model prefix -> (label_fn|str, purpose_str)
KNOWN_DEVICES: dict[str, tuple] = {
    "SCMplus":          (_scmplus_label, _scmplus_purpose),
    "ERT":              ("Smart utility meter (electric)", "Itron ERT electric meter — utility telemetry"),
    "Oregon-THGR810":   ("Outdoor temp/humidity sensor", "Oregon Scientific wireless weather sensor"),
    "Acurite-986":      ("Refrigerator/freezer thermometer", "Acurite 986 fridge/freezer wireless thermometer"),
    "Acurite-Tower":    ("Outdoor temp/humidity sensor", "Acurite Tower wireless weather sensor"),
    "Acurite-5n1":      ("Weather station (5-in-1)", "Acurite 5-in-1 weather station"),
    "LaCrosse":         ("Outdoor temp/humidity sensor", "LaCrosse wireless weather sensor"),
    "Nexus-TH":         ("Outdoor temp/humidity sensor", "Nexus-style wireless weather sensor"),
    "Schrader":         ("Tire pressure monitor (TPMS)", "Schrader TPMS — fires from a passing/parked vehicle"),
    "Citroen":          ("Tire pressure monitor (TPMS)", "Citroen TPMS — fires from a passing/parked vehicle"),
    "Renault":          ("Tire pressure monitor (TPMS)", "Renault TPMS — fires from a passing/parked vehicle"),
    "Ford":             ("Tire pressure monitor (TPMS)", "Ford TPMS — fires from a passing/parked vehicle"),
    "Toyota":           ("Tire pressure monitor (TPMS)", "Toyota TPMS — fires from a passing/parked vehicle"),
    "Compustar":        ("Car remote starter", "Compustar 2-way remote starter / alarm fob"),
    "Honeywell":        ("Wireless security sensor", "Honeywell wireless door/window/motion sensor"),
    "GE-Choice":        ("Wireless security sensor", "GE wireless security sensor"),
    "Ecowitt":          ("Outdoor weather sensor", "Ecowitt wireless weather sensor"),
    "Fineoffset":       ("Outdoor weather sensor", "Fine Offset wireless weather sensor"),
    "Bresser":          ("Outdoor weather sensor", "Bresser wireless weather sensor"),
}


def classify(model: str, sample: dict) -> tuple[str, str]:
    """Return (clean_label, purpose) for a model string. Falls back to 'Unknown'."""
    for prefix, (label, purpose) in KNOWN_DEVICES.items():
        if model.startswith(prefix):
            lbl = label(sample) if callable(label) else label
            prp = purpose(sample) if callable(purpose) else purpose
            return lbl, prp
    return (f"Unknown device ({model})",
            "Unrecognized model — check rtl_433 docs or flag for manual lookup")


# ----- reading + anomaly extraction ----------------------------------------------------
def extract_readings(samples: list[dict]) -> list[str]:
    """Pull the most informative readings from the most recent sample."""
    s = samples[-1]
    out = []
    if "MeterType" in s and "Consumption" in s:
        out.append(f"consumption={s['Consumption']} ({s['MeterType'].lower()})")
    if "temperature_C" in s:
        out.append(f"temp={s['temperature_C']}°C")
    if "humidity" in s:
        out.append(f"humidity={s['humidity']}%")
    if "pressure_PSI" in s:
        out.append(f"tire pressure={s['pressure_PSI']} PSI")
    elif "tire_pressure_PSI" in s:
        out.append(f"tire pressure={s['tire_pressure_PSI']} PSI")
    elif "pressure_kPa" in s:
        out.append(f"tire pressure={s['pressure_kPa']} kPa")
    if "channel" in s:
        out.append(f"channel={s['channel']}")
    return out


def battery_state(samples: list[dict]) -> str | None:
    """Return 'ok' / 'LOW' / None based on any sample reporting battery_ok."""
    seen = False
    low = False
    for s in samples:
        if "battery_ok" in s:
            seen = True
            if not s["battery_ok"]:
                low = True
    if not seen:
        return None
    return "LOW" if low else "ok"


def anomaly_flags(model: str, samples: list[dict]) -> list[str]:
    """Heuristic anomaly detection: tamper bits, impossible readings, sentinel IDs."""
    flags = []
    s = samples[-1]
    # Tamper bit set on smart meters
    tamper = s.get("Tamper")
    if tamper and tamper not in ("0x0000", "0", 0):
        flags.append(f"tamper bit set ({tamper})")
    # Sentinel TPMS IDs (rtl_433 emits these when the decoder is uncertain)
    if model.startswith(("Schrader", "Citroen", "Renault", "Ford", "Toyota")):
        if str(s.get("id", "")).strip("0") in ("", "F", "FFFFFFF", "FFFFF"):
            flags.append("sentinel/placeholder ID — decode may be partial")
        if s.get("temperature_C") == -50.0:
            flags.append("temperature pinned at -50°C (sensor default / no data)")
    # Impossible temps for indoor sensors
    if "temperature_C" in s:
        t = s["temperature_C"]
        if t < -40 or t > 70:
            if "tire pressure" not in " ".join(extract_readings(samples)):
                flags.append(f"out-of-range temp ({t}°C)")
    return flags


# ----- jsonl parsing -------------------------------------------------------------------
def parse_jsonl(path: Path) -> list[dict]:
    packets = []
    with open(path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                packets.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return packets


def group_devices(packets: list[dict]) -> dict[str, dict]:
    """Group packets by (model, id). Returns {key: {model, id, count, first, last, samples}}."""
    devices: dict[str, dict] = defaultdict(lambda: {"model": "", "id": "", "count": 0,
                                                     "first": None, "last": None, "samples": []})
    for pkt in packets:
        model = str(pkt.get("model", "?"))
        dev_id = str(pkt.get("id", "?"))
        key = f"{model}/{dev_id}"
        d = devices[key]
        d["model"] = model
        d["id"] = dev_id
        d["count"] += 1
        if d["first"] is None:
            d["first"] = pkt.get("time")
        d["last"] = pkt.get("time")
        d["samples"].append(pkt)
    return dict(devices)


# ----- markdown report -----------------------------------------------------------------
def build_report(devices: dict[str, dict], *, location: str, duration: int | None,
                 source: str, timestamp: str) -> str:
    lines: list[str] = []
    lines.append(f"# SDR Walkthrough Report")
    lines.append("")
    lines.append(f"- **Timestamp:** {timestamp}")
    lines.append(f"- **Location:** {location or '(unspecified)'}")
    if duration is not None:
        lines.append(f"- **Duration:** {duration}s")
    lines.append(f"- **Source:** {source}")
    lines.append(f"- **Total unique devices:** {len(devices)}")
    total_pkts = sum(d["count"] for d in devices.values())
    lines.append(f"- **Total packets:** {total_pkts}")
    lines.append("")

    if not devices:
        lines.append("_No detections._")
        return "\n".join(lines) + "\n"

    # Group by clean label
    by_label: dict[str, list[tuple[str, dict, str]]] = defaultdict(list)
    for key, d in devices.items():
        label, purpose = classify(d["model"], d["samples"][0])
        by_label[label].append((key, d, purpose))

    lines.append("## Devices by type")
    lines.append("")

    # Sort label groups: known first (alphabetical), unknowns last
    def _sort_key(lbl: str) -> tuple[int, str]:
        return (1 if lbl.startswith("Unknown") else 0, lbl)

    for label in sorted(by_label.keys(), key=_sort_key):
        entries = by_label[label]
        lines.append(f"### {label}  ({len(entries)} device{'s' if len(entries) != 1 else ''})")
        lines.append("")
        for key, d, purpose in sorted(entries, key=lambda x: -x[1]["count"]):
            lines.append(f"- **{d['model']}** (id `{d['id']}`)")
            lines.append(f"  - Purpose: {purpose}")
            lines.append(f"  - Packets: {d['count']}  |  First seen: {d['first']}  |  Last seen: {d['last']}")
            readings = extract_readings(d["samples"])
            if readings:
                lines.append(f"  - Latest readings: {', '.join(readings)}")
            batt = battery_state(d["samples"])
            if batt is not None:
                marker = "LOW BATTERY" if batt == "LOW" else "battery ok"
                lines.append(f"  - Battery: {marker}")
            flags = anomaly_flags(d["model"], d["samples"])
            if flags:
                lines.append(f"  - Anomaly flags: {'; '.join(flags)}")
            if label.startswith("Unknown"):
                lines.append(f"  - NOTE: unrecognized device model — manual lookup recommended")
        lines.append("")

    # Summary roll-up
    lines.append("## Summary")
    lines.append("")
    for label in sorted(by_label.keys(), key=_sort_key):
        lines.append(f"- {label}: {len(by_label[label])}")
    lines.append("")
    return "\n".join(lines) + "\n"


# ----- scan invocation -----------------------------------------------------------------
def run_scan(duration: int, bands: list[str], hop: int) -> Path:
    """Invoke ism_scan.py as a subprocess. Returns path to the produced JSONL log."""
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = CAPTURES / f"walkthrough_scan_{timestamp}.jsonl"
    cmd = [sys.executable, str(ISM_SCAN),
           "--duration", str(duration),
           "--bands", *bands,
           "--hop", str(hop),
           "--log", str(log_path)]
    print(f">> launching ism_scan.py: duration={duration}s bands={','.join(bands)} hop={hop}s")
    print(f"   log -> {log_path.name}")
    print("-" * 80)
    # Stream subprocess output through so user sees live scan progress.
    rc = subprocess.call(cmd)
    if rc != 0:
        print(f"!! ism_scan.py exited with rc={rc}", file=sys.stderr)
    return log_path


# ----- main ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Walk a room/building with an SDR, inventory wireless devices.")
    ap.add_argument("--duration", type=int, default=300,
                    help="seconds to scan when running a live capture (default 300; ignored if --input)")
    ap.add_argument("--location", default="",
                    help="free-text label for where the walkthrough was done, e.g. 'Apt 3B kitchen'")
    ap.add_argument("--input", default=None,
                    help="existing .jsonl from a previous scan to re-analyze (skip live scan)")
    ap.add_argument("--bands", nargs="+", default=["315", "433", "915"],
                    choices=["315", "433", "915", "868"],
                    help="bands to hop across when scanning live (default all 3)")
    ap.add_argument("--hop", type=int, default=60, help="hop interval in seconds for live scan")
    args = ap.parse_args()

    if args.input:
        src_path = Path(args.input)
        if not src_path.is_absolute():
            src_path = (Path.cwd() / src_path).resolve()
            if not src_path.exists():
                src_path = (HERE / args.input).resolve()
        if not src_path.exists():
            print(f"!! input file not found: {args.input}", file=sys.stderr)
            sys.exit(1)
        print(f">> re-analyzing {src_path}")
        packets = parse_jsonl(src_path)
        duration = None
        source = str(src_path)
    else:
        log_path = run_scan(args.duration, args.bands, args.hop)
        packets = parse_jsonl(log_path)
        duration = args.duration
        source = str(log_path)

    print(f"   parsed {len(packets)} packets")
    devices = group_devices(packets)

    timestamp_human = time.strftime("%Y-%m-%d %H:%M:%S")
    timestamp_file = time.strftime("%Y%m%d_%H%M%S")
    report = build_report(devices, location=args.location, duration=duration,
                          source=source, timestamp=timestamp_human)

    out_path = CAPTURES / f"walkthrough_{timestamp_file}.md"
    out_path.write_text(report, encoding="utf-8")

    print("-" * 80)
    print(report)
    print("-" * 80)
    print(f"Report saved to: {out_path}")


if __name__ == "__main__":
    main()
