"""Read table metadata and diff it against the previous run.

This sample reads SQLite's catalog. For a warehouse, replace `take_snapshot`
with SQLAlchemy's `inspect()` (as the LinkML article does) or with change events
from a catalog such as OpenMetadata or DataHub. The snapshot shape stays the same.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def take_snapshot(db_path: str | Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    snap = {}
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    for table in tables:
        columns, pk = {}, []
        for _cid, name, ctype, notnull, _default, is_pk in conn.execute(f'PRAGMA table_info("{table}")'):
            columns[name] = {"type": (ctype or "TEXT").upper(), "nullable": not notnull and not is_pk}
            if is_pk:
                pk.append(name)
        fks = [{"column": r[3], "references": f"{r[2]}.{r[4]}"}
               for r in conn.execute(f'PRAGMA foreign_key_list("{table}")')]
        snap[table] = {"columns": columns, "primary_key": pk, "foreign_keys": fks}
    conn.close()
    return snap


def diff_snapshots(old: dict, new: dict) -> dict:
    diff = {"added_tables": sorted(set(new) - set(old)),
            "dropped_tables": sorted(set(old) - set(new)),
            "added_columns": [], "dropped_columns": [], "changed_columns": []}
    for table in sorted(set(old) & set(new)):
        before, after = old[table]["columns"], new[table]["columns"]
        diff["added_columns"] += [f"{table}.{c}" for c in sorted(set(after) - set(before))]
        diff["dropped_columns"] += [f"{table}.{c}" for c in sorted(set(before) - set(after))]
        diff["changed_columns"] += [f"{table}.{c}" for c in sorted(set(before) & set(after))
                                    if before[c] != after[c]]
    return diff


def load(path: str | Path) -> dict:
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else {}


def save(snapshot: dict, path: str | Path) -> None:
    Path(path).write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n")
