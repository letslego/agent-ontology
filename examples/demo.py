"""End-to-end walkthrough of all four layers and the maintenance pipeline.

    python examples/demo.py

Runs offline in a temporary folder: no model, no network, and the repository's
ontology files are not modified.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

from agent_ontology import Caller, OntologyService, demo_data
from agent_ontology.evaluate import run_golden
from agent_ontology.maintain.pipeline import run_once
from agent_ontology.store import Store

ROOT = Path(__file__).resolve().parents[1]


def show(title: str, value) -> None:
    print(f"\n=== {title}")
    print(value if isinstance(value, str) else json.dumps(value, indent=2, default=str))


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="agent-ontology-demo-"))
    db = demo_data.seed(work / "source.db")
    ontology = Path(shutil.copytree(ROOT / "ontology", work / "ontology"))
    store = Store(work / "ops.db")
    service = OntologyService(ontology, db, store=store, connectors=demo_data.connectors(db),
                              today=demo_data.DEMO_TODAY)

    analyst = Caller(role="analyst", user="ana")
    bot = Caller(role="support_agent", agent_id="helpdesk-bot", attrs={"region": "EU"})
    finance = Caller(role="finance_admin", user="fatima")

    # 1. Objects and links: the agent discovers what exists, then asks in business terms.
    show("1. search_ontology('client revenue')", service.search_ontology(analyst, "client revenue"))
    request = {"object": "Order", "measures": ["net_revenue", "order_count"],
               "group_by": ["customer.segment"],
               "filters": [{"property": "placed_on", "op": "in_last", "value": "90 days"}],
               "order_by": [{"by": "net_revenue", "dir": "desc"}]}
    answer = service.query(analyst, request)
    show("2. Structured request", request)
    show("   Compiled SQL (written by the compiler, not the model)", answer["sql"])
    show("   Rows", answer["rows"])
    show("   Definitions used", answer["definitions_used"])

    # 2. Errors teach: a wrong name comes back with the valid ones.
    show("3. A wrong property name", service.query(analyst, {"object": "Order", "select": ["total"]}))

    # 3. Security: same question, different caller, different answer.
    count = {"object": "Order", "measures": ["order_count"]}
    show("4. Order count as analyst", service.query(analyst, count)["rows"])
    show("   Order count as EU support agent (row policy)", service.query(bot, count)["rows"])
    show("   Support agent asks for customer email (hidden column)",
         service.query(bot, {"object": "Customer", "select": ["name", "email"]}))

    # 4. Actions: dry run, idempotent low-risk write, high-risk write that waits for a person.
    order_id = sqlite3.connect(db).execute(
        "SELECT order_id FROM orders WHERE region = 'EU' AND status = 2 AND amount_cents <= 20000").fetchone()[0]
    show("5. Dry run of a refund", service.submit_action(
        bot, "refund_order", {"order_id": order_id, "reason": "arrived damaged"}, dry_run=True))
    note = dict(action="add_order_note", params={"order_id": order_id, "note": "customer called"},
                idempotency_key="note-001")
    show("   Low-risk action", service.submit_action(bot, **note))
    show("   Same call retried (nothing runs twice)", service.submit_action(bot, **note))
    pending = service.submit_action(bot, "refund_order", {"order_id": order_id, "reason": "arrived damaged"},
                                    idempotency_key="refund-001")
    show("   High-risk action from an agent", pending)
    show("   A person approves it", service.approve_action(finance, pending["approval_id"]))

    # 5. Feedback and evaluation.
    show("6. report_problem", service.report_problem(
        analyst, "Why does net revenue exclude tax?", request, "finance reports include tax"))
    score = run_golden(service, db, ROOT / "eval" / "golden.yaml")
    show("7. Golden set", f"accuracy {score['accuracy']:.0%} ({score['passed']}/{score['total']})")

    # 6. Maintenance: find what the ontology is missing and write a reviewable change.
    report = run_once(db, ontology, store, query_log=(ROOT / "examples" / "query_log.sql").read_text(),
                      out_dir=work / "proposals")
    show("8. Maintenance run", {
        "proposed": [f"{p['kind']}: {p['target']}" for p in report["proposed"]],
        "dropped_by_checks": report["failed_checks"],
        "reported_problems": [n["question"] for n in report["needs_person"]],
    })
    show("   Pull request body", (work / "proposals" / "PR_BODY.md").read_text())
    served = OntologyService(ontology, db).ontology
    show("9. Still served after the run (proposals wait for review)", sorted(served.objects))
    show("Audit log", f"{len(store.audit_rows())} calls recorded in {work / 'ops.db'}")


if __name__ == "__main__":
    main()
