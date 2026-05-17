"""anomaly.py — RF anomaly detection: build a baseline, then alert on drift.

Two-phase tool over the JSONL produced by `ism_scan.py`:

  1. BASELINE — extract device fingerprints from a long "normal" scan
     (typical packet count, mean packet interval, known field set,
     consumption-delta range, battery state). Saved as a JSON file.

  2. CHECK    — compare a new scan against that baseline and emit alerts:
       NEW      device in new scan not in baseline       (rogue / first-seen)
       MISSING  device in baseline not in new scan       (sensor down / removed)
       ANOMALY  device present but behavior differs:
                  - packet rate > 2x or < 0.5x baseline
                  - consumption delta far outside baseline range
                  - battery flipped from ok -> LOW

Each alert carries: severity (info/warn/critical), type, model, id,
message, recommended action. Two output formats are written for every
check run:
    captures/anomaly_<timestamp>.md            — human-readable report
    captures/anomaly_<timestamp>.alerts.jsonl  — one alert per line, for
                                                  piping into notifiers

Usage:
    python anomaly.py baseline captures/long_scan.jsonl --out baseline.json
    python anomaly.py check    captures/new_scan.jsonl  --baseline baseline.json
    python anomaly.py check    new.jsonl --baseline base.json --rate-tol 3.0

Python 3.13, stdlib only. No hardware required.
"""
from __future__ import annotations
import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

# Force stdout to UTF-8 so em-dashes / degrees render on Windows consoles.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)

TIME_FMT = "%Y-%m-%d %H:%M:%S"

# ---------------------------------------------------------------------------- #
# shared helpers                                                               #
# ---------------------------------------------------------------------------- #

def parse_time(s: str) -> datetime | None:
    if not s:
        return None
    s = s.split(".")[0].rstrip("Z").strip()
    try:
        return datetime.strptime(s, TIME_FMT)
    except ValueError:
        return None


