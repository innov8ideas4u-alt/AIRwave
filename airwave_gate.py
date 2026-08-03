"""airwave_gate.py — the P0 gate, run programmatically (A8).

A8 insists the gate is executed, not eyeballed. This runs all four checks and
prints each query verbatim next to its result.

    python airwave_gate.py

Honours AIRWAVE_CONFIG, so the daemon URL comes from config like everything else.
"""
from __future__ import annotations

import json
import sqlite3
import sys

import airwave_config

CHECK_1 = "SELECT COUNT(*) FROM devices WHERE model = 'SCMplus';"
CHECK_2 = "SELECT COUNT(*) FROM packets;"


def main() -> int:
    cfg = airwave_config.load()
    results: list[tuple[str, bool, str]] = []

    print("=" * 72)
    print("AIRwave P0 GATE (A8)")
    print(f"db        {cfg.db_path}")
    print(f"daemon    {cfg.base_url}")
    print("=" * 72)

    conn = sqlite3.connect(str(cfg.db_path))
    try:
        scmplus = conn.execute(CHECK_1.rstrip(";")).fetchone()[0]
        packets = conn.execute(CHECK_2.rstrip(";")).fetchone()[0]
    finally:
        conn.close()

    print(f"\n1. {CHECK_1}   -- must be >= 2")
    print(f"   -> {scmplus}")
    ok1 = scmplus >= 2
    results.append(("SCMplus devices >= 2", ok1, str(scmplus)))

    print(f"\n2. {CHECK_2}                           -- must be > 0")
    print(f"   -> {packets}")
    ok2 = packets > 0
    results.append(("packets > 0", ok2, str(packets)))

    print(f"\n3. curl {cfg.base_url}/api/health          -- 200, radio state")
    try:
        import httpx
        r = httpx.get(f"{cfg.base_url}/api/health", timeout=5.0)
        print(f"   -> HTTP {r.status_code}")
        health = r.json()
        print("   " + json.dumps(health, indent=2).replace("\n", "\n   "))
        ok3 = r.status_code == 200
        results.append((f"/api/health 200 (radio={health.get('radio')})", ok3, f"HTTP {r.status_code}"))
        health_scmplus = health.get("db", {}).get("scmplus_devices")
    except Exception as exc:  # noqa: BLE001 - gate reports, never raises
        print(f"   -> FAILED: {type(exc).__name__}: {exc}")
        results.append(("/api/health 200", False, str(exc)))
        health_scmplus = None

    print("\n4. airwave_devices via MCP returns the same count as the SQL")
    try:
        import airwave_mcp
        payload = airwave_mcp.airwave_devices(model="SCMplus")
        mcp_count = payload.get("count")
        print(f"   -> airwave_devices(model='SCMplus').count = {mcp_count}")
        print(f"      SQL said {scmplus}; /api/health said {health_scmplus}")
        ok4 = mcp_count == scmplus
        results.append(("MCP count == SQL count", ok4, f"{mcp_count} vs {scmplus}"))
    except Exception as exc:  # noqa: BLE001
        print(f"   -> FAILED: {type(exc).__name__}: {exc}")
        results.append(("MCP count == SQL count", False, str(exc)))

    print("\n" + "=" * 72)
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({detail})")
    passed = all(ok for _, ok, _ in results)
    print(f"\nP0 GATE: {'PASS' if passed else 'FAIL'}")
    print("=" * 72)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
