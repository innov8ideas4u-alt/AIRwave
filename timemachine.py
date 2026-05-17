"""timemachine.py — RF time machine: record everything, query the past.

Continuously captures every rtl_433 packet the SDR sees into date-stamped
rolling JSONL files, then lets you replay the past with time/model/id filters.

  "What was broadcasting on 433 MHz at 3pm last Tuesday?"
  "Show me every aircraft / meter / sensor seen yesterday between 9 and 10am."
  "Has device id=75623378 been heard since Monday?"

Two modes:

  python timemachine.py record [--bands 315 433 915] [--hop 60] [--rotate-hours 6]
      Runs forever (until Ctrl-C). Spawns ism_scan.py as a subprocess and
      streams every packet into captures/timemachine/YYYY-MM-DD/HH.jsonl.
      Rolls to a new file every --rotate-hours (default 6 -> 4 files/day).
      Prints a live throughput line every minute.

  python timemachine.py query [--from "YYYY-MM-DD HH:MM"]
                              [--to   "YYYY-MM-DD HH:MM"]
                              [--model PATTERN] [--id PATTERN] [--summary]
      Scans every captures/timemachine/*/*.jsonl file. Filters by time
      window, model regex, id regex (any combination). Default: prints
      matching packets one per line. --summary: per-device aggregate
      (count, first, last, consumption delta where applicable).

Stdlib only, Python 3.13.
"""
from __future__ import annotations
import argparse, json, re, subprocess, sys, time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# Best-effort UTF-8 stdout (match census.py / other tools).
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

HERE = Path(__file__).resolve().parent
CAPTURES_ROOT = HERE / "captures" / "timemachine"
ISM_SCAN = HERE / "ism_scan.py"

TIME_FMT = "%Y-%m-%d %H:%M:%S"
TIME_FMT_SHORT = "%Y-%m-%d %H:%M"


# ── Record mode ──────────────────────────────────────────────────────────────

