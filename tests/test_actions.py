"""Layer 3: writes are validated, previewable, idempotent and approved by risk."""

import sqlite3


def _order(db, **where):
    clause = " AND ".join(f"{k} = ?" for k in where)
    return sqlite3.connect(db).execute(
        f"SELECT order_id, status, note, amount_cents FROM orders WHERE {clause} ORDER BY order_id",
        tuple(where.values())).fetchone()


def test_dry_run_changes_nothing(service, eu_bot, db):
    order_id = _order(db, region="EU", status=1)[0]
    out = service.submit_action(eu_bot, "add_order_note", {"order_id": order_id, "note": "called"}, dry_run=True)
    assert out["status"] == "dry_run" and out["would_call"] == "orders.add_note"
    assert _order(db, order_id=order_id)[2] is None


def test_low_risk_action_runs_and_a_retry_does_nothing_twice(service, eu_bot, db):
    order_id = _order(db, region="EU", status=1)[0]
    args = dict(action="add_order_note", params={"order_id": order_id, "note": "first"}, idempotency_key="k-1")
    first = service.submit_action(eu_bot, **args)
    assert first["status"] == "done" and first["replayed"] is False
    sqlite3.connect(db).execute("UPDATE orders SET note = 'changed elsewhere' WHERE order_id = ?",
                                (order_id,)).connection.commit()
    second = service.submit_action(eu_bot, **args)
    assert second["replayed"] is True
    assert _order(db, order_id=order_id)[2] == "changed elsewhere"  # the retry did not write again


def test_idempotency_key_is_required_and_cannot_be_reused_for_another_request(service, eu_bot, db):
    order_id = _order(db, region="EU", status=1)[0]
    params = {"order_id": order_id, "note": "x"}
    assert service.submit_action(eu_bot, "add_order_note", params)["error"]["code"] == "idempotency_required"
    service.submit_action(eu_bot, "add_order_note", params, idempotency_key="k-2")
    clash = service.submit_action(eu_bot, "add_order_note", {**params, "note": "y"}, idempotency_key="k-2")
    assert clash["error"]["code"] == "idempotency_conflict"


def test_high_risk_action_from_an_agent_waits_for_a_person(service, eu_bot, finance, db):
    order_id = sqlite3.connect(db).execute(
        "SELECT order_id FROM orders WHERE region = 'EU' AND status = 2 AND amount_cents <= 20000").fetchone()[0]
    out = service.submit_action(eu_bot, "refund_order", {"order_id": order_id, "reason": "damaged"},
                                idempotency_key="k-3")
    assert out["status"] == "pending_approval"
    assert _order(db, order_id=order_id)[1] == 2  # nothing happened yet

    assert service.approve_action(eu_bot, out["approval_id"])["error"]["code"] == "forbidden"  # agents cannot approve
    done = service.approve_action(finance, out["approval_id"])
    assert done["status"] == "done" and done["approved_by"] == "fatima"
    assert _order(db, order_id=order_id)[1] == 3
    assert service.submit_action(eu_bot, "refund_order", {"order_id": order_id, "reason": "damaged"},
                                 idempotency_key="k-3")["status"] == "done"  # replay reports the outcome


def test_submission_rules_are_enforced(service, finance, db):
    refunded = _order(db, status=3)[0]
    out = service.submit_action(finance, "refund_order", {"order_id": refunded, "reason": "again"},
                                idempotency_key="k-4")
    assert out["error"]["code"] == "rule_failed" and "placed or shipped" in out["error"]["message"]
    big = sqlite3.connect(db).execute(
        "SELECT order_id FROM orders WHERE amount_cents > 20000 AND status = 1").fetchone()[0]
    out = service.submit_action(finance, "refund_order", {"order_id": big, "reason": "x"}, idempotency_key="k-5")
    assert out["error"]["code"] == "rule_failed"


def test_agent_cannot_act_on_a_row_outside_its_policy(service, eu_bot, db):
    na_order = _order(db, region="NA", status=1)[0]
    out = service.submit_action(eu_bot, "add_order_note", {"order_id": na_order, "note": "x"},
                                idempotency_key="k-6")
    assert out["error"]["code"] == "not_found"
    assert _order(db, order_id=na_order)[2] is None


def test_action_outside_policy_and_bad_params_are_rejected(service, analyst, eu_bot):
    out = service.submit_action(analyst, "add_order_note", {"order_id": 1, "note": "x"}, idempotency_key="k-7")
    assert out["error"]["code"] == "forbidden"
    out = service.submit_action(eu_bot, "add_order_note", {"order_id": "1; DROP", "note": "x"}, dry_run=True)
    assert out["error"]["code"] == "bad_params"
    assert service.list_actions(analyst)["actions"] == []
    listed = {a["action"]: a for a in service.list_actions(eu_bot)["actions"]}
    assert listed["refund_order"]["needs_approval"] is True and listed["add_order_note"]["needs_approval"] is False
