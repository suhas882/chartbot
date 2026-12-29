"""
Demo ticket holds. No payment is taken and nothing is booked with a real seller.
Stored apart from events.db so the chatbot's event database stays read-only.
"""

import sqlite3
import time
from contextlib import closing
from typing import Any, Dict, List

from app.config import DATA_DIR
from app.core.db_security import DatabaseSecurityEngine
from app.core.event_db import DB_PATH, today_in_india

RESERVATIONS_DB = DATA_DIR / "reservations.db"
HOLD_SECONDS = 30 * 60
MAX_QUANTITY = 10

TIERS_SQL = """
SELECT t.ticket_id AS tier_id, t.tier_name, t.price, t.currency, t.perks, a.tickets_available,
       e.name AS event_name, e.category, s.event_id, s.schedule_id, s.event_date, s.start_time,
       l.venue_name, l.city, l.state
FROM tickets t
JOIN availability a ON t.ticket_id = a.ticket_id
JOIN event_schedules s ON t.schedule_id = s.schedule_id
JOIN events e ON s.event_id = e.event_id
JOIN event_locations l ON s.location_id = l.location_id
ORDER BY s.event_date, t.price
LIMIT 500
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(RESERVATIONS_DB, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS holds (
            hold_id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            tier_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            summary TEXT NOT NULL,
            total REAL NOT NULL,
            expires_at REAL NOT NULL
        )"""
    )
    return conn


def _held(conn: sqlite3.Connection) -> Dict[int, int]:
    rows = conn.execute(
        "SELECT tier_id, SUM(quantity) AS held FROM holds WHERE expires_at > ? GROUP BY tier_id", (time.time(),)
    )
    return {row["tier_id"]: row["held"] for row in rows}


def _tiers(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    held = _held(conn)
    rows = DatabaseSecurityEngine.execute_safe_query(DB_PATH, TIERS_SQL)["data"]
    for row in rows:
        row["tickets_available"] = max(0, row["tickets_available"] - held.get(row["tier_id"], 0))
        row["ended"] = row["event_date"] < today_in_india()
    return rows


def apply_holds(rows: List[Dict[str, Any]], id_key: str, status_key: str) -> None:
    """Take active demo holds off ticket rows read straight from the event database."""
    with closing(_connect()) as conn:
        held = _held(conn)
    for row in rows:
        if held.get(row[id_key]):
            row["tickets_available"] = max(0, row["tickets_available"] - held[row[id_key]])
            if row["tickets_available"] == 0:
                row[status_key] = "SOLD_OUT"


def list_tiers() -> List[Dict[str, Any]]:
    """Every ticket tier, with active demo holds already taken off the availability."""
    with closing(_connect()) as conn:
        return _tiers(conn)


def _check(tiers: List[Dict[str, Any]], tier_id: int, quantity: int) -> Dict[str, Any]:
    tier = next((t for t in tiers if t["tier_id"] == tier_id), None)
    if tier is None:
        raise ValueError("That ticket type does not exist.")
    if not 1 <= quantity <= MAX_QUANTITY:
        raise ValueError(f"You can reserve between 1 and {MAX_QUANTITY} tickets at a time.")
    if tier["ended"]:
        raise ValueError(f"{tier['event_name']} has already ended.")
    if tier["tickets_available"] < quantity:
        raise ValueError(f"Only {tier['tickets_available']} {tier['tier_name']} tickets are left.")
    return tier


def quote(tier_id: int, quantity: int) -> Dict[str, Any]:
    """Check a reservation is possible and price it, without holding anything."""
    tier = _check(list_tiers(), tier_id, quantity)
    total = tier["price"] * quantity
    return {
        "tier_id": tier_id,
        "quantity": quantity,
        "total": total,
        "summary": (
            f"{quantity} × {tier['tier_name']} for {tier['event_name']}, "
            f"{tier['city']}, {tier['event_date']} (₹{total:,.0f} total)"
        ),
    }


def create_hold(conversation_id: str, tier_id: int, quantity: int) -> Dict[str, Any]:
    """Hold tickets for 30 minutes. Availability is re-checked under a write lock."""
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tier = _check(_tiers(conn), tier_id, quantity)
            total = tier["price"] * quantity
            summary = f"{quantity} × {tier['tier_name']} for {tier['event_name']}, {tier['city']}, {tier['event_date']}"
            cursor = conn.execute(
                "INSERT INTO holds (conversation_id, tier_id, quantity, summary, total, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, tier_id, quantity, summary, total, time.time() + HOLD_SECONDS),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"reference": f"DEMO-{cursor.lastrowid:04d}", "summary": summary, "total": total}


def cancel_hold(conversation_id: str, hold_id: int) -> Dict[str, Any]:
    """Release a hold made in the same conversation."""
    hold = next((h for h in list_holds(conversation_id) if h["hold_id"] == hold_id), None)
    if hold is None:
        raise ValueError("That reservation was not found or has expired.")
    with closing(_connect()) as conn:
        conn.execute("DELETE FROM holds WHERE hold_id = ? AND conversation_id = ?", (hold_id, conversation_id))
    return hold


def list_holds(conversation_id: str) -> List[Dict[str, Any]]:
    """Active demo holds made in this conversation only."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM holds WHERE conversation_id = ? AND expires_at > ? ORDER BY hold_id",
            (conversation_id, time.time()),
        ).fetchall()
    return [
        {
            "hold_id": r["hold_id"],
            "reference": f"DEMO-{r['hold_id']:04d}",
            "summary": r["summary"],
            "total": r["total"],
            "minutes_left": max(1, int((r["expires_at"] - time.time()) // 60)),
        }
        for r in rows
    ]
