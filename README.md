# Agentic AI Layer for High-Concurrency Railway Tatkal Ticketing

A full-stack multi-agent railway Tatkal booking platform built with **FastAPI**, **LangGraph**, **Gemini 3.5 Flash Lite**, **SQLite WAL**, and **React (Vite + Tailwind)**.

## Key Features
- **Agentic vs. Deterministic Split**: LangGraph + Gemini 3.5 Flash Lite handles natural-language intent, route/berth recommendations, and conversational follow-ups, while **only** `backend/booking_engine.py` can hold, confirm, release, or promote seats inside atomic `BEGIN IMMEDIATE` SQLite WAL transactions.
- **Zero Double-Booking Guarantee**: Enforced via per-train `asyncio.Lock` + SQLite WAL + optimistic `version` checks (verified across 1,000 concurrent requests).
- **Multi-Route Simulated Inventory**: 145 Tatkal seats across 6 trains (`12727`, `12739`, `12951`, `12301`, `12007`, `12841`).
- **Guardrails & Privacy**: Automatic PII masking (`[MASKED_ID]`), sliding-window bot burst throttling, and hallucination blocking on occupied seat IDs.
- **Autonomous Recovery**: 120-second `HELD` locks with automatic expiration, payment timeout recovery, and `WL-1` auto-promotion on cancellation.
- **CO-4 Telemetry & Cost Comparison**: Tracks p50/p95 latency, token usage, and cost per 1,000 requests comparing `NAIVE_BASELINE` vs. `HYBRID_PROPOSED`.

## Setup & Run

### 1. Backend (FastAPI + LangGraph)
```powershell
cd backend
cp .env.example .env   # Add your GEMINI_API_KEY
pip install -r requirements.txt
cd ..
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

### 2. Frontend (React + Vite + Tailwind)
```powershell
cd frontend
npm install
npm run dev
```
Open `http://127.0.0.1:5173/` in your browser.

### 3. 1,000-Request Concurrency Stress Test
With the backend running on port `8000`:
```powershell
python -m backend.stress_test
```
Generates `BENCHMARK_REPORT.md` and verifies `0` double-bookings via SQL audit.
