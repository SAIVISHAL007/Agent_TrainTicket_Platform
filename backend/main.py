"""
FastAPI Backend Server (port 8000) for High-Concurrency Agentic Railway Tatkal Ticketing.
"""

import asyncio
import random
from contextlib import asynccontextmanager
from typing import Dict, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.agents import TatkalAgentWorkflow
from backend.booking_engine import TransactionalBookingEngine
from backend.database import get_connection, init_db, seed_inventory


conn = get_connection()
init_db(conn)
seed_inventory(conn, clear_telemetry=False)
engine = TransactionalBookingEngine(conn)
workflow = TatkalAgentWorkflow(engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    conn.close()


app = FastAPI(title="Agentic Railway Tatkal API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class BookRequest(BaseModel):
    prompt: str
    user_token: Optional[str] = None
    client_ip: str = "10.0.0.1"
    user_agent: str = "Mozilla/5.0"
    is_bot: bool = False
    architecture_mode: str = "HYBRID_PROPOSED"
    auto_confirm: bool = False
    is_benchmark: bool = False
    last_pnr: Optional[str] = None
    last_confirmed_pnr: Optional[str] = None
    history: list = []


class PnrActionRequest(BaseModel):
    pnr: Optional[str] = None


@app.get("/")
async def root() -> Dict:
    return {
        "service": "Agentic AI Layer for High-Concurrency Railway Tatkal Ticketing",
        "status": "running",
        "dashboard_url": "http://127.0.0.1:5173/",
        "docs_url": "http://127.0.0.1:8000/docs",
        "endpoints": ["/api/health", "/api/state", "/api/book", "/api/confirm", "/api/timeout", "/api/cancel", "/api/reset", "/api/stress-test"],
        "invariants": engine.get_invariants(),
    }


@app.get("/api/health")
async def health() -> Dict:
    return {"status": "ok", "invariants": engine.get_invariants()}


@app.post("/api/book")
async def book_ticket(req: BookRequest) -> Dict:
    return await workflow.run(
        prompt=req.prompt,
        user_token=req.user_token,
        client_ip=req.client_ip,
        user_agent=req.user_agent,
        is_bot=req.is_bot,
        architecture_mode=req.architecture_mode,
        auto_confirm=req.auto_confirm,
        is_benchmark=req.is_benchmark,
        last_pnr=req.last_pnr,
        last_confirmed_pnr=req.last_confirmed_pnr,
        history=req.history,
    )


@app.post("/api/confirm")
async def confirm_held(req: PnrActionRequest) -> Dict:
    pnr = req.pnr
    if not pnr:
        row = conn.execute("SELECT pnr FROM bookings WHERE status = 'HELD' ORDER BY created_at DESC LIMIT 1;").fetchone()
        if not row:
            return {"ok": False, "message": "No HELD bookings available to confirm."}
        pnr = row["pnr"]
    return await engine.confirm_hold(pnr)


@app.post("/api/timeout")
async def simulate_timeout(req: PnrActionRequest) -> Dict:
    pnr = req.pnr
    if not pnr:
        row = conn.execute("SELECT pnr FROM bookings WHERE status = 'HELD' ORDER BY created_at DESC LIMIT 1;").fetchone()
        if not row:
            return {"ok": False, "message": "No HELD bookings available to timeout."}
        pnr = row["pnr"]
    return await engine.release_hold_and_promote(pnr, reason="PAYMENT_TIMEOUT")


@app.post("/api/cancel")
async def cancel_ticket(req: PnrActionRequest) -> Dict:
    pnr = req.pnr
    if not pnr:
        row = conn.execute("SELECT pnr FROM bookings WHERE status = 'CONFIRMED' ORDER BY created_at DESC LIMIT 1;").fetchone()
        if not row:
            return {"ok": False, "message": "No CONFIRMED bookings available to cancel."}
        pnr = row["pnr"]
    return await engine.cancel_and_promote(pnr)


@app.post("/api/reset")
async def reset_inventory(clear_telemetry: bool = False) -> Dict:
    seed_inventory(conn, clear_telemetry=clear_telemetry)
    return {"ok": True, "message": "Inventory reset to 50 seats on 12727 & 15 seats on 12739."}


@app.get("/api/state")
async def get_state() -> Dict:
    all_seats = [
        dict(r)
        for r in conn.execute(
            "SELECT seat_id, train_no, train_name, origin, destination, coach_class, seat_number, berth_type, fare_inr, status, held_pnr, hold_expires_at FROM seats ORDER BY train_no, coach_class DESC, seat_number ASC;"
        ).fetchall()
    ]
    seats_by_train: Dict[str, list] = {}
    for s in all_seats:
        seats_by_train.setdefault(s["train_no"], []).append(s)
    seats_12727 = seats_by_train.get("12727", [])
    seats_12739 = seats_by_train.get("12739", [])
    waitlist = [
        dict(r)
        for r in conn.execute(
            "SELECT pnr, user_token, train_no, coach_class, wl_position, status FROM bookings WHERE status = 'WAITLISTED' ORDER BY wl_position ASC;"
        ).fetchall()
    ]
    recent_bookings = [
        dict(r)
        for r in conn.execute(
            "SELECT pnr, train_no, coach_class, seat_id, status, wl_position FROM bookings ORDER BY created_at DESC LIMIT 15;"
        ).fetchall()
    ]
    audit_logs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, event_type, message, details, created_at FROM audit_logs ORDER BY id DESC LIMIT 25;"
        ).fetchall()
    ]

    telemetry = {}
    for mode in ("HYBRID_PROPOSED", "NAIVE_BASELINE"):
        rows = conn.execute(
            "SELECT latency_ms, prompt_tokens, completion_tokens, estimated_cost_usd, outcome FROM telemetry_metrics WHERE architecture_mode = ?;",
            (mode,),
        ).fetchall()
        if rows:
            lats = sorted(r["latency_ms"] for r in rows)
            n = len(lats)
            total_cost = sum(r["estimated_cost_usd"] for r in rows)
            telemetry[mode] = {
                "count": n,
                "p50_ms": round(lats[int(0.50 * n)], 2),
                "p95_ms": round(lats[min(n - 1, int(0.95 * n))], 2),
                "cost_per_1000_usd": round((total_cost / n) * 1000.0, 5),
                "total_tokens": sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows),
            }
        else:
            telemetry[mode] = {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "cost_per_1000_usd": 0.0, "total_tokens": 0}

    return {
        "llm_connected": workflow._client is not None,
        "model_name": workflow.model_name,
        "invariants": engine.get_invariants(),
        "trains_overview": engine.get_trains_overview(),
        "seats_by_train": seats_by_train,
        "seats_12727": seats_12727,
        "seats_12739": seats_12739,
        "waitlist": waitlist,
        "recent_bookings": recent_bookings,
        "audit_logs": audit_logs,
        "telemetry": telemetry,
    }