def _slot_path(ts: datetime, rotate_hours: int) -> Path:
    """Return the JSONL file path for the rotate-bucket containing ts."""
    bucket_hour = (ts.hour // rotate_hours) * rotate_hours
    day_dir = CAPTURES_ROOT / ts.strftime("%Y-%m-%d")
    return day_dir / f"{bucket_hour:02d}.jsonl"


def record(args) -> None:
    if not ISM_SCAN.is_file():
        print(f"!! ism_scan.py not found at {ISM_SCAN}", file=sys.stderr)
        sys.exit(2)

    cmd = [sys.executable, str(ISM_SCAN),
           "--duration", "0",
           "--hop", str(args.hop),
           "--bands", *args.bands,
           "--raw"]
    print(f">> timemachine: recording {','.join(args.bands)} MHz, hop {args.hop}s, "
          f"rotate every {args.rotate_hours}h")
    print(f"   output root: {CAPTURES_ROOT}")
    print("   Ctrl-C to stop.")
    print("-" * 80)

    CAPTURES_ROOT.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, bufsize=1)

    current_path: Path | None = None
    current_fp = None
    minute_start = time.time()
    minute_idx = 0
    minute_packets = 0
    rolling_devices: dict[str, float] = {}  # key -> last-seen epoch
    DEVICE_WINDOW_SEC = 3600  # "unique devices in last hour"

    try:
        while True:
            line = proc.stdout.readline()
            now = time.time()

            if line:
                line = line.strip()
                # ism_scan.py --raw prefixes packet lines with two spaces;
                # everything else (banners, status) we ignore.
                if line.startswith("{"):
                    pkt_line = line
                elif line.startswith("  {"):
                    pkt_line = line.strip()
                else:
                    pkt_line = None

                if pkt_line:
                    try:
                        pkt = json.loads(pkt_line)
                    except json.JSONDecodeError:
                        pkt = None

                    if pkt is not None:
                        # Decide which file this packet belongs to.
                        ts_str = pkt.get("time")
                        try:
                            ts = datetime.strptime(ts_str, TIME_FMT) if ts_str else datetime.now()
                        except (TypeError, ValueError):
                            ts = datetime.now()
                        slot = _slot_path(ts, args.rotate_hours)
                        if slot != current_path:
                            if current_fp:
                                current_fp.close()
                            slot.parent.mkdir(parents=True, exist_ok=True)
                            current_fp = open(slot, "a", encoding="utf-8")
                            current_path = slot
                            print(f"  >> rolling to {slot.relative_to(HERE)}")
                        current_fp.write(pkt_line + "\n")
                        current_fp.flush()
                        minute_packets += 1
                        key = f"{pkt.get('model','?')}/{pkt.get('id','?')}"
                        rolling_devices[key] = now

            # Per-minute throughput line.
            if now - minute_start >= 60:
                minute_idx += 1
                # Drop devices not seen in the last hour.
                cutoff = now - DEVICE_WINDOW_SEC
                rolling_devices = {k: v for k, v in rolling_devices.items() if v >= cutoff}
                print(f"  minute {minute_idx} — {minute_packets} packets — "
                      f"{len(rolling_devices)} unique devices in last hour")
                minute_packets = 0
                minute_start = now

            # If subprocess died, stop.
            if not line and proc.poll() is not None:
                print("!! ism_scan subprocess exited", file=sys.stderr)
                break

    except KeyboardInterrupt:
        print("\n  (interrupted — finalizing)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        if current_fp:
            current_fp.close()
        print(f"  last file: {current_path}")


# ── Query mode ───────────────────────────────────────────────────────────────

def _parse_when(s: str | None) -> datetime | None:
    if not s:
        return None
    for fmt in (TIME_FMT, TIME_FMT_SHORT, "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"could not parse time: {s!r}")


def _iter_captures(root: Path):
    """Yield every captures/timemachine/*/*.jsonl path, sorted chronologically."""
    if not root.is_dir():
        return
    for day_dir in sorted(root.iterdir()):
        if not day_dir.is_dir():
            continue
        for f in sorted(day_dir.glob("*.jsonl")):
            yield f


def _packet_matches(pkt: dict, t_from: datetime | None, t_to: datetime | None,
                    model_re: re.Pattern | None, id_re: re.Pattern | None) -> bool:
    ts_str = pkt.get("time")
    if t_from or t_to:
        try:
            ts = datetime.strptime(ts_str, TIME_FMT) if ts_str else None
        except (TypeError, ValueError):
            ts = None
        if ts is None:
            return False
        if t_from and ts < t_from:
            return False
        if t_to and ts > t_to:
            return False
    if model_re and not model_re.search(str(pkt.get("model", ""))):
        return False
    if id_re and not id_re.search(str(pkt.get("id", ""))):
        return False
    return True


def query(args) -> None:
    root = Path(args.root) if args.root else CAPTURES_ROOT
    t_from = _parse_when(args.from_)
    t_to = _parse_when(args.to)
    model_re = re.compile(args.model) if args.model else None
    id_re = re.compile(args.id) if args.id else None

    matches: list[dict] = []
    files_scanned = 0
    for f in _iter_captures(root):
        files_scanned += 1
        with open(f, "r", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    pkt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if _packet_matches(pkt, t_from, t_to, model_re, id_re):
                    matches.append(pkt)

    if not matches:
        print(f"(no matches across {files_scanned} file(s) under {root})")
        return

    if not args.summary:
        for pkt in matches:
            print(json.dumps(pkt, ensure_ascii=False))
        print(f"-- {len(matches)} packet(s) across {files_scanned} file(s)", file=sys.stderr)
        return

    # Summary mode: aggregate per device.
    devs: dict[str, dict] = defaultdict(lambda: {
        "count": 0, "first": None, "last": None,
        "first_consumption": None, "last_consumption": None,
        "sample": None,
    })
    for pkt in matches:
        key = f"{pkt.get('model','?')}/{pkt.get('id','?')}"
        d = devs[key]
        d["count"] += 1
        ts = pkt.get("time")
        if d["first"] is None or (ts and ts < d["first"]):
            d["first"] = ts
            d["sample"] = pkt
            if "Consumption" in pkt:
                d["first_consumption"] = pkt["Consumption"]
        if d["last"] is None or (ts and ts > d["last"]):
            d["last"] = ts
            if "Consumption" in pkt:
                d["last_consumption"] = pkt["Consumption"]

    print(f"{'Model/ID':40s} {'pkts':>5s}  {'First seen':19s}  {'Last seen':19s}  Notes")
    print("-" * 110)
    for key, d in sorted(devs.items(), key=lambda x: -x[1]["count"]):
        notes = []
        if d["first_consumption"] is not None and d["last_consumption"] is not None:
            delta = d["last_consumption"] - d["first_consumption"]
            notes.append(f"Δconsumption={delta:+d}")
        s = d["sample"] or {}
        if "MeterType" in s: notes.append(f"meter:{s['MeterType']}")
        if "temperature_C" in s: notes.append(f"{s['temperature_C']}°C")
        if "battery_ok" in s: notes.append(f"batt:{'ok' if s['battery_ok'] else 'LOW'}")
        print(f"{key:40s} {d['count']:5d}  {str(d['first']):19s}  {str(d['last']):19s}  {'  '.join(notes)}")
    print("-" * 110)
    print(f"{len(devs)} unique device(s), {len(matches)} total packet(s), {files_scanned} file(s) scanned.")


# ── Entry point ──────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="RF time machine: record + query rtl_433 history.")
    sub = ap.add_subparsers(dest="mode", required=True)

    rp = sub.add_parser("record", help="continuously capture rtl_433 packets")
    rp.add_argument("--bands", nargs="+", default=["315", "433", "915"],
                    choices=["315", "433", "868", "915"],
                    help="ISM bands to hop across (MHz)")
    rp.add_argument("--hop", type=int, default=60, help="hop interval in seconds")
    rp.add_argument("--rotate-hours", type=int, default=6,
                    help="hours per JSONL file (default 6 -> 4 files/day)")

    qp = sub.add_parser("query", help="search captured packets")
    qp.add_argument("--from", dest="from_", default=None,
                    help='start of window, "YYYY-MM-DD HH:MM" or "YYYY-MM-DD"')
    qp.add_argument("--to", default=None,
                    help='end of window, "YYYY-MM-DD HH:MM" or "YYYY-MM-DD"')
    qp.add_argument("--model", default=None, help="regex against pkt.model")
    qp.add_argument("--id", default=None, help="regex against pkt.id")
    qp.add_argument("--summary", action="store_true",
                    help="aggregate per device instead of dumping packets")
    qp.add_argument("--root", default=None,
                    help="capture root (default captures/timemachine; useful for testing)")

    args = ap.parse_args()
    if args.mode == "record":
        record(args)
    elif args.mode == "query":
        query(args)


if __name__ == "__main__":
    main()
