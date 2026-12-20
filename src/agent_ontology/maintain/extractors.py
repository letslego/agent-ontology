"""Evidence gathered by plain code, before any model runs."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path

import sqlglot
from sqlglot import exp


# --- column profiles ------------------------------------------------------------


def profile_column(db_path: str | Path, table: str, column: str, safe: bool = False,
                   sample_limit: int = 5, row_limit: int = 10_000) -> dict:
    """Null rate, distinct count and a few sample values.

    Values are masked unless a steward has marked the column safe, so no
    unclassified value ever reaches a model.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    sub = f'(SELECT "{column}" AS v FROM "{table}" LIMIT {int(row_limit)})'
    total, nulls, distinct = conn.execute(
        f"SELECT COUNT(*), SUM(v IS NULL), COUNT(DISTINCT v) FROM {sub}").fetchone()
    values = [r[0] for r in conn.execute(
        f"SELECT DISTINCT v FROM {sub} WHERE v IS NOT NULL ORDER BY v LIMIT {int(sample_limit)}")]
    conn.close()
    return {
        "table": table, "column": column, "rows_sampled": total,
        "null_rate": round((nulls or 0) / total, 3) if total else 0.0,
        "distinct": distinct,
        "samples": values if safe else ["<masked>"] * len(values),
        "values": set(values) if safe else set(),
    }


# --- joins mined from query history ---------------------------------------------


def mine_joins(statements: list[str], dialect: str | None = None) -> list[dict]:
    """Find column pairs that people actually join on.

    Returns one entry per unordered pair of `table.column`, with how often it
    appeared and one example query. Popularity is evidence, not proof: every
    mined join is still run through `jointest.test_join`.
    """
    found: dict[tuple[str, str], dict] = defaultdict(lambda: {"count": 0, "example": None})
    for sql in statements:
        try:
            tree = sqlglot.parse_one(sql, read=dialect)
        except sqlglot.errors.ParseError:
            continue
        if tree is None:
            continue
        aliases = {t.alias_or_name: t.name for t in tree.find_all(exp.Table)}
        for join in tree.find_all(exp.Join):
            on = join.args.get("on")
            if on is None:
                continue
            for eq in on.find_all(exp.EQ):
                left, right = eq.left, eq.right
                if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                    continue
                if left.table not in aliases or right.table not in aliases:
                    continue
                a = f"{aliases[left.table]}.{left.name}"
                b = f"{aliases[right.table]}.{right.name}"
                if a.split(".")[0] == b.split(".")[0]:
                    continue
                key = tuple(sorted((a, b)))
                found[key]["count"] += 1
                found[key]["example"] = found[key]["example"] or " ".join(sql.split())
    return sorted(({"pair": list(k), **v} for k, v in found.items()),
                  key=lambda j: (-j["count"], j["pair"]))


def split_statements(text: str) -> list[str]:
    lines = [line for line in text.splitlines() if not line.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def orient_join(pair: list[str], snapshot: dict) -> dict | None:
    """Decide which side is the "many" side from primary keys.

    `orders.customer_id = customers.customer_id` becomes orders -> customers,
    many-to-one. When neither side is a primary key the direction is unknown and
    the join is left for a person.
    """
    (lt, lc), (rt, rc) = (p.split(".") for p in pair)
    if lt not in snapshot or rt not in snapshot:
        return None
    left_is_pk = snapshot[lt]["primary_key"] == [lc]
    right_is_pk = snapshot[rt]["primary_key"] == [rc]
    if right_is_pk and not left_is_pk:
        return {"from_table": lt, "from_column": lc, "to_table": rt, "to_column": rc,
                "cardinality": "many_to_one"}
    if left_is_pk and not right_is_pk:
        return {"from_table": rt, "from_column": rc, "to_table": lt, "to_column": lc,
                "cardinality": "many_to_one"}
    if left_is_pk and right_is_pk:
        return {"from_table": lt, "from_column": lc, "to_table": rt, "to_column": rc,
                "cardinality": "one_to_one"}
    return None


def name_affinity(join: dict) -> bool:
    """Do the column names suggest these columns hold the same thing?

    Two integer keys can match on data by coincidence (order ids 1..10 against
    customer ids 1..10). The join test cannot see that; names can hint at it.
    This is a soft signal: it lowers confidence and is shown to the reviewer.
    """
    source, target = join["from_column"].lower(), join["to_column"].lower()
    table = join["to_table"].lower().split(".")[-1]
    stem = table[:-1] if table.endswith("s") else table
    return source == target or stem in source


# --- renames ----------------------------------------------------------------------


def rename_score(old: dict, new: dict) -> float:
    """How likely is it that a dropped column and an added one are the same column?

    `old` and `new` are {type, ordinal, values}. The old column's values come from
    the previous run's profile. The weights are starting points.
    """
    if old["type"] != new["type"]:
        return 0.0
    position = 1.0 if old.get("ordinal") == new.get("ordinal") else 0.5
    old_values, new_values = set(old.get("values") or ()), set(new.get("values") or ())
    overlap = len(old_values & new_values) / max(len(old_values), 1)
    return round(0.4 * position + 0.6 * overlap, 2)
