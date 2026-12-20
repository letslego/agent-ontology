"""Run compiled SQL with a read-only connection, a timeout and a row limit.

This sample targets SQLite so it runs anywhere. For a warehouse, keep the three
guarantees and swap the connection:
    read-only   a database role with SELECT only
    timeout     a statement timeout set on the session
    row limit   LIMIT in the compiled SQL plus a capped fetch
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .compiler import Compiled
from .errors import OntologyError


class SqliteExecutor:
    def __init__(self, db_path: str | Path, timeout_seconds: float = 10.0):
        self.db_path = str(db_path)
        self.timeout_seconds = timeout_seconds

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

    def run(self, compiled: Compiled) -> dict:
        conn = self.connect()
        deadline = time.monotonic() + self.timeout_seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        try:
            cursor = conn.execute(compiled.sql, compiled.params)
            rows = cursor.fetchall()
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise OntologyError("timeout", f"The query ran longer than {self.timeout_seconds:.0f}s. "
                                               "Add a filter or a smaller limit.") from exc
            raise OntologyError("execution_failed", f"The database rejected the query: {exc}") from exc
        finally:
            conn.close()

        out = []
        for row in rows:
            record = dict(zip(compiled.columns, row))
            for column, decoder in compiled.decoders.items():
                record[column] = decoder.get(record[column], record[column])
            out.append(record)
        limit = compiled.policy_applied.get("limit")
        return {
            "columns": compiled.columns,
            "rows": out,
            "row_count": len(out),
            "truncated": limit is not None and len(out) >= limit,
        }