def load_log(path: Path) -> list[dict]:
    """Read a JSONL file, return list of packet dicts (skipping junk lines)."""
    pkts: list[dict] = []
    with path.open("r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                pkts.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return pkts


def device_key(pkt: dict) -> str:
    """Stable key for a device: 'Model/id'. Missing parts become '?'."""
    model = pkt.get("model", "?")
    dev_id = pkt.get("id", "?")
    return f"{model}/{dev_id}"


def group_by_device(packets: list[dict]) -> dict[str, list[dict]]:
    by_dev: dict[str, list[dict]] = defaultdict(list)
    for p in packets:
        if "model" not in p:
            continue  # rtl_433 noise / non-decoded lines
        by_dev[device_key(p)].append(p)
    for k, plist in by_dev.items():
        plist.sort(key=lambda x: parse_time(x.get("time", "")) or datetime.max)
    return by_dev


def window_seconds(packets: list[dict]) -> float:
    times = [parse_time(p.get("time", "")) for p in packets]
    times = [t for t in times if t]
    if len(times) < 2:
        return 0.0
    return (max(times) - min(times)).total_seconds()


# ---------------------------------------------------------------------------- #
# BASELINE                                                                     #
# ---------------------------------------------------------------------------- #

def fingerprint_device(plist: list[dict]) -> dict:
    """Distill a device's packet stream into a baseline fingerprint."""
    sample = plist[0]
    model = sample.get("model", "?")
    dev_id = sample.get("id", "?")

    # union of fields ever seen
    fields = sorted({k for p in plist for k in p.keys()})

    # consumption range (for meters)
    consumptions = [p["Consumption"] for p in plist if "Consumption" in p]
    cons_min = min(consumptions) if consumptions else None
    cons_max = max(consumptions) if consumptions else None
    cons_delta = (cons_max - cons_min) if consumptions else None

    # battery state (any LOW seen ever)
    batt_states = [p.get("battery_ok") for p in plist if "battery_ok" in p]
    battery_ok = all(b for b in batt_states) if batt_states else None

    # timing
    elapsed = window_seconds(plist)

    return {
        "model": model,
        "id": dev_id,
        "count": len(plist),
        "elapsed_seconds": elapsed,
        "packets_per_hour": (len(plist) / elapsed * 3600.0) if elapsed > 0 else None,
        "fields": fields,
        "consumption_min": cons_min,
        "consumption_max": cons_max,
        "consumption_delta": cons_delta,
        "battery_ok": battery_ok,
        "first_seen": sample.get("time", ""),
        "last_seen": plist[-1].get("time", ""),
    }


def build_baseline(log_path: Path) -> dict:
    packets = load_log(log_path)
    by_dev = group_by_device(packets)
    total_elapsed = window_seconds(packets)

    devices = {key: fingerprint_device(plist) for key, plist in by_dev.items()}

    return {
        "version": 1,
        "generated": datetime.now().strftime(TIME_FMT),
        "source_log": str(log_path),
        "scan_duration_seconds": total_elapsed,
        "device_count": len(devices),
        "devices": devices,
    }


# ---------------------------------------------------------------------------- #
# CHECK                                                                        #
# ---------------------------------------------------------------------------- #

SEVERITY_RANK = {"critical": 3, "warn": 2, "info": 1}


def make_alert(severity: str, atype: str, model: str, dev_id, message: str,
               action: str, extra: dict | None = None) -> dict:
    return {
        "severity": severity,
        "type": atype,
        "model": model,
        "id": dev_id,
        "message": message,
        "action": action,
        **({"detail": extra} if extra else {}),
    }


def looks_like_rogue(model: str) -> bool:
    """Models we can't classify or that start with 'Unknown' get escalated."""
    if not model or model == "?":
        return True
    m = model.lower()
    return m.startswith("unknown") or m.startswith("unrecognized")


def check_anomalies(baseline: dict, new_log: Path,
                    rate_tol: float = 2.0,
                    delta_tol: float = 5.0) -> dict:
    """Compare a new JSONL scan to a baseline; return result dict with alerts."""
    new_packets = load_log(new_log)
    new_by_dev = group_by_device(new_packets)
    new_fp = {key: fingerprint_device(plist) for key, plist in new_by_dev.items()}
    new_elapsed = window_seconds(new_packets)

    base_devs: dict[str, dict] = baseline.get("devices", {})
    alerts: list[dict] = []

    # ---- NEW: in new scan, not in baseline -------------------------------- #
    for key, fp in new_fp.items():
        if key in base_devs:
            continue
        rogue = looks_like_rogue(fp["model"])
        sev = "critical" if rogue else "warn"
        msg = (f"never seen in baseline ({fp['count']} packet(s) in new scan)"
               + (" — model not recognized" if rogue else ""))
        action = ("Investigate physically; this device was not present when "
                  "the baseline was captured. Confirm whether it is a new "
                  "household / office device or a rogue transmitter.")
        alerts.append(make_alert(sev, "NEW", fp["model"], fp["id"], msg, action,
                                 extra={"new_count": fp["count"]}))

    # ---- MISSING: in baseline, not in new scan ---------------------------- #
    for key, base in base_devs.items():
        if key in new_fp:
            continue
        sev = "warn"
        msg = (f"was seen {base['count']}x in baseline, 0x in new scan "
               f"({new_elapsed:.0f}s window)")
        action = ("Check whether the sensor lost power, ran out of battery, "
                  "was removed, or is simply outside its transmission window.")
        alerts.append(make_alert(sev, "MISSING", base["model"], base["id"], msg, action,
                                 extra={"baseline_count": base["count"]}))

    # ---- ANOMALY: same device, behavior differs --------------------------- #
    for key, fp in new_fp.items():
        if key not in base_devs:
            continue
        base = base_devs[key]
        notes: list[str] = []
        detail: dict = {}
        sev = "info"

        # packet rate drift (needs enough samples on both sides to be meaningful;
        # short check windows otherwise spuriously look "fast")
        base_rate = base.get("packets_per_hour")
        new_rate = fp.get("packets_per_hour")
        MIN_SAMPLES_FOR_RATE = 5
        enough_samples = (base.get("count", 0) >= MIN_SAMPLES_FOR_RATE
                          and fp.get("count", 0) >= MIN_SAMPLES_FOR_RATE)
        if base_rate and new_rate and base_rate > 0 and enough_samples:
            ratio = new_rate / base_rate
            detail["rate_ratio"] = round(ratio, 2)
            detail["baseline_packets_per_hour"] = round(base_rate, 2)
            detail["new_packets_per_hour"] = round(new_rate, 2)
            if ratio >= rate_tol:
                notes.append(f"packet rate up {ratio:.1f}x from baseline")
                sev = "info"  # heavy usage, still informational
            elif ratio <= (1.0 / rate_tol):
                notes.append(f"packet rate down to {ratio:.2f}x of baseline")
                sev = "warn"

        # consumption delta drift (meters)
        base_d = base.get("consumption_delta")
        new_d = fp.get("consumption_delta")
        if base_d is not None and new_d is not None and base_d > 0:
            ratio = new_d / base_d if base_d else 0
            detail["consumption_delta_ratio"] = round(ratio, 2)
            detail["baseline_consumption_delta"] = base_d
            detail["new_consumption_delta"] = new_d
            if new_d > base_d * delta_tol:
                notes.append(f"consumption delta {new_d} vs baseline {base_d} "
                             f"({ratio:.1f}x)")
                if sev != "warn":
                    sev = "warn"

        # battery flipped ok -> LOW
        base_batt = base.get("battery_ok")
        new_batt = fp.get("battery_ok")
        if base_batt is True and new_batt is False:
            notes.append("battery flipped from OK to LOW")
            sev = "warn"
            detail["battery_was"] = True
            detail["battery_now"] = False

        if not notes:
            continue

        action = ("Compare with surrounding devices; investigate physical "
                  "device if behavior persists.")
        msg = "; ".join(notes)
        alerts.append(make_alert(sev, "ANOMALY", fp["model"], fp["id"], msg, action,
                                 extra=detail))

    # Sort alerts: critical first, then warn, then info; stable by type/key
    alerts.sort(key=lambda a: (-SEVERITY_RANK.get(a["severity"], 0),
                               a["type"], a["model"], str(a["id"])))

    return {
        "baseline_path": None,  # filled in by caller
        "new_log": new_log,
        "new_window_seconds": new_elapsed,
        "baseline_device_count": len(base_devs),
        "new_device_count": len(new_fp),
        "alerts": alerts,
    }


# ---------------------------------------------------------------------------- #
# report rendering                                                             #
# ---------------------------------------------------------------------------- #

def fmt_duration(seconds: float) -> str:
    if seconds < 0:
        seconds = 0
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def render_report(result: dict, baseline: dict, baseline_path: Path) -> str:
    lines: list[str] = []
    ts = datetime.now().strftime(TIME_FMT)
    lines.append(f"# Anomaly Report — {ts}")
    lines.append("")
    lines.append(f"- Baseline: `{baseline_path}` "
                 f"(generated {baseline.get('generated','?')}, "
                 f"{baseline.get('device_count',0)} devices, "
                 f"{fmt_duration(baseline.get('scan_duration_seconds') or 0)} of capture)")
    lines.append(f"- New scan: `{result['new_log']}` "
                 f"({fmt_duration(result['new_window_seconds'])}, "
                 f"{result['new_device_count']} devices)")

    counts: dict[str, int] = defaultdict(int)
    for a in result["alerts"]:
        counts[a["severity"]] += 1
    if result["alerts"]:
        sum_str = ", ".join(f"{counts[k]} {k}" for k in ("critical", "warn", "info") if counts.get(k))
        lines.append(f"- Alerts: **{len(result['alerts'])}** ({sum_str})")
    else:
        lines.append("- Alerts: **0** — baseline matches new scan")
    lines.append("")

    if not result["alerts"]:
        lines.append("_No anomalies detected. All baseline devices accounted for; "
                     "no new transmitters appeared._")
        return "\n".join(lines) + "\n"

    lines.append(f"## Alerts ({len(result['alerts'])})")
    lines.append("")
    for a in result["alerts"]:
        sev_tag = f"[{a['severity']}]".ljust(11)
        lines.append(f"- `{sev_tag}` **{a['type']}** {a['model']}/{a['id']} — {a['message']}")
        lines.append(f"    - _action:_ {a['action']}")
    lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------- #
# CLI                                                                          #
# ---------------------------------------------------------------------------- #

def cmd_baseline(args: argparse.Namespace) -> int:
    log_path: Path = args.log
    if not log_path.is_file():
        print(f"ERROR: log not found: {log_path}", file=sys.stderr)
        return 2
    baseline = build_baseline(log_path)
    out_path: Path = args.out or (log_path.parent / f"{log_path.stem}_baseline.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(baseline, indent=2), encoding="utf-8")
    print(f"Baseline written: {out_path}")
    print(f"  devices: {baseline['device_count']}   "
          f"capture window: {fmt_duration(baseline['scan_duration_seconds'] or 0)}")
    for key, fp in sorted(baseline["devices"].items()):
        rate = fp.get("packets_per_hour")
        rate_s = f"{rate:.1f}/hr" if rate else "(single sample)"
        print(f"  - {key:32s} count={fp['count']:>4d}  {rate_s}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    baseline_path: Path = args.baseline
    log_path: Path = args.log
    if not baseline_path.is_file():
        print(f"ERROR: baseline not found: {baseline_path}", file=sys.stderr)
        return 2
    if not log_path.is_file():
        print(f"ERROR: log not found: {log_path}", file=sys.stderr)
        return 2

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    result = check_anomalies(baseline, log_path,
                             rate_tol=args.rate_tol, delta_tol=args.delta_tol)
    result["baseline_path"] = str(baseline_path)

    report = render_report(result, baseline, baseline_path)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    md_path = args.out_md or (CAPTURES / f"anomaly_{ts}.md")
    alerts_path = args.out_alerts or (CAPTURES / f"anomaly_{ts}.alerts.jsonl")

    md_path.parent.mkdir(parents=True, exist_ok=True)
    alerts_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(report, encoding="utf-8")
    with alerts_path.open("w", encoding="utf-8") as fp:
        for a in result["alerts"]:
            fp.write(json.dumps(a) + "\n")

    print(report)
    print(f"Markdown report: {md_path}")
    print(f"Alerts JSONL:    {alerts_path}")

    # exit code reflects highest severity: 0 clean, 1 info/warn, 2 critical
    if any(a["severity"] == "critical" for a in result["alerts"]):
        return 2
    if result["alerts"]:
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="RF anomaly detection: build a baseline, then alert on drift.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ap_base = sub.add_parser("baseline", help="extract device fingerprints into a JSON baseline")
    ap_base.add_argument("log", type=Path, help="JSONL scan log to fingerprint")
    ap_base.add_argument("--out", type=Path, default=None,
                         help="output baseline JSON path (default: <log>_baseline.json)")
    ap_base.set_defaults(func=cmd_baseline)

    ap_check = sub.add_parser("check", help="compare a new scan to a baseline and emit alerts")
    ap_check.add_argument("log", type=Path, help="JSONL scan log to check")
    ap_check.add_argument("--baseline", type=Path, required=True, help="baseline JSON from `baseline`")
    ap_check.add_argument("--rate-tol", type=float, default=2.0,
                          help="packet-rate ratio that triggers ANOMALY (default 2.0 = 2x up or 0.5x down)")
    ap_check.add_argument("--delta-tol", type=float, default=5.0,
                          help="consumption-delta ratio that triggers ANOMALY (default 5.0)")
    ap_check.add_argument("--out-md", type=Path, default=None,
                          help="markdown report path (default: captures/anomaly_<ts>.md)")
    ap_check.add_argument("--out-alerts", type=Path, default=None,
                          help="alerts JSONL path (default: captures/anomaly_<ts>.alerts.jsonl)")
    ap_check.set_defaults(func=cmd_check)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
