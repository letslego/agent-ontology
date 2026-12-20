"""Operational state: the audit log, the gap queue, action runs and approvals.

One small SQLite file in this sample. In production this is four tables in the
Postgres you already run. None of it is ontology content; that lives in git.
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, caller TEXT NOT NULL, role TEXT NOT NULL,
    tool TEXT NOT NULL, request TEXT NOT NULL, outcome TEXT NOT NULL,
    sql TEXT, row_count INTEGER, ontology_version TEXT
);
CREATE TABLE IF NOT EXISTS gap (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, source TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', reports INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS gap_open ON gap (kind, target) WHERE status = 'open';
CREATE TABLE IF NOT EXISTS action_run (
    idempotency_key TEXT PRIMARY KEY, action TEXT NOT NULL, caller TEXT NOT NULL,
    params TEXT NOT NULL, status TEXT NOT NULL, result TEXT, approval_id INTEGER, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approval (
    id INTEGER PRIMARY KEY, action TEXT NOT NULL, params TEXT NOT NULL, requested_by TEXT NOT NULL,
    requester_role TEXT NOT NULL, requester_attrs TEXT NOT NULL, idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', decided_by TEXT, at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Tool servers call from worker threads, so the connection is shared under a lock.
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.RLock()
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # -- audit ------------------------------------------------------------------

    def audit(self, caller: str, role: str, tool: str, request: Any, outcome: str,
              sql: str | None = None, row_count: int | None = None, version: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit (at, caller, role, tool, request, outcome, sql, row_count, ontology_version) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (_now(), caller, role, tool, json.dumps(request, default=str), outcome, sql, row_count, version),
        )
        self.conn.commit()

    def audit_rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM audit ORDER BY id")]

    # -- gap queue --------------------------------------------------------------

    def add_gap(self, kind: str, target: str, source: str, payload: dict) -> bool:
        """Insert a gap. Returns False when the same gap is already open."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO gap (kind, target, source, payload, created_at) VALUES (?,?,?,?,?)",
            (kind, target, source, json.dumps(payload, default=str), _now()),
        )
        if cur.rowcount == 0 and source == "user_report":
            self.conn.execute(
                "UPDATE gap SET reports = reports + 1 WHERE kind = ? AND target = ? AND status = 'open'",
                (kind, target),
            )
        self.conn.commit()
        return cur.rowcount == 1

    def open_gaps(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM gap WHERE status = 'open' ORDER BY id")
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def close_gap(self, gap_id: int, status: str) -> None:
        self.conn.execute("UPDATE gap SET status = ? WHERE id = ?", (status, gap_id))
        self.conn.commit()

    def ranked_gaps(self, coverage: dict[str, float] | None = None, limit: int = 50) -> list[dict]:
        """Rank open gaps by demand: asks * (1 - coverage) + 10 * wrong answers.

        `asks` counts audited calls in which the gap's target was named. Wrong
        answers are user reports. New tables nobody has asked about rank last.
        """
        coverage = coverage or {}
        requests = [r["request"].lower() for r in self.conn.execute("SELECT request FROM audit")]
        ranked = []
        for gap in self.open_gaps():
            needle = gap["target"].split(".")[0].split("->")[0].lower()
            asks = sum(1 for text in requests if needle and needle in text)
            wrong = gap["reports"] + (1 if gap["source"] == "user_report" else 0)
            gap["priority"] = asks * (1 - coverage.get(gap["target"], 0.0)) + 10 * wrong
            ranked.append(gap)
        ranked.sort(key=lambda g: (-g["priority"], g["id"]))
        return ranked[:limit]

    # -- action runs and approvals ----------------------------------------------

    def get_run(self, key: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM action_run WHERE idempotency_key = ?", (key,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["params"] = json.loads(out["params"])
        out["result"] = json.loads(out["result"]) if out["result"] else None
        return out

    def save_run(self, key: str, action: str, caller: str, params: dict, status: str,
                 result: dict | None = None, approval_id: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO action_run (idempotency_key, action, caller, params, status, result, approval_id, at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(idempotency_key) DO UPDATE SET "
            "status = excluded.status, result = excluded.result",
            (key, action, caller, json.dumps(params), status,
             json.dumps(result, default=str) if result is not None else None, approval_id, _now()),
        )
        self.conn.commit()

    def add_approval(self, action: str, params: dict, requested_by: str, role: str,
                     attrs: dict, key: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO approval (action, params, requested_by, requester_role, requester_attrs, "
            "idempotency_key, at) VALUES (?,?,?,?,?,?,?)",
            (action, json.dumps(params), requested_by, role, json.dumps(attrs), key, _now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_approval(self, approval_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM approval WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["params"] = json.loads(out["params"])
        out["requester_attrs"] = json.loads(out["requester_attrs"])
        return out

    def decide_approval(self, approval_id: int, status: str, decided_by: str) -> None:
        self.conn.execute("UPDATE approval SET status = ?, decided_by = ? WHERE id = ?",
                          (status, decided_by, approval_id))
        self.conn.commit()


def _locked(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


for _name, _method in list(vars(Store).items()):
    if callable(_method) and not _name.startswith("_"):
        setattr(Store, _name, _locked(_method))