@app.post("/api/stress-test")
async def run_in_app_stress_test() -> Dict:
    """Runs a 1,000-request burst (500 Hybrid + 500 Naive Baseline) for live CO-4 comparison."""
    from backend.stress_test import run_burst_in_process

    return await run_burst_in_process(workflow, engine, conn)


@app.post("/api/demo/waitlist-recovery")
async def demo_waitlist_recovery() -> Dict:
    """Fills Train 12739 (15 seats), adds WL-1, cancels 1 confirmed seat, and auto-promotes WL-1."""
    confirmed_pnrs = []
    for _ in range(15):
        r = await engine.acquire_hold_or_waitlist(
            user_token="USR-FILL",
            train_no="12739",
            coach_class="3AC",
            berth_pref=None,
            fallback_policy=[],
            agent_reasoning="WAITLIST_DEMO_FILL",
        )
        if r.get("status") == "HELD" and r.get("pnr"):
            await engine.confirm_hold(r["pnr"])
            confirmed_pnrs.append(r["pnr"])

    wl_res = await engine.acquire_hold_or_waitlist(
        user_token="USR-WAITLIST-VIP",
        train_no="12739",
        coach_class="3AC",
        berth_pref=None,
        fallback_policy=[],
        agent_reasoning="WAITLIST_DEMO_WL1",
    )
    cancel_res = {"promoted": None}
    if confirmed_pnrs:
        cancel_res = await engine.cancel_and_promote(confirmed_pnrs[0])

    return {
        "ok": True,
        "filled_seats": len(confirmed_pnrs),
        "waitlist_pnr": wl_res.get("pnr"),
        "cancelled_pnr": confirmed_pnrs[0] if confirmed_pnrs else None,
        "promoted": cancel_res.get("promoted"),
        "message": (
            f"Filled 12739 ({len(confirmed_pnrs)} seats) -> Created WL-1 ({wl_res.get('pnr')}) -> "
            f"Cancelled {confirmed_pnrs[0] if confirmed_pnrs else 'N/A'} -> "
            f"Auto-promoted {cancel_res.get('promoted', {}).get('pnr', 'N/A')}!"
        ),
    }


@app.get("/api/report")
async def download_report():
    from fastapi.responses import PlainTextResponse
    from pathlib import Path

    report_file = Path(__file__).resolve().parent.parent / "BENCHMARK_REPORT.md"
    inv = engine.get_invariants()
    base = report_file.read_text(encoding="utf-8") if report_file.exists() else "# Tatkal Benchmark Report\n"
    live_section = (
        f"\n\n## Live SQLite Invariant Audit\n"
        f"- `double_booking_count`: **{inv['double_booking_count']}**\n"
        f"- `total_seats`: {inv['total_seats']} (Avail: {inv['available_seats']}, Held: {inv['held_seats']}, Confirmed: {inv['confirmed_seats']})\n"
        f"- `seat_conservation`: {inv['seat_conservation']}\n"
    )
    return PlainTextResponse(
        content=base + live_section,
        headers={"Content-Disposition": 'attachment; filename="TATKAL_BENCHMARK_REPORT.md"'},
    )
