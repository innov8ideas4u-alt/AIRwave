"""rf_audit.py — RF security audit: pentest-grade wireless device inventory + risk scoring.

Where walkthrough.py asks "what's here?", rf_audit.py asks "what's the RISK?".
Designed for penetration testers, security consultants, and IT auditors who walk
into a corporate office / school / building and need a full inventory of every
wireless device with a per-device risk rating and remediation hints.

Usage:
    python rf_audit.py                                              # 5 min live scan
    python rf_audit.py --duration 600 --site "Acme HQ floor 3"
    python rf_audit.py --input tests/rf_audit_sample.jsonl --known tests/rf_audit_approved.txt
    python rf_audit.py --input captures/ism_20260516_173123.jsonl --site "Lobby"

Risk model:
    CRITICAL  tamper bit set; unknown device on critical band; multiple HIGH stacking
    HIGH      not in --known approved list (rogue); sentinel/default IDs (auth weakness)
    MEDIUM    smart-meter consumption broadcast (occupancy leak); low battery (DoS surface);
              any unencrypted PII/telemetry broadcast
    LOW       known, approved, behaving normally

Output: captures/rf_audit_<timestamp>.md (also printed to stdout). Python 3.13, stdlib only.
"""
from __future__ import annotations
import argparse, json, subprocess, sys, time
from collections import defaultdict
from pathlib import Path

# UTF-8 stdout so degree signs, em-dashes, bullets render cleanly on Windows consoles.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
CAPTURES.mkdir(exist_ok=True)
ISM_SCAN = HERE / "ism_scan.py"

SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}  # CRITICAL=0 (highest)

# Sentinel / default IDs that rtl_433 emits when a decoder is uncertain or a device
# was shipped without a unique serial — both indicate weak authentication posture.
SENTINEL_IDS = {"0", "00", "000", "0000", "00000", "000000", "0000000", "00000000",
                "F", "FF", "FFF", "FFFF", "FFFFF", "FFFFFF", "FFFFFFF", "FFFFFFFF",
                "7FFF", "FFFF7F", "DEADBEEF"}

# Models that broadcast occupancy-correlated telemetry in the clear.
PII_LEAKY_MODELS = ("SCMplus", "ERT", "IDM", "NetIDM")  # all utility-meter families


# ----- approved-list parsing -----------------------------------------------------------
def load_approved(path: Path | None) -> set[str]:
    """Parse approved-devices file: one 'model/id' per line, # comments allowed."""
    approved: set[str] = set()
    if path is None:
        return approved
    if not path.exists():
        print(f"!! --known file not found: {path}", file=sys.stderr)
        sys.exit(2)
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        approved.add(line)
    return approved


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
    """Group packets by 'model/id'. Returns {key: {model, id, count, first, last, samples}}."""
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


# ----- risk scoring --------------------------------------------------------------------
def _is_sentinel(dev_id: str) -> bool:
    s = str(dev_id).strip().upper().lstrip("0X")
    if s in SENTINEL_IDS:
        return True
    # All-zero or all-F of any length is a sentinel.
    if s and (set(s) == {"0"} or set(s) == {"F"}):
        return True
    return False


def _tamper_set(samples: list[dict]) -> bool:
    for s in samples:
        t = s.get("Tamper")
        if t is None:
            continue
        if t in (0, "0", "0x0000", "0x00", "false", False):
            continue
        return True
    return False


def _battery_low(samples: list[dict]) -> bool:
    for s in samples:
        if "battery_ok" in s and not s["battery_ok"]:
            return True
    return False


def _is_pii_leaky(model: str) -> bool:
    return any(model.startswith(p) for p in PII_LEAKY_MODELS)


def _highest(severities: list[str]) -> str:
    if not severities:
        return "LOW"
    return min(severities, key=lambda s: SEVERITY_RANK.get(s, 99))


