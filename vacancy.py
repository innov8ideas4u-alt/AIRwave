"""vacancy.py - analyze smart-meter JSONL scan logs for occupancy patterns.

Reads JSONL produced by ism_scan.py (one decoded rtl_433 packet per line) and
classifies each smart meter as ACTIVE, SILENT, or RARE based on whether its
cumulative Consumption value changed across the scan window.

  ACTIVE  - Consumption delta > min-delta units (meter is in use)
  SILENT  - Detected 2+ times but Consumption never changed (vacant / no usage)
  RARE    - Only one packet seen, no comparison possible

Usage:
    python vacancy.py captures/ism_20260516_200000.jsonl
    python vacancy.py captures/morning.jsonl captures/evening.jsonl
    python vacancy.py log.jsonl --min-delta 5
    python vacancy.py log.jsonl --out my_report.md

Single-log mode: compares the first vs last reading per meter ID within the log.
Two-log mode:    compares the first reading in log1 vs the last reading in log2.

Output: a markdown report saved under captures/ and echoed to stdout.
"""
from __future__ import annotations
import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)

TIME_FMT = "%Y-%m-%d %H:%M:%S"


def parse_time(s: str) -> datetime | None:
    if not s:
        return None
    # Strip any timezone suffix or fractional seconds rtl_433 may emit
    s = s.split(".")[0].rstrip("Z").strip()
    try:
        return datetime.strptime(s, TIME_FMT)
    except ValueError:
        return None


def load_log(path: Path) -> list[dict]:
    """Read a JSONL file, return list of packet dicts (skipping junk lines)."""
    pkts = []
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


def is_meter(pkt: dict) -> bool:
    """True if packet looks like a utility meter with a Consumption reading."""
    return "Consumption" in pkt and "id" in pkt and "MeterType" in pkt


def collect_readings(packets: list[dict]) -> dict[int, list[dict]]:
    """Group meter packets by id, preserving timestamp order."""
    by_id: dict[int, list[dict]] = defaultdict(list)
    for p in packets:
        if not is_meter(p):
            continue
        by_id[p["id"]].append(p)
    # Sort each meter's packets by parsed time; un-parseable times go last
    for mid, plist in by_id.items():
        plist.sort(key=lambda x: parse_time(x.get("time", "")) or datetime.max)
    return by_id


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


def analyze(log1: Path, log2: Path | None, min_delta: int) -> dict:
    """Return a dict summarizing meter activity across one or two logs."""
    pkts1 = load_log(log1)
    if log2:
        pkts2 = load_log(log2)
        by_id1 = collect_readings(pkts1)
        by_id2 = collect_readings(pkts2)
        all_ids = set(by_id1) | set(by_id2)
        meters: dict[int, dict] = {}
        for mid in all_ids:
            first_list = by_id1.get(mid) or by_id2.get(mid)
            last_list = by_id2.get(mid) or by_id1.get(mid)
            first = first_list[0]
            last = last_list[-1]
            # Sample count across both logs
            count = len(by_id1.get(mid, [])) + len(by_id2.get(mid, []))
            meters[mid] = build_meter_row(first, last, count, min_delta)
    else:
        by_id = collect_readings(pkts1)
        meters = {
            mid: build_meter_row(plist[0], plist[-1], len(plist), min_delta)
            for mid, plist in by_id.items()
        }

    # Window covers earliest to latest meter timestamp seen
    all_times = [
        parse_time(m["first_time"]) for m in meters.values()
    ] + [parse_time(m["last_time"]) for m in meters.values()]
    all_times = [t for t in all_times if t]
    if all_times:
        window_start, window_end = min(all_times), max(all_times)
        window_seconds = (window_end - window_start).total_seconds()
    else:
        window_start = window_end = None
        window_seconds = 0.0

    return {
        "meters": meters,
        "window_start": window_start,
        "window_end": window_end,
        "window_seconds": window_seconds,
        "log1": log1,
        "log2": log2,
        "min_delta": min_delta,
    }


