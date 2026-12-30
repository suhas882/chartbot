"""
Demo checkout: chosen seats are held for 30 minutes while the visitor is on the payment page.
No money is taken, and no card or bank details are ever asked for or stored.
"""

import json
import sqlite3
import time
from contextlib import closing
from typing import Any, Dict, List, Optional, Set
from uuid import uuid4

from app.core import reservations
from app.core.db_security import DatabaseSecurityEngine
from app.core.event_db import DB_PATH

PAID_SECONDS = 24 * 60 * 60  # demo bookings are released after a day, so the demo never sells out for good


def _connect() -> sqlite3.Connection:
    conn = reservations._connect()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            details TEXT NOT NULL,
            method TEXT NOT NULL DEFAULT '',
            expires_at REAL NOT NULL
        )"""
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS order_seats (token TEXT NOT NULL, schedule_id INTEGER NOT NULL, seat_code TEXT NOT NULL)"
    )
    return conn


def _holder(token: str) -> str:
    """Name used in the shared holds table, so chat reservations and orders count against the same tickets."""
    return f"order:{token}"


def _taken(conn: sqlite3.Connection, schedule_id: int) -> Set[str]:
    rows = conn.execute(
        "SELECT s.seat_code FROM order_seats s JOIN orders o ON o.token = s.token WHERE s.schedule_id = ? AND o.expires_at > ?",
        (schedule_id, time.time()),
    )
    return {row["seat_code"] for row in rows}


def taken_seats(schedule_id: int) -> Set[str]:
    with closing(_connect()) as conn:
        return _taken(conn, schedule_id)


def _seats(schedule_id: int) -> List[Dict[str, Any]]:
    return DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        f"""SELECT seat_code, section, row_num, seat_number, tier_name, is_accessible
            FROM seats WHERE schedule_id = {int(schedule_id)}
            ORDER BY section, row_num, seat_number LIMIT 1000""",
    ).get("data", [])


def seat_codes(schedule_id: int, tier_name: str) -> Set[str]:
    return {s["seat_code"] for s in _seats(schedule_id) if s["tier_name"] == tier_name}


def _release(conn: sqlite3.Connection, token: str) -> None:
    """Drop an unpaid order. Paid orders are left alone."""
    if conn.execute("SELECT 1 FROM orders WHERE token = ? AND method = ''", (token,)).fetchone():
        conn.execute("DELETE FROM holds WHERE conversation_id = ?", (_holder(token),))
        conn.execute("DELETE FROM order_seats WHERE token = ?", (token,))
        conn.execute("DELETE FROM orders WHERE token = ?", (token,))


def create_order(schedule_id: int, items: List[Dict[str, Any]], replaces: str = "", owner: str = "") -> Dict[str, Any]:
    """Hold the chosen seats together, or none of them. Prices always come from the event database."""
    if not items or len({item["tier_id"] for item in items}) != len(items):
        raise ValueError("Choose at least one seat, with each ticket type listed once.")
    if sum(item["quantity"] for item in items) > reservations.MAX_QUANTITY:
        raise ValueError(f"You can book up to {reservations.MAX_QUANTITY} tickets at a time.")
    token = str(uuid4())
    expires_at = time.time() + reservations.HOLD_SECONDS
    seats = _seats(schedule_id)
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if replaces:
                _release(conn, replaces)
            if owner:
                for row in conn.execute("SELECT token FROM orders WHERE owner = ? AND method = ''", (owner,)).fetchall():
                    _release(conn, row["token"])
            tiers, taken, lines = reservations._tiers(conn), _taken(conn, schedule_id), []
            for item in items:
                tier = reservations._check(tiers, item["tier_id"], item["quantity"])
                if tier["schedule_id"] != schedule_id:
                    raise ValueError("Those tickets are for a different event.")
                codes = item.get("seats") or []
                numbered = {s["seat_code"] for s in seats if s["tier_name"] == tier["tier_name"]}
                if numbered and (len(set(codes)) != item["quantity"] or len(codes) != item["quantity"]):
                    raise ValueError(f"Choose one seat for each {tier['tier_name']} ticket.")
                if not set(codes) <= numbered:
                    raise ValueError(f"Those seats are not {tier['tier_name']} seats.")
                gone = sorted(set(codes) & taken)
                if gone:
                    raise ValueError(f"Just taken: {', '.join(gone)}. Please choose other seats.")
                lines.append({"ticket": tier["tier_name"], "quantity": item["quantity"], "seats": codes,
                              "price_each": tier["price"], "total": tier["price"] * item["quantity"]})
                conn.execute(
                    "INSERT INTO holds (conversation_id, tier_id, quantity, summary, total, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (_holder(token), tier["tier_id"], item["quantity"], tier["tier_name"], lines[-1]["total"], expires_at),
                )
                conn.executemany("INSERT INTO order_seats VALUES (?, ?, ?)", [(token, schedule_id, code) for code in codes])
            details = {
                "event": tier["event_name"], "event_id": tier["event_id"], "schedule_id": schedule_id,
                "venue": tier["venue_name"], "city": tier["city"], "date": tier["event_date"], "time": tier["start_time"],
                "lines": lines, "total": sum(line["total"] for line in lines),
            }
            conn.execute("INSERT INTO orders (token, owner, details, expires_at) VALUES (?, ?, ?, ?)",
                         (token, owner, json.dumps(details), expires_at))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_order(token)


def get_order(token: str) -> Optional[Dict[str, Any]]:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM orders WHERE token = ?", (token,)).fetchone()
    if row is None:
        return None
    left = row["expires_at"] - time.time()
    status = "paid" if row["method"] else "pending" if left > 0 else "expired"
    return {
        **json.loads(row["details"]), "token": token, "status": status, "method": row["method"],
        "reference": f"DEMO-BK-{row['order_id']:04d}" if status == "paid" else "",
        "seconds_left": max(0, int(left)) if status == "pending" else 0,
    }


def pay_order(token: str, method: str) -> Optional[Dict[str, Any]]:
    """Mark an order as paid, for the demo. Paying twice changes nothing."""
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        paid = conn.execute(
            "UPDATE orders SET method = ?, expires_at = ? WHERE token = ? AND method = '' AND expires_at > ?",
            (method, now + PAID_SECONDS, token, now),
        ).rowcount
        if paid:
            conn.execute("UPDATE holds SET expires_at = ? WHERE conversation_id = ?", (now + PAID_SECONDS, _holder(token)))
        conn.execute("COMMIT")
    return get_order(token)


def release_order(token: str) -> None:
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _release(conn, token)
        conn.execute("COMMIT")


def _pick(free: List[Dict[str, Any]], every: List[Dict[str, Any]], quantity: int, accessible: bool) -> List[Dict[str, Any]]:
    """Neighbouring seats nearest the front and the middle of their row. Accessible seats are kept for those who ask."""
    rows: Dict[Any, List[Dict[str, Any]]] = {}
    for seat in free:
        rows.setdefault((seat["row_num"], seat["section"]), []).append(seat)
    choices = []
    for (row, section), seats in rows.items():
        seats.sort(key=lambda s: s["seat_number"])
        numbers = [s["seat_number"] for s in every if (s["row_num"], s["section"]) == (row, section)]
        middle = (min(numbers) + max(numbers)) / 2
        for start in range(len(seats) - quantity + 1):
            block = seats[start:start + quantity]
            if block[-1]["seat_number"] - block[0]["seat_number"] != quantity - 1:
                continue
            unsuitable = sum(bool(s["is_accessible"]) != accessible for s in block)
            distance = abs((block[0]["seat_number"] + block[-1]["seat_number"]) / 2 - middle)
            choices.append((unsuitable, row, distance, section, start, block))
    if choices:
        return min(choices, key=lambda c: c[:5])[5]
    ranked = sorted(free, key=lambda s: (bool(s["is_accessible"]) != accessible, s["row_num"], s["section"], s["seat_number"]))
    return ranked[:quantity] if len(ranked) >= quantity else []


def best_seats(tiers: List[Dict[str, Any]], quantity: int, budget: Optional[float] = None,
               accessible: bool = False) -> Dict[str, Any]:
    """Choose the top ticket type that has room and fits the budget, then the best seats in it."""
    if not 1 <= quantity <= reservations.MAX_QUANTITY:
        raise ValueError(f"You can book between 1 and {reservations.MAX_QUANTITY} tickets at a time.")
    if all(t["ended"] for t in tiers):
        raise ValueError(f"{tiers[0]['event_name']} has already ended.")
    if len({t["schedule_id"] for t in tiers}) > 1:
        raise ValueError("Which one? " + " or ".join(sorted({f"{t['event_name']} in {t['city']}" for t in tiers})) + ".")
    open_tiers = [t for t in tiers if t["tickets_available"] >= quantity]
    affordable = [t for t in open_tiers if budget is None or t["price"] * quantity <= budget]
    if open_tiers and not affordable:
        cheapest = min(t["price"] for t in open_tiers) * quantity
        raise ValueError(f"Nothing fits ₹{budget:,.0f} for {quantity}. The lowest total is ₹{cheapest:,.0f}.")
    every, taken = _seats(tiers[0]["schedule_id"]), taken_seats(tiers[0]["schedule_id"])
    for tier in sorted(affordable, key=lambda t: -t["price"]):
        in_tier = [s for s in every if s["tier_name"] == tier["tier_name"]]
        if not in_tier and len(tiers) == 1:  # a ticket without numbered seats, such as a livestream pass
            return {"tier_id": tier["tier_id"], "quantity": quantity, "seats": []}
        chosen = _pick([s for s in in_tier if s["seat_code"] not in taken], in_tier, quantity, accessible)
        if chosen:
            return {"tier_id": tier["tier_id"], "quantity": quantity, "seats": [s["seat_code"] for s in chosen]}
    if len(tiers) == 1:
        raise ValueError(f"Only {tiers[0]['tickets_available']} {tiers[0]['tier_name']} tickets are left, or not enough free seats.")
    raise ValueError(f"There aren't {quantity} free seats of one type left for {tiers[0]['event_name']}.")


def recommend(tiers: List[Dict[str, Any]], quantity: int, accessible: bool = False) -> List[Dict[str, Any]]:
    """The seats booking would pick in each ticket type of each session, top type first. Nothing is held."""
    picks = []
    for tier in sorted(tiers, key=lambda t: (t["event_date"], -t["price"])):
        if tier["ended"] or tier["tickets_available"] < quantity:
            continue
        in_tier = [s for s in _seats(tier["schedule_id"]) if s["tier_name"] == tier["tier_name"]]
        taken = taken_seats(tier["schedule_id"])
        chosen = _pick([s for s in in_tier if s["seat_code"] not in taken], in_tier, quantity, accessible)
        if chosen:
            picks.append({"event": tier["event_name"], "city": tier["city"], "ticket": tier["tier_name"],
                          "seats": [s["seat_code"] for s in chosen], "price_each": tier["price"],
                          "total": tier["price"] * quantity})
    return picks