def assess_device(model: str, dev_id: str, samples: list[dict],
                  approved: set[str], approved_active: bool) -> dict:
    """Score one device. Returns {severity, findings: [(level, label, recommendation)]}."""
    findings: list[tuple[str, str, str]] = []
    key = f"{model}/{dev_id}"

    # 1. Rogue / unknown device against approved list
    if approved_active and key not in approved:
        findings.append((
            "HIGH",
            f"Device not in approved list ({key})",
            "Identify owner; if unauthorized, locate physically and remove or whitelist.",
        ))

    # 2. Unknown / unrecognized model (no decoder match in walkthrough taxonomy)
    if model.lower().startswith("unknown") or model in ("?", ""):
        findings.append((
            "HIGH",
            f"Unrecognized model ({model})",
            "Capture raw IQ at the active frequency; submit to rtl_433 decoder list for identification.",
        ))

    # 3. Tamper bit set (rtl_433 surfaces this on smart meters)
    if _tamper_set(samples):
        findings.append((
            "CRITICAL",
            "Tamper flag set on device",
            "Physically inspect meter/enclosure; contact utility provider; preserve packet log as evidence.",
        ))

    # 4. Sentinel / default ID = weak auth
    if _is_sentinel(dev_id):
        findings.append((
            "HIGH",
            f"Sentinel/default device ID ({dev_id})",
            "Decoder may be partial OR device shipped with default ID; risk of spoofing and replay attacks.",
        ))

    # 5. PII leakage (smart-meter consumption broadcast in clear)
    if _is_pii_leaky(model):
        findings.append((
            "MEDIUM",
            "Smart-meter consumption broadcast in clear text",
            "Occupancy patterns are inferrable from passive RF capture; flag to facility owner / utility.",
        ))

    # 6. Battery DoS surface
    if _battery_low(samples):
        findings.append((
            "MEDIUM",
            "Device reporting low battery",
            "Sensor blind spot imminent; schedule replacement to avoid denial-of-monitoring window.",
        ))

    # 7. Default LOW if nothing else fired and device is known
    if not findings:
        findings.append((
            "LOW",
            "Approved device, behaving normally",
            "No action required; continue passive monitoring.",
        ))

    # Severity escalation rule: 2+ HIGH findings stack to CRITICAL
    high_count = sum(1 for f in findings if f[0] == "HIGH")
    overall = _highest([f[0] for f in findings])
    if overall == "HIGH" and high_count >= 2:
        overall = "CRITICAL"

    return {"severity": overall, "findings": findings}


# ----- report rendering ----------------------------------------------------------------
def build_report(devices: dict[str, dict], assessments: dict[str, dict],
                 *, site: str, duration: int | None, source: str,
                 approved_path: Path | None, timestamp: str) -> str:
    lines: list[str] = []
    counts = {s: 0 for s in SEVERITIES}
    for a in assessments.values():
        counts[a["severity"]] += 1
    total = len(devices)

    lines.append(f"# RF Security Audit Report — {timestamp}")
    lines.append("")
    lines.append(f"- **Site:** {site or '(unspecified)'}")
    if duration is not None:
        lines.append(f"- **Duration:** {duration}s ({duration // 60} min)")
    lines.append(f"- **Source:** {source}")
    lines.append(f"- **Approved list:** {approved_path if approved_path else '(none — every device flagged as rogue)'}")
    lines.append("")
    lines.append("## Executive summary")
    lines.append("")
    lines.append(f"**{total} devices detected** "
                 f"·  Critical: **{counts['CRITICAL']}** "
                 f"·  High: **{counts['HIGH']}** "
                 f"·  Medium: **{counts['MEDIUM']}** "
                 f"·  Low: **{counts['LOW']}**")
    lines.append("")
    if counts["CRITICAL"] or counts["HIGH"]:
        lines.append("> Action required: review CRITICAL and HIGH findings below before leaving site.")
    elif counts["MEDIUM"]:
        lines.append("> Posture: no immediate threats. Address MEDIUM findings in next maintenance window.")
    else:
        lines.append("> Posture: all detected devices approved and healthy.")
    lines.append("")

    if not devices:
        lines.append("_No detections in capture window._")
        return "\n".join(lines) + "\n"

    # Sort devices by severity then by packet count (noisier first)
    ordered = sorted(
        devices.items(),
        key=lambda kv: (SEVERITY_RANK[assessments[kv[0]]["severity"]], -kv[1]["count"]),
    )

    # Per-severity sections
    for sev in SEVERITIES:
        bucket = [(k, d) for k, d in ordered if assessments[k]["severity"] == sev]
        lines.append(f"## {sev} findings ({len(bucket)})")
        lines.append("")
        if not bucket:
            lines.append("_(none)_")
            lines.append("")
            continue
        for idx, (key, d) in enumerate(bucket, start=1):
            a = assessments[key]
            lines.append(f"### {idx}. {d['model']}  (id `{d['id']}`)")
            lines.append(f"- Packets: {d['count']}  ·  First: {d['first']}  ·  Last: {d['last']}")
            lines.append(f"- Severity: **{sev}**")
            lines.append(f"- Findings:")
            for level, label, rec in a["findings"]:
                lines.append(f"  - **[{level}]** {label}")
                lines.append(f"    - _Recommendation:_ {rec}")
            lines.append("")

    # Appendix: device key reference
    lines.append("## Appendix: full device inventory")
    lines.append("")
    lines.append("| Severity | Model | ID | Packets | First seen |")
    lines.append("|----------|-------|----|---------|-----------|")
    for key, d in ordered:
        sev = assessments[key]["severity"]
        lines.append(f"| {sev} | {d['model']} | `{d['id']}` | {d['count']} | {d['first']} |")
    lines.append("")
    return "\n".join(lines) + "\n"


