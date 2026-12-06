"""
SQLite WAL Database & Per-Train Async Lock Manager.
Configures strict serializable isolation for Tatkal seat inventory across multiple routes.
"""

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Dict


DB_PATH = Path(__file__).resolve().parent / "tatkal_railway.db"

_train_locks: Dict[str, asyncio.Lock] = {}
_global_lock = asyncio.Lock()


def get_train_lock(train_no: str) -> asyncio.Lock:
    if train_no not in _train_locks:
        _train_locks[train_no] = asyncio.Lock()
    return _train_locks[train_no]


def get_global_lock() -> asyncio.Lock:
    return _global_lock


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(DB_PATH),
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    # Recreate seats if schema lacks origin/destination from older version
    cols = [r["name"] for r in cur.execute("PRAGMA table_info(seats);").fetchall()]
    if cols and "origin" not in cols:
        cur.executescript("DROP TABLE IF EXISTS bookings; DROP TABLE IF EXISTS seats;")

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS seats (
            seat_id TEXT PRIMARY KEY,
            train_no TEXT NOT NULL,
            train_name TEXT NOT NULL,
            origin TEXT NOT NULL,
            destination TEXT NOT NULL,
            coach_class TEXT NOT NULL,
            seat_number INTEGER NOT NULL,
            berth_type TEXT NOT NULL,
            fare_inr REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'AVAILABLE',
            held_pnr TEXT,
            hold_expires_at REAL,
            version INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS bookings (
            pnr TEXT PRIMARY KEY,
            user_token TEXT NOT NULL,
            train_no TEXT NOT NULL,
            coach_class TEXT NOT NULL,
            seat_id TEXT,
            status TEXT NOT NULL,
            wl_position INTEGER,
            agent_reasoning TEXT,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS telemetry_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            architecture_mode TEXT NOT NULL,
            request_id TEXT NOT NULL,
            latency_ms REAL NOT NULL,
            prompt_tokens INTEGER NOT NULL,
            completion_tokens INTEGER NOT NULL,
            estimated_cost_usd REAL NOT NULL,
            outcome TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            message TEXT NOT NULL,
            details TEXT,
            created_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_seats_train_status
            ON seats(train_no, status, coach_class, berth_type);
        CREATE INDEX IF NOT EXISTS idx_bookings_status
            ON bookings(train_no, status, wl_position);
        CREATE INDEX IF NOT EXISTS idx_telemetry_mode
            ON telemetry_metrics(architecture_mode);
        """
    )


def seed_inventory(conn: sqlite3.Connection, clear_telemetry: bool = False) -> None:
    """
    Seed simulated Tatkal inventory across multiple Indian railway corridors:
      - VSKP -> HYD: 12727 Godavari Express (50 seats: 30 SL @ ₹450, 20 3AC @ ₹1180)
      - VSKP -> HYD: 12739 Garib Rath Express (15 seats: 3AC @ ₹890)
      - NDLS -> MMCT: 12951 Mumbai Rajdhani (20 seats: 3AC @ ₹2450)
      - NDLS -> HWH: 12301 Howrah Rajdhani (20 seats: 3AC @ ₹2550)
      - MAS -> SBC: 12007 Chennai-Bangalore Shatabdi (20 seats: CC @ ₹1050)
      - VSKP -> MAS: 12841 Coromandel Express (20 seats: 12 SL @ ₹520, 8 3AC @ ₹1320)
    """
    berths = ["LOWER", "MIDDLE", "UPPER", "SIDE_LOWER"]
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE;")
    try:
        cur.execute("DELETE FROM bookings;")
        cur.execute("DELETE FROM seats;")
        cur.execute("DELETE FROM audit_logs;")
        if clear_telemetry:
            cur.execute("DELETE FROM telemetry_metrics;")

        rows = []

        # 1. 12727 Godavari Express (VSKP -> HYD): 30 SL @ 450 + 20 3AC @ 1180
        for i in range(1, 31):
            rows.append((f"12727-SL-{i:02d}", "12727", "Godavari Express", "VSKP", "HYD", "SL", i, berths[(i - 1) % 4], 450.0, "AVAILABLE", None, None, 0))
        for i in range(1, 21):
            rows.append((f"12727-3AC-{i:02d}", "12727", "Godavari Express", "VSKP", "HYD", "3AC", i, berths[(i - 1) % 4], 1180.0, "AVAILABLE", None, None, 0))

        # 2. 12739 Garib Rath (VSKP -> HYD): 15 3AC @ 890
        for i in range(1, 16):
            rows.append((f"12739-3AC-{i:02d}", "12739", "Garib Rath Express", "VSKP", "HYD", "3AC", i, berths[(i - 1) % 4], 890.0, "AVAILABLE", None, None, 0))

        # 3. 12951 Mumbai Rajdhani (NDLS -> MMCT): 20 3AC @ 2450
        for i in range(1, 21):
            rows.append((f"12951-3AC-{i:02d}", "12951", "Mumbai Rajdhani", "NDLS", "MMCT", "3AC", i, berths[(i - 1) % 4], 2450.0, "AVAILABLE", None, None, 0))

        # 4. 12301 Howrah Rajdhani (NDLS -> HWH): 20 3AC @ 2550
        for i in range(1, 21):
            rows.append((f"12301-3AC-{i:02d}", "12301", "Howrah Rajdhani", "NDLS", "HWH", "3AC", i, berths[(i - 1) % 4], 2550.0, "AVAILABLE", None, None, 0))

        # 5. 12007 Shatabdi Express (MAS -> SBC): 20 CC @ 1050
        for i in range(1, 21):
            rows.append((f"12007-CC-{i:02d}", "12007", "Chennai-SBC Shatabdi", "MAS", "SBC", "CC", i, "WINDOW" if i % 2 == 1 else "AISLE", 1050.0, "AVAILABLE", None, None, 0))

        # 6. 12841 Coromandel Express (VSKP -> MAS): 12 SL @ 520 + 8 3AC @ 1320
        for i in range(1, 13):
            rows.append((f"12841-SL-{i:02d}", "12841", "Coromandel Express", "VSKP", "MAS", "SL", i, berths[(i - 1) % 4], 520.0, "AVAILABLE", None, None, 0))
        for i in range(1, 9):
            rows.append((f"12841-3AC-{i:02d}", "12841", "Coromandel Express", "VSKP", "MAS", "3AC", i, berths[(i - 1) % 4], 1320.0, "AVAILABLE", None, None, 0))

        cur.executemany(
            """
            INSERT INTO seats
            (seat_id, train_no, train_name, origin, destination, coach_class, seat_number, berth_type, fare_inr, status, held_pnr, hold_expires_at, version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            rows,
        )
        cur.execute(
            "INSERT INTO audit_logs (event_type, message, details, created_at) VALUES (?, ?, ?, ?);",
            ("SYSTEM_SEED", "Seeded 145 Tatkal seats across 6 trains & 5 Indian corridors (WAL=ON)", "12727,12739,12951,12301,12007,12841", time.time()),
        )
        cur.execute("COMMIT;")
    except Exception:
        cur.execute("ROLLBACK;")
        raise
