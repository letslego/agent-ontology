"""Run a proposed join on sampled data before anyone is asked to review it.

A join that is popular in query logs can still be wrong. Two cheap checks catch
most of those:
    match rate  what share of "many"-side rows find a partner
    fan-out     does any key on the "one" side appear more than once
The thresholds are starting points; tune them per domain.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIN_MATCH_RATE = 0.95


def test_join(db_path: str | Path, from_table: str, from_column: str, to_table: str,
              to_column: str, sample: int = 10_000, min_match_rate: float = MIN_MATCH_RATE) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    total, matched = conn.execute(
        f'''SELECT COUNT(*), SUM(r.k IS NOT NULL)
            FROM (SELECT "{from_column}" AS k FROM "{from_table}"
                  WHERE "{from_column}" IS NOT NULL LIMIT {int(sample)}) l
            LEFT JOIN (SELECT DISTINCT "{to_column}" AS k FROM "{to_table}") r ON r.k = l.k'''
    ).fetchone()
    duplicate_keys = conn.execute(
        f'''SELECT COUNT(*) FROM (SELECT "{to_column}" FROM "{to_table}"
            WHERE "{to_column}" IS NOT NULL GROUP BY "{to_column}" HAVING COUNT(*) > 1)'''
    ).fetchone()[0]
    conn.close()

    match_rate = round((matched or 0) / total, 3) if total else 0.0
    reasons = []
    if match_rate < min_match_rate:
        reasons.append(f"only {match_rate:.0%} of {from_table}.{from_column} values match "
                       f"{to_table}.{to_column} (need {min_match_rate:.0%})")
    if duplicate_keys:
        reasons.append(f"{duplicate_keys} value(s) of {to_table}.{to_column} repeat, so the join multiplies rows")
    return {"rows_sampled": total, "match_rate": match_rate, "duplicate_keys": duplicate_keys,
            "passed": not reasons, "reasons": reasons}


test_join.__test__ = False  # not a pytest test, despite the name
