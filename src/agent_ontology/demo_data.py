"""A small, deterministic sales database and stand-in source-system connectors.

The database has three tables. The shipped ontology covers two of them
(customers, orders). The third (refunds) is left unmodelled on purpose, so the
maintenance pipeline has something to find.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

DEMO_TODAY = date(2026, 12, 20)

_CUSTOMERS = [
    (1, "Northwind Traders", "ops@northwind.example", "enterprise", "NA"),
    (2, "Blue Yonder Air", "buy@blueyonder.example", "enterprise", "EU"),
    (3, "Contoso Bakery", "hello@contoso.example", "smb", "EU"),
    (4, "Fabrikam Robotics", "ap@fabrikam.example", "midmarket", "APAC"),
    (5, "Tailspin Toys", "orders@tailspin.example", "smb", "NA"),
    (6, "Wingtip Cycles", "team@wingtip.example", "midmarket", "EU"),
    (7, "Lucerne Publishing", "desk@lucerne.example", "smb", "APAC"),
    (8, "Adatum Health", "procure@adatum.example", "enterprise", "NA"),
    (9, "Proseware Studio", "studio@proseware.example", "smb", "EU"),
    (10, "Litware Labs", "labs@litware.example", "midmarket", "APAC"),
]


def seed(path: str | Path) -> Path:
    """Create the demo database at `path`, replacing any existing file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE customers (
            customer_id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL,
            segment TEXT NOT NULL, region TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, region TEXT NOT NULL,
            amount_cents INTEGER NOT NULL, refund_cents INTEGER NOT NULL DEFAULT 0,
            status INTEGER NOT NULL, order_date TEXT NOT NULL, note TEXT);
        CREATE TABLE refunds (
            refund_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL, amount_cents INTEGER NOT NULL,
            reason TEXT, created_at TEXT NOT NULL);
    """)
    regions = {}
    for cid, name, email, segment, region in _CUSTOMERS:
        regions[cid] = region
        created = DEMO_TODAY - timedelta(days=400 + cid * 11)
        conn.execute("INSERT INTO customers VALUES (?,?,?,?,?,?)",
                     (cid, name, email, segment, region, created.isoformat()))
    refund_id = 0
    for i in range(1, 61):
        cid = (i * 7) % 10 + 1
        amount = 1500 + ((i * 37) % 50) * 400
        status = 3 if i % 9 == 0 else (2 if i % 2 == 0 else 1)
        placed = DEMO_TODAY - timedelta(days=i * 3)
        conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,NULL)",
                     (i, cid, regions[cid], amount, amount if status == 3 else 0, status, placed.isoformat()))
        if status == 3:
            refund_id += 1
            conn.execute("INSERT INTO refunds VALUES (?,?,?,?,?)",
                         (refund_id, i, amount, "customer request", (placed + timedelta(days=5)).isoformat()))
    conn.commit()
    conn.close()
    return path


def connectors(db_path: str | Path) -> dict:
    """Stand-ins for the systems of record.

    In production each of these is an HTTP call to the owning system (billing,
    order management). Here they write to the demo database so the effect of an
    action is visible in the next query.
    """
    def _write(sql: str, args: tuple) -> None:
        conn = sqlite3.connect(db_path)
        conn.execute(sql, args)
        conn.commit()
        conn.close()

    def add_note(params: dict) -> dict:
        _write("UPDATE orders SET note = ? WHERE order_id = ?", (params["note"], params["order_id"]))
        return {"order_id": params["order_id"], "note_saved": True}

    def refund(params: dict) -> dict:
        conn = sqlite3.connect(db_path)
        amount = conn.execute("SELECT amount_cents FROM orders WHERE order_id = ?",
                              (params["order_id"],)).fetchone()[0]
        conn.execute("UPDATE orders SET status = 3, refund_cents = amount_cents WHERE order_id = ?",
                     (params["order_id"],))
        conn.execute("INSERT INTO refunds (order_id, amount_cents, reason, created_at) VALUES (?,?,?,?)",
                     (params["order_id"], amount, params["reason"], DEMO_TODAY.isoformat()))
        conn.commit()
        conn.close()
        return {"order_id": params["order_id"], "refunded_cents": amount}

    return {"orders.add_note": add_note, "billing.refund": refund}
