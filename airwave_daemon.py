"""airwave_daemon.py — the AIRwave logging spine (P0).

FastAPI on config.bind_host:bind_port. Owns the SQLite index, serves the UI,
and broadcasts an SSE feed.

P0 SCOPE — READ ONLY. This daemon does not open the radio, does not spawn
subprocesses, and does not hold the radio lock. It reads the lock (A3) so
/api/health can tell the truth about who has the dongle. Every write endpoint
from spec section 5 is present and returns 501 with a pointer to P1, so the UI
and the MCP server can be written against the final URL shape today.

Run:  python airwave_daemon.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import airwave_config
import airwave_db as db
import airwave_lock
import airwave_preflight

P1_MESSAGE = (
    "Not implemented in P0. Scan control, the radio lock runner and the "
    "confirm gate land in P1 (spec section 10). The daemon is read-only and "
    "holds no radio lock right now."
)

# Populated by main() before uvicorn binds — A6 requires preflight to complete first.
STATE: dict[str, Any] = {
    "cfg": None,
    "preflight": None,
    "started_at": None,
}


def _now_iso() -> str:
    """A9: every SSE frame carries an ISO8601 ts."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── SSE hub ──────────────────────────────────────────────────────────────────

class Hub:
    """Fan-out to connected UI clients. Hand-rolled: no dependency beyond
    fastapi/uvicorn (HALT trigger 4 keeps the install list to two names)."""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    @property
    def client_count(self) -> int:
        return len(self._subs)

    def broadcast(self, kind: str, data: dict[str, Any]) -> None:
        """A9 envelope. Slow clients get dropped frames, never backpressure
        onto the ingest path."""
        frame = {"type": kind, "ts": _now_iso(), "data": data}
        for q in list(self._subs):
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                pass


HUB = Hub()


# ── Lifespan ─────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    STATE["started_at"] = datetime.now(timezone.utc)
    yield


app = FastAPI(title="AIRwave", version="p0", lifespan=lifespan)


def cfg() -> airwave_config.Config:
    c = STATE["cfg"]
    if c is None:  # importing the module without main() (tests, reload)
        c = airwave_config.load()
        STATE["cfg"] = c
    return c


def _radio_snapshot() -> tuple[str, airwave_lock.LockState]:
    """Re-sweep on read so the header never shows a lock that died (A3)."""
    pre: airwave_preflight.PreflightResult | None = STATE["preflight"]
    lock = airwave_lock.sweep(cfg().lock_path, owned_pids=())
    if pre is not None and pre.read_only:
        return airwave_preflight.RADIO_UNAVAILABLE, lock
    if lock.state == airwave_lock.LOCKED_FOREIGN:
        return airwave_preflight.RADIO_LOCKED_FOREIGN, lock
    return airwave_preflight.RADIO_IDLE, lock


# ── READ endpoints (spec section 5) ──────────────────────────────────────────

@app.get("/api/devices")
def api_devices(
    since: str | None = Query(default=None, description="last_seen >= this timestamp"),
    model: str | None = Query(default=None, description="substring match on model"),
):
    conn = db.connect(cfg().db_path)
    try:
        rows = db.query_devices(conn, since=since, model=model)
    finally:
        conn.close()
    return {"count": len(rows), "devices": rows}


@app.get("/api/packets")
def api_packets(
    limit: int = Query(default=200, ge=1, le=5000),
    dev_key: str | None = None,
    model: str | None = None,
    dev_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
):
    conn = db.connect(cfg().db_path)
    try:
        rows = db.query_packets(
            conn, limit=limit, dev_key=dev_key, model=model,
            dev_id=dev_id, since=since, until=until,
        )
    finally:
        conn.close()
    return {"count": len(rows), "packets": rows}


@app.get("/api/scans")
def api_scans(limit: int = Query(default=100, ge=1, le=1000)):
    conn = db.connect(cfg().db_path)
    try:
        rows = db.query_scans(conn, limit=limit)
    finally:
        conn.close()
    return {"count": len(rows), "scans": rows}


@app.get("/api/events")
def api_events(
    severity: str | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
):
    conn = db.connect(cfg().db_path)
    try:
        rows = db.query_events(conn, severity=severity, limit=limit)
    finally:
        conn.close()
    return {"count": len(rows), "events": rows}


@app.get("/api/models")
def api_models():
    """Model -> plain English, populated by airwave_identify.py. Layer one is
    the rtl_433 decoder catalog (ground truth); `blurb` is curated or LLM-written
    and the UI must label LLM blurbs as inferred."""
    conn = db.connect(cfg().db_path)
    try:
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT model, protocol, catalog_name, match_quality, category, "
                "blurb, blurb_model FROM device_models").fetchall()]
        except Exception:                                   # noqa: BLE001
            rows = []      # table absent until identify has been run once
    finally:
        conn.close()
    return {"count": len(rows), "models": {r["model"]: r for r in rows}}


@app.get("/api/narrative")
def api_narrative(limit: int = Query(default=1, ge=1, le=20)):
    """Written briefs from airwave_narrate.py --save. The daemon never calls a
    model itself; a Scheduled Task generates these, the daemon only serves the
    latest. Empty until the first brief has run."""
    conn = db.connect(cfg().db_path)
    try:
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, created, since_h, backend, model, devices, packets, "
                "text FROM narratives ORDER BY created DESC LIMIT ?",
                (limit,)).fetchall()]
        except Exception:                                   # noqa: BLE001
            rows = []      # table absent until narrate --save has been run
    finally:
        conn.close()
    return {"count": len(rows), "narratives": rows}