def build_meter_row(first: dict, last: dict, count: int, min_delta: int) -> dict:
    first_c = first.get("Consumption", 0)
    last_c = last.get("Consumption", 0)
    delta = last_c - first_c
    t0 = parse_time(first.get("time", ""))
    t1 = parse_time(last.get("time", ""))
    elapsed = (t1 - t0).total_seconds() if (t0 and t1) else 0.0
    rate = (delta / elapsed * 3600) if elapsed > 0 else 0.0

    if count <= 1:
        status = "RARE"
    elif delta > min_delta:
        status = "ACTIVE"
    else:
        status = "SILENT"

    return {
        "id": first.get("id"),
        "meter_type": first.get("MeterType", "?"),
        "model": first.get("model", "?"),
        "first_reading": first_c,
        "last_reading": last_c,
        "delta": delta,
        "first_time": first.get("time", ""),
        "last_time": last.get("time", ""),
        "elapsed_seconds": elapsed,
        "rate_per_hour": rate,
        "sample_count": count,
        "status": status,
    }


def render_markdown(result: dict) -> str:
    lines: list[str] = []
    lines.append("# Vacancy / Occupancy Report")
    lines.append("")
    if result["log2"]:
        lines.append(f"- Log 1: `{result['log1']}`")
        lines.append(f"- Log 2: `{result['log2']}`")
    else:
        lines.append(f"- Log: `{result['log1']}`")
    if result["window_start"] and result["window_end"]:
        lines.append(f"- Window: {result['window_start']} -> {result['window_end']}")
        lines.append(f"- Duration: {fmt_duration(result['window_seconds'])}")
    lines.append(f"- min-delta threshold: {result['min_delta']}")
    lines.append("")

    meters = list(result["meters"].values())
    if not meters:
        lines.append("_No smart-meter packets found in the supplied log(s)._")
        return "\n".join(lines) + "\n"

    # Group by meter type (Water / Gas / Electric / other)
    by_type: dict[str, list[dict]] = defaultdict(list)
    for m in meters:
        by_type[m["meter_type"]].append(m)

    # Headline summary
    status_counts: dict[str, int] = defaultdict(int)
    for m in meters:
        status_counts[m["status"]] += 1
    summary = ", ".join(f"{v} {k}" for k, v in sorted(status_counts.items()))
    lines.append(f"**Totals:** {len(meters)} meters ({summary})")
    lines.append("")

    for meter_type in sorted(by_type):
        group = sorted(by_type[meter_type], key=lambda x: x["id"])
        lines.append(f"## {meter_type} meters ({len(group)})")
        lines.append("")
        lines.append("| ID | First | Last | Delta | Rate | Samples | Status |")
        lines.append("|---|---|---|---|---|---|---|")
        for m in group:
            delta_str = f"+{m['delta']}" if m["delta"] > 0 else str(m["delta"])
            rate_str = f"{m['rate_per_hour']:.1f}/hr" if m["rate_per_hour"] else "0"
            status = m["status"]
            note = ""
            if status == "SILENT":
                note = " (possibly vacant)"
            elif status == "RARE":
                note = " (single sample)"
            lines.append(
                f"| {m['id']} | {m['first_reading']} | {m['last_reading']} | "
                f"{delta_str} | {rate_str} | {m['sample_count']} | {status}{note} |"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(
        description="Classify smart meters as ACTIVE / SILENT / RARE from ism_scan JSONL logs."
    )
    ap.add_argument("log1", type=Path, help="JSONL scan log to analyze")
    ap.add_argument("log2", type=Path, nargs="?", default=None,
                    help="optional second log; if given, compare log1 vs log2")
    ap.add_argument("--min-delta", type=int, default=1,
                    help="Consumption delta above this counts as ACTIVE (default 1)")
    ap.add_argument("--out", type=Path, default=None,
                    help="write markdown report here (default: captures/vacancy_<timestamp>.md)")
    args = ap.parse_args()

    for p in (args.log1, args.log2):
        if p and not p.is_file():
            print(f"ERROR: log not found: {p}", file=sys.stderr)
            sys.exit(2)

    result = analyze(args.log1, args.log2, args.min_delta)
    report = render_markdown(result)

    if args.out:
        out_path = args.out
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = CAPTURES / f"vacancy_{ts}.md"

    out_path.write_text(report, encoding="utf-8")

    print(report)
    print(f"Report saved: {out_path}")


if __name__ == "__main__":
    main()
