# agent-ontology

An ontology layer that lets AI agents query a data warehouse in business terms, act on the answers, and stay inside access rules, plus the pipeline that keeps the layer current.

The agent never sees the raw schema and never writes SQL. It names objects, properties and metrics; a compiler writes the joins and applies the caller's policy.

```
Agents and apps
      |  tool calls
Ontology server      identity, policy and audit on every call
      |  reads approved items
Ontology in git      objects, links, functions, actions, policies
      ^  pull requests
Maintenance pipeline gap queue, extractors, one model step, CI gate
      |
Warehouse and source systems
```

- **[docs/DESIGN.md](docs/DESIGN.md)**: every layer, its rules and its limits.
- **[docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md)**: eight phases with exit tests.

## Status

This is sample code for a design, not a product. It runs end to end against a small SQLite database and has not been used in production.

| Checked here | How |
| --- | --- |
| Compiler, policies, actions, maintenance pipeline, evaluation | 48 tests, `pytest` |
| End-to-end walkthrough | `python examples/demo.py` |
| `ontology/schema.yaml` is valid LinkML | `linkml-lint` and `gen-json-schema`, linkml 1.12 |
| MCP server lists and runs its tools | One test, against `mcp` 2.3 |
| The CI workflow (`ci.yml`) | Passed on the first push to `main` |

| Not checked | |
| --- | --- |
| Any warehouse other than SQLite | The executor and snapshot need adapting; see the plan |
| The Anthropic adapter for drafting (`anthropic_complete`) | Written, never called |
| The maintenance workflow (`maintain.yml`) | Written, never run on GitHub. It is manual-only until you enable its schedule |
| `mcp` 1.x | An import fallback exists but was not exercised |

## Quickstart

```bash
pip install -e ".[dev]"

agent-ontology seed-demo            # creates demo/source.db
agent-ontology validate             # static checks on ontology/
pytest -q                           # 48 tests
python examples/demo.py             # all layers, offline, in a temp folder
```

Ask a question as an analyst:

```bash
agent-ontology query --role analyst '{
  "object": "Order",
  "measures": ["net_revenue"],
  "group_by": ["customer.segment"],
  "filters": [{"property": "placed_on", "op": "in_last", "value": "90 days"}]
}'
```

The same question as a support agent limited to one region returns only that region's rows:

```bash
agent-ontology query --role support_agent --agent helpdesk-bot --region EU \
  '{"object": "Order", "measures": ["order_count"]}'
```

Score the ontology on the golden questions, and run the maintenance pipeline:

```bash
agent-ontology eval
agent-ontology maintain --query-log examples/query_log.sql   # edits ontology/schema.yaml
cat proposals/PR_BODY.md
git checkout ontology/ && rm ontology/snapshot.json          # undo the demo run
```

Serve the tools to an agent over MCP:

```bash
pip install -e ".[mcp]"
AO_ROLE=support_agent AO_AGENT_ID=helpdesk-bot AO_REGION=EU agent-ontology serve
```

## The four ontology layers

| Layer | File | Example |
| --- | --- | --- |
| Objects and links | `ontology/schema.yaml` (LinkML) | `Order` maps to `orders`; `Order.customer` is a many-to-one link |
| Functions | `ontology/functions/*.yaml` | `net_revenue`, owned by finance |
| Actions | `ontology/actions/*.yaml` | `refund_order`, high risk, needs a person when an agent submits |
| Policies | `ontology/policies/*.yaml` | `support_agent` sees its own region and never sees email |

Only items marked `status: approved` are served. The maintenance pipeline writes `status: proposed`; a person changes it in a pull request.

## The tools an agent gets

| Tool | Purpose |
| --- | --- |
| `search_ontology` | Find objects, properties and metrics matching a phrase |
| `describe_object` | Properties, links, enum values and metrics, as this caller sees them |
| `query` | Run a structured request; returns rows, the SQL and the definitions used |
| `explain` | Compile a request without running it |
| `list_actions` | Actions this caller may submit |
| `submit_action` | Validate and run an action, or preview with `dry_run` |
| `report_problem` | File a wrong or missing answer for the maintenance pipeline |

Errors name what was wrong and list what is valid:

```json
{"error": {"code": "unknown_property",
           "message": "Order has no property named 'total'.",
           "valid": ["amount", "note", "order_id", "placed_on", "refunded_amount", "region", "status"]}}
```

## Repository layout

```
ontology/                 the ontology: schema.yaml, functions/, actions/, policies/, rejections.yaml
eval/golden.yaml          golden questions with reference SQL
src/agent_ontology/
  loader.py               read and validate the ontology files
  compiler.py             structured request -> SQL, with policy applied
  security.py             policy resolution, agent+user intersection
  executor.py             read-only execution with timeout and row limit
  actions.py              validated writes: dry run, idempotency, approval
  service.py              the tools
  mcp_server.py           the tools over MCP
  store.py                audit log, gap queue, action runs, approvals
  evaluate.py             golden-set scoring
  maintain/               snapshot, extractors, join test, drafting worker, pipeline
  demo_data.py            demo database and stand-in connectors
examples/                 demo.py, query_log.sql
tests/                    one file per layer
.github/                  CI gate, scheduled maintenance, CODEOWNERS
docs/                     DESIGN.md, IMPLEMENTATION_PLAN.md
```

## Using your own data

1. Replace the SQLite connection in `executor.py` and `maintain/snapshot.py` with your warehouse driver. Keep the read-only role, timeout and row limit.
2. Run `agent-ontology maintain` against an empty `ontology/schema.yaml` to draft classes from your catalog.
3. Rename, describe and approve the objects your questions need.
4. Write policies, then golden questions.

The plan covers each step.

## Credits

The design combines the data, logic, action and security model described in Palantir's Ontology documentation with the maintenance loop from Kumar Deepankar's articles on LinkML-based ontology services for text-to-SQL, reduced to one pipeline with one model step. Links are in [docs/DESIGN.md](docs/DESIGN.md#14-where-the-ideas-come-from). This repository is independent of both.

## License

MIT. See [LICENSE](LICENSE).