@app.get("/api/export")
def api_export(
    since: int = Query(default=24, ge=1, le=8760),
    all: bool = Query(default=False),
    redact: bool = Query(default=True),
):
    """Generate a bundle and hand back a .zip. In-process on purpose: this
    reads SQLite and writes files, it never touches the radio, so it is not a
    P1 radio operation and needs no subprocess.

    redact defaults to TRUE. A one-click download that quietly ships the
    neighbours' meter IDs by default would be the wrong default."""
    import airwave_export

    c = cfg()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tag = "redacted" if redact else "full"
    root = Path(c.data_dir).parent / "exports"
    outdir = root / f"airwave_{stamp}_{tag}"

    conn = db.connect(c.db_path)
    try:
        res = airwave_export.build_bundle(conn, None if all else since,
                                          redact, outdir)
    finally:
        conn.close()
    if not res["ok"]:
        raise HTTPException(status_code=404, detail=res.get("reason", "nothing to export"))

    zpath = airwave_export.zip_dir(outdir, root / f"{outdir.name}.zip")
    return FileResponse(str(zpath), media_type="application/zip",
                        filename=zpath.name)


@app.get("/api/health")
def api_health():
    c = cfg()
    pre: airwave_preflight.PreflightResult | None = STATE["preflight"]
    radio_state, lock = _radio_snapshot()

    conn = db.connect(c.db_path)
    try:
        counts = db.counts(conn)
        scmplus = int(conn.execute(
            "SELECT COUNT(*) AS n FROM devices WHERE model = 'SCMplus'"
        ).fetchone()["n"])
    finally:
        conn.close()

    started: datetime | None = STATE["started_at"]
    uptime = (datetime.now(timezone.utc) - started).total_seconds() if started else 0.0

    return {
        "status": "ok",
        "phase": "P0",
        "radio": radio_state,
        "read_only": bool(pre.read_only) if pre else None,
        "rtl433_exe": str(pre.rtl433_exe) if pre and pre.rtl433_exe else None,
        "lock": lock.as_dict(),
        "db": {"path": str(c.db_path), "counts": counts, "scmplus_devices": scmplus},
        "schema_version": pre.schema_version if pre else None,
        "uptime_s": round(uptime, 1),
        "sse_clients": HUB.client_count,
        "bind": f"{c.effective_host}:{c.bind_port}",
        "allow_lan": c.allow_lan,
        "warnings": list(pre.warnings) if pre else [],
        "ts": _now_iso(),
    }


@app.get("/api/stream")
async def api_stream(request: Request):
    """SSE feed. Frames follow A9: {"type","ts","data"}.

    Heartbeats go out as SSE comments, never as frames, so a client that
    switches on `type` never sees something outside the contract.
    """
    q = HUB.subscribe()

    async def gen() -> AsyncIterator[bytes]:
        try:
            radio_state, lock = _radio_snapshot()
            hello = {
                "type": "scan_status",
                "ts": _now_iso(),
                "data": {"radio": radio_state, "lock": lock.as_dict(), "phase": "P0"},
            }
            yield f"data: {json.dumps(hello)}\n\n".encode("utf-8")

            while True:
                if await request.is_disconnected():
                    break
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield b": ping\n\n"
                    continue
                yield f"data: {json.dumps(frame)}\n\n".encode("utf-8")
        finally:
            HUB.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── P1 stubs (spec section 5 write half) ─────────────────────────────────────

def _not_implemented(what: str) -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content={"error": "not_implemented", "phase": "P1", "endpoint": what,
                 "detail": P1_MESSAGE},
    )


@app.post("/api/scan")
async def api_scan_create():
    return _not_implemented("POST /api/scan")


@app.post("/api/scan/{scan_id}/confirm")
async def api_scan_confirm(scan_id: int):
    return _not_implemented(f"POST /api/scan/{scan_id}/confirm")


@app.post("/api/scan/{scan_id}/cancel")
async def api_scan_cancel(scan_id: int):
    return _not_implemented(f"POST /api/scan/{scan_id}/cancel")


@app.post("/api/analyze")
async def api_analyze():
    return _not_implemented("POST /api/analyze")


# ── UI ───────────────────────────────────────────────────────────────────────

@app.get("/")
def index():
    path = cfg().static_dir / "index.html"
    if not path.is_file():
        return JSONResponse(status_code=500, content={"error": f"missing {path}"})
    return FileResponse(str(path))


def _mount_static(c: airwave_config.Config) -> None:
    if c.static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(c.static_dir)), name="static")


# ── Entry point ──────────────────────────────────────────────────────────────

def main() -> int:
    import uvicorn

    try:
        c = airwave_config.load()
    except airwave_config.ConfigError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2

    # A6: preflight completes BEFORE the socket is bound.
    try:
        pre = airwave_preflight.run(c)
    except airwave_preflight.PreflightFatal as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2

    STATE["cfg"] = c
    STATE["preflight"] = pre
    _mount_static(c)

    print("=" * 72)
    print("AIRwave daemon — P0 logging spine (read-only)")
    for n in pre.notes:
        print(f"   {n}")
    for w in pre.warnings:
        print(f"!! {w}")
    print(f">> radio: {pre.radio_state}   schema: {pre.schema_version}")
    print(f">> counts: {pre.counts}")
    print(f">> http://{'127.0.0.1' if c.effective_host in ('0.0.0.0', '::') else c.effective_host}:{c.bind_port}")
    if c.allow_lan and c.effective_host == "0.0.0.0":
        print("   LAN-visible (allow_lan=true). Windows Firewall: inbound TCP "
              f"{c.bind_port}, private profile.")
    print("=" * 72)

    uvicorn.run(app, host=c.effective_host, port=c.bind_port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
