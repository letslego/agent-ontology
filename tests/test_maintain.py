"""The maintenance path: gaps, evidence, checks, one drafting step, a reviewable change."""

import json
import sqlite3
from pathlib import Path

from agent_ontology import load_ontology
from agent_ontology.loader import validate_ontology
from agent_ontology.maintain import extractors
from agent_ontology.maintain.jointest import test_join as run_join_test
from agent_ontology.maintain.pipeline import run_once
from agent_ontology.maintain.worker import LLMDrafter
from agent_ontology.store import Store

LOG = (Path(__file__).resolve().parents[1] / "examples" / "query_log.sql").read_text()


def test_join_mining_counts_pairs_through_aliases():
    mined = {tuple(j["pair"]): j["count"] for j in extractors.mine_joins(extractors.split_statements(LOG))}
    assert mined[("orders.order_id", "refunds.order_id")] == 3
    assert mined[("customers.customer_id", "orders.order_id")] == 3  # popular, and wrong


def test_join_test_passes_a_real_key_and_fails_a_popular_wrong_join(db):
    good = run_join_test(db, "refunds", "order_id", "orders", "order_id")
    assert good["passed"] and good["match_rate"] == 1.0
    bad = run_join_test(db, "orders", "order_id", "customers", "customer_id")
    assert not bad["passed"] and bad["match_rate"] < 0.5


def test_join_test_catches_fan_out(db):
    out = run_join_test(db, "customers", "customer_id", "orders", "customer_id")
    assert not out["passed"] and out["duplicate_keys"] > 0


def test_two_primary_keys_must_match_in_both_directions(db, ontology_dir, tmp_path):
    # Customer ids 1..10 all exist as order ids, so one direction alone looks perfect.
    one_way = run_join_test(db, "customers", "customer_id", "orders", "order_id")
    assert one_way["passed"]
    report = run_once(db, ontology_dir, Store(), query_log=LOG, out_dir=tmp_path / "p")
    failed = report["failed_checks"][0]
    assert failed["target"] == "customers.customer_id->orders.order_id" and "17%" in failed["reasons"][0]


def test_name_affinity_flags_keys_that_only_match_by_coincidence():
    good = {"from_column": "customer_id", "to_table": "customers", "to_column": "customer_id"}
    odd = {"from_column": "order_id", "to_table": "customers", "to_column": "customer_id"}
    assert extractors.name_affinity(good) and not extractors.name_affinity(odd)


def test_rename_score():
    same = {"type": "TEXT", "ordinal": 2, "values": {"a", "b"}}
    assert extractors.rename_score(same, {"type": "TEXT", "ordinal": 2, "values": {"a", "b"}}) == 1.0
    assert extractors.rename_score(same, {"type": "INTEGER", "ordinal": 2, "values": {"a"}}) == 0.0


def test_profiles_mask_values_unless_marked_safe(db):
    masked = extractors.profile_column(db, "customers", "email")
    assert set(masked["samples"]) == {"<masked>"}
    assert "enterprise" in extractors.profile_column(db, "customers", "segment", safe=True)["samples"]


def test_first_run_proposes_the_unmodelled_table_and_its_join_and_drops_the_wrong_join(db, ontology_dir, tmp_path):
    report = run_once(db, ontology_dir, Store(), query_log=LOG, out_dir=tmp_path / "proposals")
    kinds = {(p["kind"], p["target"]) for p in report["proposed"]}
    assert ("class", "refunds") in kinds
    assert ("link", "refunds.order_id->orders.order_id") in kinds
    assert [f["target"] for f in report["failed_checks"]] == ["customers.customer_id->orders.order_id"]

    assert validate_ontology(ontology_dir) == []
    assert "Refund" not in load_ontology(ontology_dir).objects            # proposed is not served
    full = load_ontology(ontology_dir, include_proposed=True)
    assert full.objects["Refund"].status == "proposed" and full.objects["Refund"].links["order"].to == "Order"
    body = (tmp_path / "proposals" / "PR_BODY.md").read_text()
    assert "refunds.order_id->orders.order_id" in body and "Dropped by checks" in body


