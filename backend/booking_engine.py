"""
Deterministic Transactional Booking Engine (backend/booking_engine.py).

HARD ARCHITECTURAL INVARIANT:
  The LLM / LangGraph planner may ONLY propose structured booking intents
  (train_no, coach_class, berth_pref, fallback_policy).
  ONLY this module has write access to `seats` and `bookings`.
"""

import sqlite3
import time
import uuid
from typing import Dict, List, Optional

from backend.database import get_global_lock, get_train_lock


HOLD_TTL_SECONDS = 120.0
MAX_WAITLIST = 15


class TransactionalBookingEngine:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    async def log_audit(self, event_type: str, message: str, details: str = "") -> None:
        async with get_global_lock():
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    "INSERT INTO audit_logs (event_type, message, details, created_at) VALUES (?, ?, ?, ?);",
                    (event_type, message, details, time.time()),
                )
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    async def log_telemetry(
        self,
        architecture_mode: str,
        request_id: str,
        latency_ms: float,
        prompt_tokens: int,
        completion_tokens: int,
        estimated_cost_usd: float,
        outcome: str,
    ) -> None:
        async with get_global_lock():
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    INSERT INTO telemetry_metrics
                    (architecture_mode, request_id, latency_ms, prompt_tokens, completion_tokens, estimated_cost_usd, outcome, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        architecture_mode,
                        request_id,
                        latency_ms,
                        prompt_tokens,
                        completion_tokens,
                        estimated_cost_usd,
                        outcome,
                        time.time(),
                    ),
                )
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def _reclaim_expired_holds_in_tx(self, cur: sqlite3.Cursor, now: float) -> int:
        expired = cur.execute(
            """
            SELECT seat_id, held_pnr FROM seats
            WHERE status = 'HELD' AND hold_expires_at IS NOT NULL AND hold_expires_at < ?;
            """,
            (now,),
        ).fetchall()
        for row in expired:
            cur.execute(
                """
                UPDATE seats
                SET status = 'AVAILABLE', held_pnr = NULL, hold_expires_at = NULL, version = version + 1
                WHERE seat_id = ? AND status = 'HELD';
                """,
                (row["seat_id"],),
            )
            if row["held_pnr"]:
                cur.execute(
                    "UPDATE bookings SET status = 'FAILED', seat_id = NULL WHERE pnr = ? AND status = 'HELD';",
                    (row["held_pnr"],),
                )
        return len(expired)

    def _promote_waitlist_in_tx(self, cur: sqlite3.Cursor, train_no: str, seat_id: str) -> Optional[Dict]:
        """Must be called inside an active BEGIN IMMEDIATE transaction."""
        seat = cur.execute(
            "SELECT seat_id, train_no, coach_class, berth_type, fare_inr, status FROM seats WHERE seat_id = ?;",
            (seat_id,),
        ).fetchone()
        if not seat or seat["status"] != "AVAILABLE":
            return None

        wl = cur.execute(
            """
            SELECT pnr, user_token, coach_class, wl_position
            FROM bookings
            WHERE train_no = ? AND status = 'WAITLISTED'
            ORDER BY wl_position ASC
            LIMIT 1;
            """,
            (train_no,),
        ).fetchone()
        if not wl:
            return None

        cur.execute(
            """
            UPDATE seats
            SET status = 'CONFIRMED', held_pnr = ?, hold_expires_at = NULL, version = version + 1
            WHERE seat_id = ? AND status = 'AVAILABLE';
            """,
            (wl["pnr"], seat["seat_id"]),
        )
        if cur.rowcount != 1:
            return None

        cur.execute(
            """
            UPDATE bookings
            SET status = 'CONFIRMED', seat_id = ?, coach_class = ?, wl_position = NULL,
                agent_reasoning = COALESCE(agent_reasoning, '') || ' -> AUTO_PROMOTED_FROM_WL'
            WHERE pnr = ?;
            """,
            (seat["seat_id"], seat["coach_class"], wl["pnr"]),
        )
        cur.execute(
            "INSERT INTO audit_logs (event_type, message, details, created_at) VALUES (?, ?, ?, ?);",
            (
                "WAITLIST_PROMOTED",
                f"Auto-promoted {wl['pnr']} (WL-{wl['wl_position']}) -> {seat['seat_id']}",
                f"train={train_no}",
                time.time(),
            ),
        )
        return {"pnr": wl["pnr"], "seat_id": seat["seat_id"], "user_token": wl["user_token"]}

    async def acquire_hold_or_waitlist(
        self,
        user_token: str,
        train_no: str,
        coach_class: str,
        berth_pref: Optional[str],
        fallback_policy: List[str],
        agent_reasoning: str,
        force_seat_id: Optional[str] = None,
    ) -> Dict:
        """
        Atomically acquire a 120-second HELD lock on an available seat following
        the planner's fallback policy, OR place into WAITLISTED (up to WL-15).
        """
        lock = get_train_lock(train_no)
        async with lock:
            cur = self.conn.cursor()
            now = time.time()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                self._reclaim_expired_holds_in_tx(cur, now)

                # Hallucination / force-seat check
                if force_seat_id:
                    target = cur.execute(
                        "SELECT seat_id, status FROM seats WHERE seat_id = ?;",
                        (force_seat_id,),
                    ).fetchone()
                    if not target or target["status"] != "AVAILABLE":
                        cur.execute(
                            "INSERT INTO audit_logs (event_type, message, details, created_at) VALUES (?, ?, ?, ?);",
                            (
                                "HALLUCINATION_BLOCKED",
                                f"Rejected force-book on occupied/invalid seat {force_seat_id}",
                                f"status={target['status'] if target else 'NOT_FOUND'}",
                                now,
                            ),
                        )
                        cur.execute("COMMIT;")
                        return {
                            "status": "FAILED",
                            "pnr": None,
                            "seat_id": None,
                            "train_no": train_no,
                            "coach_class": coach_class,
                            "wl_position": None,
                            "fare_inr": 0.0,
                            "message": f"Hallucination Guardrail: Seat {force_seat_id} is not AVAILABLE.",
                        }

                # Try candidate search order:
                # 1. Preferred class + preferred berth
                # 2. Preferred class + any berth
                # 3. Adjacent class (3AC if SL requested)
                candidate = None
                search_attempts = []
                if berth_pref:
                    search_attempts.append((train_no, coach_class, berth_pref))
                search_attempts.append((train_no, coach_class, None))
                if "ADJACENT_CLASS_3AC" in fallback_policy and coach_class == "SL":
                    search_attempts.append((train_no, "3AC", berth_pref))
                    search_attempts.append((train_no, "3AC", None))

                for t_no, c_cls, b_pref in search_attempts:
                    if b_pref:
                        candidate = cur.execute(
                            """
                            SELECT seat_id, train_no, coach_class, berth_type, fare_inr, version
                            FROM seats
                            WHERE train_no = ? AND coach_class = ? AND berth_type = ? AND status = 'AVAILABLE'
                            LIMIT 1;
                            """,
                            (t_no, c_cls, b_pref),
                        ).fetchone()
                    else:
                        candidate = cur.execute(
                            """
                            SELECT seat_id, train_no, coach_class, berth_type, fare_inr, version
                            FROM seats
                            WHERE train_no = ? AND coach_class = ? AND status = 'AVAILABLE'
                            LIMIT 1;
                            """,
                            (t_no, c_cls),
                        ).fetchone()
                    if candidate:
                        break

                pnr = f"PNR{uuid.uuid4().hex[:7].upper()}"

                if candidate:
                    cur.execute(
                        """
                        UPDATE seats
                        SET status = 'HELD', held_pnr = ?, hold_expires_at = ?, version = version + 1
                        WHERE seat_id = ? AND status = 'AVAILABLE' AND version = ?;
                        """,
                        (pnr, now + HOLD_TTL_SECONDS, candidate["seat_id"], candidate["version"]),
                    )
                    if cur.rowcount != 1:
                        cur.execute("ROLLBACK;")
                        return {"status": "FAILED", "message": "Concurrency conflict, please retry."}

                    cur.execute(
                        """
                        INSERT INTO bookings
                        (pnr, user_token, train_no, coach_class, seat_id, status, wl_position, agent_reasoning, created_at)
                        VALUES (?, ?, ?, ?, ?, 'HELD', NULL, ?, ?);
                        """,
                        (
                            pnr,
                            user_token,
                            candidate["train_no"],
                            candidate["coach_class"],
                            candidate["seat_id"],
                            agent_reasoning,
                            now,
                        ),
                    )
                    cur.execute("COMMIT;")
                    return {
                        "status": "HELD",
                        "pnr": pnr,
                        "seat_id": candidate["seat_id"],
                        "train_no": candidate["train_no"],
                        "coach_class": candidate["coach_class"],
                        "berth_type": candidate["berth_type"],
                        "fare_inr": candidate["fare_inr"],
                        "wl_position": None,
                        "message": f"120s HELD lock acquired on {candidate['seat_id']} (₹{candidate['fare_inr']:.0f})",
                    }

                # No seats on primary train -> Check Waitlist (up to MAX_WAITLIST = 15)
                row = cur.execute(
                    "SELECT COALESCE(MAX(wl_position), 0) AS max_wl FROM bookings WHERE train_no = ? AND status = 'WAITLISTED';",
                    (train_no,),
                ).fetchone()
                current_wl = int(row["max_wl"])
                if current_wl < MAX_WAITLIST:
                    next_wl = current_wl + 1
                    cur.execute(
                        """
                        INSERT INTO bookings
                        (pnr, user_token, train_no, coach_class, seat_id, status, wl_position, agent_reasoning, created_at)
                        VALUES (?, ?, ?, ?, NULL, 'WAITLISTED', ?, ?, ?);
                        """,
                        (pnr, user_token, train_no, coach_class, next_wl, agent_reasoning, now),
                    )
                    cur.execute("COMMIT;")
                    return {
                        "status": "WAITLISTED",
                        "pnr": pnr,
                        "seat_id": None,
                        "train_no": train_no,
                        "coach_class": coach_class,
                        "fare_inr": 0.0,
                        "wl_position": next_wl,
                        "message": f"Train {train_no} full. Placed on Waitlist WL-{next_wl}.",
                    }

                cur.execute("COMMIT;")
                return {
                    "status": "FAILED",
                    "pnr": None,
                    "seat_id": None,
                    "train_no": train_no,
                    "coach_class": coach_class,
                    "fare_inr": 0.0,
                    "wl_position": None,
                    "message": f"Train {train_no} Tatkal & Waitlist (WL-{MAX_WAITLIST}) exhausted.",
                }
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    async def acquire_group_hold(
        self,
        user_token: str,
        train_no: str,
        coach_class: str,
        berth_pref: Optional[str],
        quantity: int,
        agent_reasoning: str,
    ) -> Dict:
        """Atomically hold `quantity` seats in a single all-or-nothing transaction."""
        quantity = max(2, min(4, quantity))
        lock = get_train_lock(train_no)
        async with lock:
            cur = self.conn.cursor()
            now = time.time()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                self._reclaim_expired_holds_in_tx(cur, now)
                if berth_pref:
                    rows = cur.execute(
                        """
                        SELECT seat_id, train_no, coach_class, berth_type, fare_inr, version
                        FROM seats
                        WHERE train_no = ? AND coach_class = ? AND berth_type = ? AND status = 'AVAILABLE'
                        LIMIT ?;
                        """,
                        (train_no, coach_class, berth_pref, quantity),
                    ).fetchall()
                else:
                    rows = []

                if len(rows) < quantity:
                    rows = cur.execute(
                        """
                        SELECT seat_id, train_no, coach_class, berth_type, fare_inr, version
                        FROM seats
                        WHERE train_no = ? AND coach_class = ? AND status = 'AVAILABLE'
                        LIMIT ?;
                        """,
                        (train_no, coach_class, quantity),
                    ).fetchall()

                if len(rows) < quantity:
                    cur.execute("ROLLBACK;")
                    return {
                        "status": "FAILED",
                        "pnr": None,
                        "seat_id": None,
                        "train_no": train_no,
                        "coach_class": coach_class,
                        "fare_inr": 0.0,
                        "message": f"Only {len(rows)} seats available in {train_no} {coach_class}; cannot book {quantity} together.",
                    }

                pnr = f"PNR{uuid.uuid4().hex[:7].upper()}"
                seat_ids = []
                total_fare = 0.0
                for idx, r in enumerate(rows):
                    cur.execute(
                        """
                        UPDATE seats
                        SET status = 'HELD', held_pnr = ?, hold_expires_at = ?, version = version + 1
                        WHERE seat_id = ? AND status = 'AVAILABLE' AND version = ?;
                        """,
                        (pnr, now + HOLD_TTL_SECONDS, r["seat_id"], r["version"]),
                    )
                    if cur.rowcount != 1:
                        cur.execute("ROLLBACK;")
                        return {"status": "FAILED", "message": "Group booking concurrency conflict; please retry."}
                    seat_ids.append(r["seat_id"])
                    total_fare += float(r["fare_inr"])

                # Record booking row for group PNR with all seat IDs
                joined_seats = ", ".join(seat_ids)
                cur.execute(
                    """
                    INSERT INTO bookings
                    (pnr, user_token, train_no, coach_class, seat_id, status, wl_position, agent_reasoning, created_at)
                    VALUES (?, ?, ?, ?, ?, 'HELD', NULL, ?, ?);
                    """,
                    (pnr, user_token, train_no, coach_class, joined_seats, f"{agent_reasoning} | GROUP({joined_seats})", now),
                )
                cur.execute("COMMIT;")
                return {
                    "status": "HELD",
                    "pnr": pnr,
                    "seat_id": joined_seats,
                    "train_no": train_no,
                    "coach_class": coach_class,
                    "fare_inr": total_fare,
                    "message": f"120s Group HELD lock on {quantity} seats: {joined_seats} (Total ₹{total_fare:,.0f})",
                }
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    async def confirm_hold(self, pnr: str) -> Dict:
        """Commit a HELD booking to CONFIRMED on PAYMENT_SUCCESS."""
        row = self.conn.execute("SELECT train_no, seat_id, status FROM bookings WHERE pnr = ?;", (pnr,)).fetchone()
        if not row:
            return {"ok": False, "message": f"PNR {pnr} not found."}
        lock = get_train_lock(row["train_no"])
        async with lock:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                booking = cur.execute(
                    "SELECT pnr, train_no, seat_id, status FROM bookings WHERE pnr = ?;",
                    (pnr,),
                ).fetchone()
                if not booking or booking["status"] != "HELD":
                    cur.execute("ROLLBACK;")
                    return {"ok": False, "message": f"PNR {pnr} is not in HELD state."}

                cur.execute(
                    """
                    UPDATE seats
                    SET status = 'CONFIRMED', hold_expires_at = NULL, version = version + 1
                    WHERE status = 'HELD' AND held_pnr = ?;
                    """,
                    (pnr,),
                )
                if cur.rowcount < 1:
                    cur.execute("ROLLBACK;")
                    return {"ok": False, "message": "Seat hold expired or lost."}

                cur.execute("UPDATE bookings SET status = 'CONFIRMED' WHERE pnr = ?;", (pnr,))
                cur.execute("COMMIT;")
                return {"ok": True, "pnr": pnr, "seat_id": booking["seat_id"], "message": f"Confirmed {pnr} on {booking['seat_id']}"}
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    async def release_hold_and_promote(self, pnr: str, reason: str = "PAYMENT_TIMEOUT") -> Dict:
        """Autonomous Recovery: release HELD seat on PAYMENT_TIMEOUT and promote WL-1."""
        row = self.conn.execute("SELECT train_no, seat_id, status FROM bookings WHERE pnr = ?;", (pnr,)).fetchone()
        if not row:
            return {"ok": False, "message": f"PNR {pnr} not found."}
        lock = get_train_lock(row["train_no"])
        async with lock:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                booking = cur.execute(
                    "SELECT pnr, train_no, seat_id, status FROM bookings WHERE pnr = ?;",
                    (pnr,),
                ).fetchone()
                if not booking or booking["status"] != "HELD":
                    cur.execute("ROLLBACK;")
                    return {"ok": False, "message": f"PNR {pnr} is not HELD."}

                held_rows = cur.execute(
                    "SELECT seat_id FROM seats WHERE held_pnr = ? AND status = 'HELD';",
                    (pnr,),
                ).fetchall()
                seat_ids = [r["seat_id"] for r in held_rows] or ([booking["seat_id"]] if booking["seat_id"] else [])

                cur.execute(
                    """
                    UPDATE seats
                    SET status = 'AVAILABLE', held_pnr = NULL, hold_expires_at = NULL, version = version + 1
                    WHERE held_pnr = ? AND status = 'HELD';
                    """,
                    (pnr,),
                )
                cur.execute("UPDATE bookings SET status = 'FAILED', seat_id = NULL WHERE pnr = ?;", (pnr,))

                promoted_list = []
                for sid in seat_ids:
                    p = self._promote_waitlist_in_tx(cur, booking["train_no"], sid)
                    if p:
                        promoted_list.append(p)
                promoted = promoted_list[0] if promoted_list else None
                released_str = ", ".join(seat_ids)

                cur.execute(
                    "INSERT INTO audit_logs (event_type, message, details, created_at) VALUES (?, ?, ?, ?);",
                    ("RECOVERY_TIMEOUT", f"{reason} on {pnr}; released {released_str}", f"promoted_count={len(promoted_list)}", time.time()),
                )
                cur.execute("COMMIT;")
                return {"ok": True, "released_seat": released_str, "promoted": promoted, "promoted_all": promoted_list}
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    async def cancel_and_promote(self, pnr: str) -> Dict:
        """Cancel a CONFIRMED booking and auto-promote next waitlisted passenger."""
        row = self.conn.execute("SELECT train_no, seat_id, status FROM bookings WHERE pnr = ?;", (pnr,)).fetchone()
        if not row:
            return {"ok": False, "message": f"PNR {pnr} not found."}
        lock = get_train_lock(row["train_no"])
        async with lock:
            cur = self.conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                booking = cur.execute(
                    "SELECT pnr, train_no, seat_id, status FROM bookings WHERE pnr = ?;",
                    (pnr,),
                ).fetchone()
                if not booking or booking["status"] != "CONFIRMED":
                    cur.execute("ROLLBACK;")
                    return {"ok": False, "message": f"PNR {pnr} is not CONFIRMED."}

                conf_rows = cur.execute(
                    "SELECT seat_id FROM seats WHERE held_pnr = ? AND status = 'CONFIRMED';",
                    (pnr,),
                ).fetchall()
                seat_ids = [r["seat_id"] for r in conf_rows] or ([booking["seat_id"]] if booking["seat_id"] else [])

                cur.execute(
                    """
                    UPDATE seats
                    SET status = 'AVAILABLE', held_pnr = NULL, hold_expires_at = NULL, version = version + 1
                    WHERE held_pnr = ? AND status = 'CONFIRMED';
                    """,
                    (pnr,),
                )
                cur.execute("UPDATE bookings SET status = 'CANCELLED', seat_id = NULL WHERE pnr = ?;", (pnr,))

                promoted_list = []
                for sid in seat_ids:
                    p = self._promote_waitlist_in_tx(cur, booking["train_no"], sid)
                    if p:
                        promoted_list.append(p)
                promoted = promoted_list[0] if promoted_list else None
                released_str = ", ".join(seat_ids)

                cur.execute(
                    "INSERT INTO audit_logs (event_type, message, details, created_at) VALUES (?, ?, ?, ?);",
                    ("USER_CANCEL", f"Cancelled {pnr}; freed {released_str}", f"promoted_count={len(promoted_list)}", time.time()),
                )
                cur.execute("COMMIT;")
                return {"ok": True, "pnr": pnr, "released_seat": released_str, "promoted": promoted, "promoted_all": promoted_list}
            except Exception:
                cur.execute("ROLLBACK;")
                raise

    def get_trains_overview(self) -> List[Dict]:
        cur = self.conn.cursor()
        rows = cur.execute(
            """
            SELECT train_no, train_name, origin, destination, coach_class,
                   MIN(fare_inr) AS fare_inr,
                   COUNT(*) AS total_seats,
                   SUM(CASE WHEN status = 'AVAILABLE' THEN 1 ELSE 0 END) AS available_seats,
                   SUM(CASE WHEN status = 'HELD' THEN 1 ELSE 0 END) AS held_seats,
                   SUM(CASE WHEN status = 'CONFIRMED' THEN 1 ELSE 0 END) AS confirmed_seats
            FROM seats
            GROUP BY train_no, coach_class
            ORDER BY train_no, coach_class DESC;
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_invariants(self) -> Dict:
        cur = self.conn.cursor()
        dups = cur.execute(
            """
            SELECT seat_id, COUNT(*) AS cnt
            FROM bookings
            WHERE status IN ('HELD', 'CONFIRMED') AND seat_id IS NOT NULL
            GROUP BY seat_id
            HAVING cnt > 1;
            """
        ).fetchall()
        total_seats = cur.execute("SELECT COUNT(*) AS c FROM seats;").fetchone()["c"]
        avail = cur.execute("SELECT COUNT(*) AS c FROM seats WHERE status = 'AVAILABLE';").fetchone()["c"]
        held = cur.execute("SELECT COUNT(*) AS c FROM seats WHERE status = 'HELD';").fetchone()["c"]
        conf = cur.execute("SELECT COUNT(*) AS c FROM seats WHERE status = 'CONFIRMED';").fetchone()["c"]
        wl = cur.execute("SELECT COUNT(*) AS c FROM bookings WHERE status = 'WAITLISTED';").fetchone()["c"]
        return {
            "double_booking_count": len(dups),
            "zero_double_booking": len(dups) == 0,
            "total_seats": total_seats,
            "available_seats": avail,
            "held_seats": held,
            "confirmed_seats": conf,
            "waitlisted_count": wl,
            "seat_conservation": (avail + held + conf) == total_seats,
        }
