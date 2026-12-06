# Agentic AI Layer for High-Concurrency Railway Ticketing

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Multi--Agent-1C3C3C)
![SQLite WAL](https://img.shields.io/badge/SQLite-WAL%20Serializable-003B57?logo=sqlite&logoColor=white)
![React](https://img.shields.io/badge/React-18%20%2B%20Vite%20%2B%20Tailwind-61DAFB?logo=react&logoColor=black)

A full-stack **Hybrid Agentic + Deterministic Railway Tatkal Ticketing Platform** that enables natural-language route discovery, multi-passenger booking, seat hold management, waitlist auto-promotion, and atomic ticket rebooking under heavy concurrent load—while strictly guaranteeing **zero double-bookings**.

![Dashboard Overview](docs/screenshots/dashboard_overview.png)

---

## Why This Architecture Exists

Placing a Large Language Model directly in front of a high-contention ticketing database fails in production for four reasons:
1. **Non-determinism & Hallucinations**: Two concurrent LLM calls reading the same seat availability will both tell users their seat is confirmed unless a transactional lock arbitrates the write.
2. **Latency vs. Token Cost**: Routing every routine Tatkal request through an LLM adds hundreds of milliseconds of latency and high token costs during flash-crowd spikes.
3. **Bot & Scalper Abuse**: Unthrottled natural-language endpoints let automated scripts exhaust scarce Tatkal inventory and drain API quotas.
4. **Passenger PII Exposure**: Sending raw phone numbers, emails, or national ID numbers to external model APIs leaks sensitive personal data.

### How This Platform Solves It (The Agentic vs. Deterministic Split)
The language model is **never** allowed to write to `seats` or `bookings`. Instead, requests flow through a 4-stage **LangGraph** pipeline backed by a serializable **SQLite WAL** engine:

```mermaid
flowchart LR
    U["Passenger (React UI)"] --> G["1. Guardrail & PII Vault\nBot Throttle + [MASKED_ID]"]
    G --> P["2. Tiered Hybrid Planner\nFastRule (~3ms) / Gemini Async"]
    P -->|CHAT / Inquiry| U
    P -->|Structured Intent| H["3. Hallucination Guard\nSeat State Verifier"]
    H --> D["4. Transactional Engine\nPer-Train Lock + SQLite WAL"]
    D --> R["Autonomous Recovery\n120s TTL • WL-1 Auto-Promote • Rebook"]
```

- **Agentic Layer (`backend/agents.py`)**: Handles conversational route/fare inquiries, group travel suggestions, berth preferences, negation safety (*"don't confirm"* → releases hold), and multi-step fallback planning (`Preferred Berth → Any Berth in Class → 3AC → Waitlist ≤ 10 → Alternate Train`).
- **Deterministic Core (`backend/booking_engine.py`)**: Holds exclusive write authority over SQLite (`PRAGMA journal_mode=WAL` + `BEGIN IMMEDIATE` + per-train `asyncio.Lock` + optimistic `version` CAS).

---

## Core Capabilities

- **Conversational Multi-Turn Booking**: Ask open-ended route questions, switch berths/trains mid-conversation, book 1–4 seats atomically, confirm holds, cancel, or rebook in plain English.
- **Multi-Corridor Simulated Inventory**: 145 Tatkal seats across 6 Indian railway trains:
  - `12727` Godavari Express (`VSKP → HYD` • `30 SL @ ₹450`, `20 3AC @ ₹1,180`)
  - `12739` Garib Rath Express (`VSKP → HYD` • `15 3AC @ ₹890`)
  - `12951` Mumbai Rajdhani (`NDLS → MMCT` • `20 3AC @ ₹2,450`)
  - `12301` Howrah Rajdhani (`NDLS → HWH` • `20 3AC @ ₹2,550`)
  - `12007` Shatabdi Express (`MAS → SBC` • `20 CC @ ₹1,050`)
  - `12841` Coromandel Express (`VSKP → MAS` • `12 SL @ ₹520`, `8 3AC @ ₹1,320`)
- **120-Second Seat Hold Locks & Live Countdown**: Acquired seats enter an amber `HELD` state with a live `M:SS` countdown; expired holds are automatically reclaimed on the next transaction.
- **Autonomous Waitlist Promotion & Atomic Rebooking**: Payment timeouts, user cancellations (including multi-seat group bookings), and one-step rebookings (`"Cancel PNR... and rebook on 12739 3AC"`) immediately free all associated seats and promote `WL-1 → CONFIRMED` inside the same database transaction.
- **Pre-LLM Privacy & Ingress Security**: Masks 10-digit phones, 12-digit IDs, and emails into `[MASKED_ID]` locally before cloud inference, throttles automated script bursts, and blocks attempts to force-book occupied seat IDs.

![Conversational Group Hold](docs/screenshots/conversational_booking.png)

---

## 1,000-Request Concurrency Benchmark

`backend/stress_test.py` runs an isolated **1,000 vs. 1,000** concurrent burst comparing an **Always-LLM Baseline** against the **Proposed Hybrid Tiered Architecture** (incorporating a 10% headless bot flood, 20% payment timeouts, 10% cancellations, and atomic rebookings):

| Metric | Naive Always-LLM (1,000 Reqs) | Proposed Hybrid (1,000 Reqs) | Result |
|---|---|---|---|
| **Double-Booking Count (SQL Audit)** | `0` | **`0`** | Zero double-bookings |
| **Seat Conservation (`145/145`)** | `PASS` | **`PASS`** | Zero leaked/orphaned seats |
| **Peak Engine Throughput** | `509.50 req/s` | **`529.82 req/s`** | Higher burst capacity |
| **HTTP Loopback p50 / p95 Latency** | `452.37 ms / 606.39 ms` | **`382.61 ms / 506.28 ms`** | 15.4% faster median latency |
| **Cost per 1,000 Requests (USD)** | `$0.26920` | **`$0.05781`** | **78.5% lower token cost** |

![Stress Test Telemetry](docs/screenshots/stress_test_results.png)

---

## Project Structure

```text
Agent_TrainTicket_Platform/
├── backend/
│   ├── .env.example          # Environment template (GEMINI_API_KEY, GEMINI_MODEL)
│   ├── database.py           # SQLite WAL setup, per-train asyncio locks & 6-train seeder
│   ├── booking_engine.py     # Deterministic ACID hold, confirm, cancel & WL promotion engine
│   ├── agents.py             # 4-node LangGraph workflow, PII mask, bot guard & 429 breaker
│   ├── main.py               # FastAPI REST server & telemetry endpoints (port 8000)
│   ├── stress_test.py        # 1,000 vs. 1,000 concurrent load & chaos benchmark runner
│   └── requirements.txt      # Python dependencies
├── frontend/
│   ├── src/
│   │   ├── App.jsx           # Soft-white React dashboard, chat session & live seat map
│   │   ├── main.jsx          # React entry point
│   │   └── index.css         # Tailwind CSS directives
│   ├── package.json          # Frontend dependencies & scripts
│   └── vite.config.js        # Vite dev server configuration (port 5173)
├── docs/screenshots/         # High-DPI application verification screenshots
└── BENCHMARK_REPORT.md       # Generated concurrency & cost evaluation summary
```

---

## Quickstart

### Prerequisites
- **Python 3.11+**
- **Node.js 18+** & `npm`
- A Google AI Studio API key (optional — if omitted or rate-limited, the tiered router automatically falls back to the local rule parser)

### 1. Start the Backend (`http://127.0.0.1:8000`)
```powershell
cd backend
copy .env.example .env
# Edit backend/.env and paste your GEMINI_API_KEY
pip install -r requirements.txt
cd ..
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```
Interactive OpenAPI documentation is available at `http://127.0.0.1:8000/docs`.

### 2. Start the Frontend (`http://127.0.0.1:5173`)
```powershell
cd frontend
npm install
npm run dev
```
Open `http://127.0.0.1:5173/` in your browser.

### 3. Run the 1,000-Request Stress Test
With the backend server running:
```powershell
python -m backend.stress_test
```
This executes both 1,000-request waves, verifies `0` double-bookings via SQL (`GROUP BY seat_id HAVING COUNT(*) > 1`), and updates `BENCHMARK_REPORT.md`.

---

## REST API Overview

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/health` | Returns system health and live `double_booking_count` invariant (`0`) |
| `GET` | `/api/state` | Returns all 145 seats by train, waitlist queue, active tickets & cost telemetry |
| `POST` | `/api/book` | Runs the LangGraph pipeline (`CHAT`, `BOOK`, `CONFIRM`, `MODIFY_HOLD`, `CANCEL`, `REBOOK`) |
| `POST` | `/api/confirm` | Commits a `HELD` booking (single or multi-seat group) to `CONFIRMED` |
| `POST` | `/api/timeout` | Simulates a payment timeout, frees held seat(s), and auto-promotes `WL-1` |
| `POST` | `/api/cancel` | Cancels a `CONFIRMED` PNR, releases all group seats, and promotes waitlisted users |
| `POST` | `/api/reset` | Resets simulated inventory back to 145 available seats |
| `POST` | `/api/stress-test` | Triggers the 1,000 vs. 1,000 concurrency benchmark directly from the UI |
| `GET` | `/api/report` | Downloads the live benchmark & SQLite invariant audit report (`.md`) |

---

## Author

**Chelluri Sai Vishal**  
Department of Computer Science & Engineering (AI & ML)  
Anil Neerukonda Institute of Technology and Sciences (ANITS), Visakhapatnam