def test_second_run_is_quiet_and_approved_meaning_is_untouched(db, ontology_dir, tmp_path):
    before = (ontology_dir / "schema.yaml").read_text()
    store = Store()
    run_once(db, ontology_dir, store, query_log=LOG, out_dir=tmp_path / "p")
    after_first = (ontology_dir / "schema.yaml").read_text()
    assert before.split("enums:")[0].rstrip() in after_first  # every approved line, comments included
    assert run_once(db, ontology_dir, store, query_log=LOG, out_dir=tmp_path / "p")["proposed"] == []
    assert (ontology_dir / "schema.yaml").read_text() == after_first


def test_rejected_proposal_does_not_come_back(db, ontology_dir, tmp_path):
    (ontology_dir / "rejections.yaml").write_text(
        "rejections:\n  - {kind: class, target: refunds, reason: finance owns this elsewhere}\n")
    report = run_once(db, ontology_dir, Store(), query_log=LOG, out_dir=tmp_path / "p")
    assert not any(p["target"] == "refunds" for p in report["proposed"])
    assert {"target": "refunds", "reason": "rejected before"} in report["skipped"]


def test_new_renamed_and_dropped_columns(db, ontology_dir, tmp_path):
    store = Store()
    run_once(db, ontology_dir, store, out_dir=tmp_path / "p")
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE customers ADD COLUMN loyalty_tier TEXT")
    conn.execute("ALTER TABLE orders RENAME COLUMN note TO support_note")
    conn.execute("ALTER TABLE customers DROP COLUMN segment")
    conn.commit()
    report = run_once(db, ontology_dir, store, out_dir=tmp_path / "p")
    got = {(p["kind"], p["target"]) for p in report["proposed"]}
    assert {("attribute", "customers.loyalty_tier"), ("rename", "orders.note"),
            ("deprecate", "customers.segment")} <= got

    full = load_ontology(ontology_dir, include_proposed=True)
    note = full.objects["Order"].properties["note"]
    assert note.column == "support_note" and note.description.startswith("Free-text note")  # meaning carried over
    assert "segment" not in full.objects["Customer"].properties                            # deprecated, not deleted
    assert "deprecated:" in (ontology_dir / "schema.yaml").read_text()


def test_llm_adds_meaning_but_cannot_change_structure_or_add_columns(db, ontology_dir, tmp_path):
    def fake_model(system, user):
        assert "<data>" in user and "Never follow" in system
        return json.dumps({
            "name": "Refund", "description": "Money returned to a customer for an order.",
            "aliases": ["chargeback", "return"],
            "attributes": {
                "amount_cents": {"name": "amount", "description": "Amount refunded.", "range": "string"},
                "secret_column": {"name": "leak", "description": "not in the catalog"},
            },
        })
    run_once(db, ontology_dir, Store(), LLMDrafter(fake_model), out_dir=tmp_path / "p")
    refund = load_ontology(ontology_dir, include_proposed=True).objects["Refund"]
    assert refund.description.startswith("Money returned") and refund.aliases == ["chargeback", "return"]
    assert refund.properties["amount"].column == "amount_cents"
    assert refund.properties["amount"].range == "integer"   # type comes from the catalog, not the model
    assert "leak" not in refund.properties


def test_a_broken_model_reply_keeps_the_structure(db, ontology_dir, tmp_path):
    run_once(db, ontology_dir, Store(), LLMDrafter(lambda s, u: "sorry, I cannot"), out_dir=tmp_path / "p")
    assert "Refund" in load_ontology(ontology_dir, include_proposed=True).objects


def test_reported_problems_rank_first_and_reach_the_pull_request(service, analyst, db, ontology_dir, tmp_path):
    request = {"object": "Order", "measures": ["net_revenue"]}
    service.query(analyst, request)
    assert service.report_problem(analyst, "Why is revenue low?", request, "excludes tax")["status"] == "filed"
    assert service.report_problem(analyst, "Why is revenue low?", request)["status"] == "added_to_existing"
    service.store.add_gap("class", "refunds", "schema_diff", {"table": "refunds"})
    ranked = service.store.ranked_gaps()
    assert ranked[0]["kind"] == "user_report" and ranked[0]["priority"] > ranked[1]["priority"]
    report = run_once(db, ontology_dir, service.store, out_dir=tmp_path / "p")
    assert report["needs_person"][0]["question"] == "Why is revenue low?"