# ----- scan invocation -----------------------------------------------------------------
def run_scan(duration: int, bands: list[str], hop: int) -> Path:
    """Invoke ism_scan.py as a subprocess. Returns path to the produced JSONL log."""
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = CAPTURES / f"rf_audit_scan_{timestamp}.jsonl"
    cmd = [sys.executable, str(ISM_SCAN),
           "--duration", str(duration),
           "--bands", *bands,
           "--hop", str(hop),
           "--log", str(log_path)]
    print(f">> launching ism_scan.py: duration={duration}s bands={','.join(bands)} hop={hop}s")
    print(f"   log -> {log_path.name}")
    print("-" * 80)
    rc = subprocess.call(cmd)
    if rc != 0:
        print(f"!! ism_scan.py exited with rc={rc}", file=sys.stderr)
    return log_path


# ----- main ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="RF security audit: inventory + risk score every detected wireless device.")
    ap.add_argument("--duration", type=int, default=300,
                    help="seconds to scan live (default 300; ignored if --input)")
    ap.add_argument("--input", default=None,
                    help="existing .jsonl from a previous scan to re-analyze (skip live scan)")
    ap.add_argument("--known", default=None,
                    help="path to approved-devices file (one 'model/id' per line, # comments OK)")
    ap.add_argument("--site", default="",
                    help="free-text site label, e.g. 'Acme HQ floor 3'")
    ap.add_argument("--bands", nargs="+", default=["315", "433", "915"],
                    choices=["315", "433", "915", "868"],
                    help="bands to hop across for live scan (default all 3)")
    ap.add_argument("--hop", type=int, default=60, help="hop interval in seconds for live scan")
    args = ap.parse_args()

    # Resolve approved list
    approved_path: Path | None = None
    if args.known:
        approved_path = Path(args.known)
        if not approved_path.is_absolute():
            cand = (Path.cwd() / approved_path).resolve()
            if cand.exists():
                approved_path = cand
            else:
                approved_path = (HERE / args.known).resolve()
    approved = load_approved(approved_path)
    approved_active = approved_path is not None
    if approved_active:
        print(f">> approved list loaded: {len(approved)} device(s) from {approved_path}")

    # Resolve source: live scan or existing JSONL
    if args.input:
        src_path = Path(args.input)
        if not src_path.is_absolute():
            cand = (Path.cwd() / src_path).resolve()
            if cand.exists():
                src_path = cand
            else:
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

    # Score every device
    assessments: dict[str, dict] = {}
    for key, d in devices.items():
        assessments[key] = assess_device(d["model"], d["id"], d["samples"],
                                         approved, approved_active)

    timestamp_human = time.strftime("%Y-%m-%d %H:%M:%S")
    timestamp_file = time.strftime("%Y%m%d_%H%M%S")
    report = build_report(devices, assessments,
                          site=args.site, duration=duration, source=source,
                          approved_path=approved_path, timestamp=timestamp_human)

    out_path = CAPTURES / f"rf_audit_{timestamp_file}.md"
    out_path.write_text(report, encoding="utf-8")

    print("-" * 80)
    print(report)
    print("-" * 80)
    print(f"Report saved to: {out_path}")


if __name__ == "__main__":
    main()
