"""Layers 1 and 2: objects, links and functions compile to the SQL an analyst would write."""


def test_measure_grouped_over_a_link(service, analyst):
    out = service.query(analyst, {"object": "Order", "measures": ["net_revenue"],
                                  "group_by": ["customer.segment"]})
    assert out["columns"] == ["customer.segment", "net_revenue"]
    assert 'LEFT JOIN "customers" AS t1 ON t1."customer_id" = t0."customer_id"' in out["sql"]
    assert {r["customer.segment"] for r in out["rows"]} == {"enterprise", "midmarket", "smb"}
    assert {d["name"] for d in out["definitions_used"] if d["type"] == "function"} == {"net_revenue"}


def test_enum_labels_are_encoded_on_the_way_in_and_decoded_on_the_way_out(service, analyst):
    out = service.query(analyst, {"object": "Order", "select": ["order_id", "status"],
                                  "filters": [{"property": "status", "op": "eq", "value": "refunded"}]})
    assert out["params"] == [3]
    assert out["rows"] and all(r["status"] == "refunded" for r in out["rows"])


def test_values_are_bound_parameters_never_inlined(service, analyst):
    hostile = "EU' OR '1'='1"
    out = service.query(analyst, {"object": "Order", "select": ["order_id"],
                                  "filters": [{"property": "region", "op": "eq", "value": hostile}]})
    assert hostile not in out["sql"] and out["params"] == [hostile]
    assert out["rows"] == []


def test_in_last_uses_the_fixed_today(service, analyst):
    out = service.explain(analyst, {"object": "Order", "measures": ["order_count"],
                                    "filters": [{"property": "placed_on", "op": "in_last", "value": "30 days"}]})
    assert out["params"] == ["2026-11-20"]


def test_unknown_property_error_lists_what_is_valid(service, analyst):
    out = service.query(analyst, {"object": "Order", "select": ["total"]})
    assert out["error"]["code"] == "unknown_property"
    assert "amount" in out["error"]["valid"]


def test_unknown_object_and_function_are_rejected(service, analyst):
    assert service.query(analyst, {"object": "Invoice", "select": ["id"]})["error"]["code"] == "unknown_object"
    out = service.query(analyst, {"object": "Order", "measures": ["profit"]})
    assert out["error"]["code"] == "unknown_function" and "net_revenue" in out["error"]["valid"]


def test_function_must_match_the_queried_object(service, analyst):
    out = service.query(analyst, {"object": "Customer", "measures": ["net_revenue"]})
    assert out["error"]["code"] == "wrong_object"


def test_malformed_request_is_rejected_before_anything_runs(service, analyst):
    out = service.query(analyst, {"object": "Order", "select": ["order_id"], "sql": "DROP TABLE orders"})
    assert out["error"]["code"] == "bad_request"


def test_limit_is_capped(service, analyst):
    out = service.explain(analyst, {"object": "Order", "select": ["order_id"], "limit": 999999})
    assert out["sql"].endswith("LIMIT 1000")


def test_search_finds_objects_by_synonym(service, analyst):
    names = [m["name"] for m in service.search_ontology(analyst, "client revenue")["matches"]]
    assert "Customer" in names and "net_revenue" in names
