"""Layer 4: the policy binds every read, however the request is phrased."""

import sqlite3

import pytest

from agent_ontology import Caller


def test_hidden_column_cannot_be_selected_filtered_or_reached_over_a_link(service, analyst):
    for request in (
        {"object": "Customer", "select": ["email"]},
        {"object": "Customer", "select": ["name"], "filters": [{"property": "email", "op": "contains", "value": "@"}]},
        {"object": "Order", "select": ["order_id", "customer.email"]},
        {"object": "Order", "measures": ["order_count"], "group_by": ["customer.email"]},
    ):
        out = service.query(analyst, request)
        assert out["error"]["code"] == "forbidden", request
        assert "email" not in out["error"]["valid"]


def test_hidden_column_is_absent_from_descriptions_and_search(service, analyst):
    described = service.describe_object(analyst, "Customer")
    assert "email" not in [p["name"] for p in described["properties"]]
    assert all("email" not in m["name"] for m in service.search_ontology(analyst, "email")["matches"])


def test_row_policy_limits_results_to_the_callers_region(service, eu_bot, db):
    out = service.query(eu_bot, {"object": "Order", "select": ["order_id", "region"], "limit": 500})
    expected = sqlite3.connect(db).execute("SELECT COUNT(*) FROM orders WHERE region = 'EU'").fetchone()[0]
    assert out["row_count"] == expected and {r["region"] for r in out["rows"]} == {"EU"}


def test_row_policy_cannot_be_widened_by_a_filter(service, eu_bot):
    out = service.query(eu_bot, {"object": "Order", "select": ["order_id"],
                                 "filters": [{"property": "region", "op": "eq", "value": "NA"}]})
    assert out["rows"] == []


def test_missing_caller_attribute_denies(service):
    bot = Caller(role="support_agent", agent_id="helpdesk-bot")  # no region
    assert service.query(bot, {"object": "Order", "select": ["order_id"]})["error"]["code"] == "forbidden"


def test_unknown_role_is_denied(service):
    out = service.query(Caller(role="intern"), {"object": "Order", "select": ["order_id"]})
    assert out["error"]["code"] == "unknown_role"


def test_function_outside_policy_is_denied(service, eu_bot):
    out = service.query(eu_bot, {"object": "Order", "measures": ["refund_rate"]})
    assert out["error"]["code"] == "forbidden"


def test_agent_acting_for_a_user_gets_the_stricter_of_both_policies(service):
    # finance_admin may read email; analyst may not. Together: not.
    both = Caller(role="finance_admin", agent_id="report-bot", user="ana", user_role="analyst")
    assert service.query(both, {"object": "Customer", "select": ["email"]})["error"]["code"] == "forbidden"
    alone = Caller(role="finance_admin", user="fatima")
    assert service.query(alone, {"object": "Customer", "select": ["email"]})["row_count"] == 10


def test_executor_connection_is_read_only(service):
    conn = service.executor.connect()
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM orders")


def test_every_call_is_audited_including_denials(service, analyst):
    service.query(analyst, {"object": "Order", "measures": ["order_count"]})
    service.query(analyst, {"object": "Customer", "select": ["email"]})
    rows = service.store.audit_rows()
    assert [r["outcome"] for r in rows] == ["ok", "error:forbidden"]
    assert rows[0]["sql"].startswith("SELECT") and rows[0]["caller"] == "ana"


def test_a_function_inherits_column_security(service, ontology_dir, db):
    # A role that may run net_revenue but may not read `amount` cannot get the metric either.
    (ontology_dir / "policies" / "auditor.yaml").write_text(
        "role: auditor\nread:\n  Order:\n    hide: [amount]\nrun: [net_revenue, order_count]\n")
    from agent_ontology import Caller, OntologyService
    scoped = OntologyService(ontology_dir, db)
    auditor = Caller(role="auditor", user="al")
    assert scoped.query(auditor, {"object": "Order", "measures": ["net_revenue"]})["error"]["code"] == "forbidden"
    assert scoped.query(auditor, {"object": "Order", "measures": ["order_count"]})["rows"] == [{"order_count": 60}]


def test_row_rules_on_a_joined_object_null_out_rows_instead_of_leaking(service, ontology_dir, db):
    # May read every order, but only EU customers: non-EU customer names come back as NULL.
    (ontology_dir / "policies" / "eu_crm.yaml").write_text(
        "role: eu_crm\nread:\n  Order: {}\n  Customer:\n    rows:\n"
        "      - {property: region, op: eq, value: EU}\n")
    from agent_ontology import Caller, OntologyService
    out = OntologyService(ontology_dir, db).query(
        Caller(role="eu_crm", user="eve"),
        {"object": "Order", "select": ["order_id", "region", "customer.name"], "limit": 500})
    assert out["row_count"] == 60
    assert all((r["customer.name"] is not None) == (r["region"] == "EU") for r in out["rows"])
