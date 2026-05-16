"""ism_scan.py — scan the 315/433/915 MHz ISM bands via rtl_433 subprocess.

Captures every wireless device that pops up in your RF neighborhood:
  - Smart utility meters (Itron SCM+, ERT for electricity/water/gas)
  - Weather stations (Acurite, La Crosse, Oregon Scientific, Davis, ...)
  - TPMS (tire pressure monitors) when cars drive by
  - Doorbells, garage openers, remote thermometers, smart sensors
  - Most 433 MHz IoT and home automation devices

Usage:
    python ism_scan.py                          # default 5 min, hop 60s
    python ism_scan.py --duration 3600          # 1 hour
    python ism_scan.py --duration 0             # run until Ctrl-C
    python ism_scan.py --bands 433              # 433 MHz only (skip 315 and 915)
    python ism_scan.py --hop 30                 # hop every 30 sec instead of 60
    python ism_scan.py --raw                    # print every decoded packet
                                                # (default groups by device + summarizes)

Requires rtl_433.exe on PATH or at D:\\Tools\\rtl_433\\rtl_433.exe.
"""
from __future__ import annotations
import argparse, json, os, subprocess, sys, time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)

DEFAULT_RTL_433_PATHS = [
    r"D:\Tools\rtl_433\rtl_433.exe",
    r"C:\Tools\rtl_433\rtl_433.exe",
    "rtl_433",  # try PATH last
]


def find_rtl_433() -> str:
    import shutil
    for p in DEFAULT_RTL_433_PATHS:
        if os.path.isfile(p):
            return p
    found = shutil.which("rtl_433")
    if found:
        return found
    raise FileNotFoundError("rtl_433 not found. Install from https://github.com/merbanan/rtl_433")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=int, default=300,
                    help="seconds to scan; 0 = until Ctrl-C (default 300)")
    ap.add_argument("--bands", nargs="+", default=["315", "433", "915"],
                    choices=["315", "433", "915", "868"],
                    help="bands to hop across (MHz)")
    ap.add_argument("--hop", type=int, default=60, help="hop interval in seconds")
    ap.add_argument("--raw", action="store_true", help="print every packet (not summary)")
    ap.add_argument("--log", default=None,
                    help="write all detections JSONL here (default: captures/ism_<timestamp>.jsonl)")
    args = ap.parse_args()

    band_to_hz = {"315": 315_000_000, "433": 433_920_000, "868": 868_300_000, "915": 915_000_000}
    freqs = [band_to_hz[b] for b in args.bands]

    rtl_433 = find_rtl_433()
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = Path(args.log) if args.log else CAPTURES / f"ism_{timestamp}.jsonl"

    cmd = [rtl_433, "-F", "json", "-M", "time:utc"]
    for f in freqs:
        cmd += ["-f", str(f)]
    cmd += ["-H", str(args.hop)]

    print(f">> rtl_433 hopping {','.join(args.bands)} MHz every {args.hop}s")
    if args.duration > 0:
        print(f"   duration: {args.duration}s   log: {log_path.name}")
    else:
        print(f"   running until Ctrl-C   log: {log_path.name}")
    print("-" * 80)

    devices = defaultdict(lambda: {"count": 0, "first": None, "last": None, "samples": []})

    log_fp = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, bufsize=1)
    start = time.time()
    last_summary = start
    try:
        while True:
            if args.duration > 0 and (time.time() - start) > args.duration:
                break
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            log_fp.write(line + "\n"); log_fp.flush()
            try:
                pkt = json.loads(line)
            except json.JSONDecodeError:
                continue

            model = pkt.get("model", "?")
            dev_id = pkt.get("id", "?")
            key = f"{model}/{dev_id}"
            d = devices[key]
            d["count"] += 1
            if d["first"] is None:
                d["first"] = pkt.get("time")
                d["samples"].append(pkt)
                # New-device callout
                hot = []
                for k in ("MeterType", "Consumption", "temperature_C", "humidity",
                          "battery_ok", "pressure_PSI", "tire_pressure_PSI"):
                    if k in pkt:
                        hot.append(f"{k}={pkt[k]}")
                hot_str = "  ".join(hot) if hot else ""
                print(f"  [{pkt.get('time','')}] NEW  {model:18s} id={dev_id}  {hot_str}")
            d["last"] = pkt.get("time")
            if args.raw:
                print(f"  {line[:200]}")

            # Periodic summary
            if not args.raw and (time.time() - last_summary) > 30:
                print(f"  ... {len(devices)} unique devices seen so far, {sum(v['count'] for v in devices.values())} total packets")
                last_summary = time.time()
    except KeyboardInterrupt:
        print("\n  (interrupted)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fp.close()

    print("-" * 80)
    elapsed = time.time() - start
    print(f"\nScan complete in {elapsed:.0f}s. {len(devices)} unique device(s) detected.")
    print(f"Full log: {log_path}\n")
    if not devices:
        print("(no detections — devices may transmit infrequently; try a longer scan)")
        return

    print(f"{'Model':20s} {'ID':>12s} {'pkts':>5s}  First seen           Notes")
    print("-" * 80)
    for key, d in sorted(devices.items(), key=lambda x: -x[1]["count"]):
        model, dev_id = key.split("/", 1)
        s = d["samples"][0]
        notes = []
        if "MeterType" in s: notes.append(f"meter:{s['MeterType']}")
        if "Consumption" in s: notes.append(f"reading:{s['Consumption']}")
        if "temperature_C" in s: notes.append(f"{s['temperature_C']}°C")
        if "humidity" in s: notes.append(f"RH:{s['humidity']}%")
        if "battery_ok" in s: notes.append(f"batt:{'ok' if s['battery_ok'] else 'LOW'}")
        if "pressure_PSI" in s or "tire_pressure_PSI" in s:
            notes.append(f"TPMS:{s.get('pressure_PSI', s.get('tire_pressure_PSI'))}PSI")
        print(f"{model:20s} {str(dev_id):>12s} {d['count']:5d}  {d['first']:20s} {'  '.join(notes)}")


if __name__ == "__main__":
    main()
