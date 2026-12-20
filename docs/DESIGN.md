# Design

An ontology layer that lets AI agents answer questions over a data warehouse, act on the answers, and stay inside the rules, with a pipeline that keeps the layer current.

This document covers every layer: what it holds, how it is enforced, where it lives in the code, and what it deliberately leaves out. The phased rollout is in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).

## Contents

1. [Goals and non-goals](#1-goals-and-non-goals)
2. [Architecture](#2-architecture)
3. [Layer 1: objects and links](#3-layer-1-objects-and-links)
4. [Layer 2: functions](#4-layer-2-functions)
5. [Layer 3: actions](#5-layer-3-actions)
6. [Layer 4: security](#6-layer-4-security)
7. [Serving layer](#7-serving-layer)
8. [Maintenance layer](#8-maintenance-layer)
9. [Evaluation layer](#9-evaluation-layer)
10. [Operations](#10-operations)
11. [Agent-safety rules](#11-agent-safety-rules)
12. [Risks, mitigations and fallbacks](#12-risks-mitigations-and-fallbacks)
13. [What was left out, and when to add it](#13-what-was-left-out-and-when-to-add-it)
14. [Where the ideas come from](#14-where-the-ideas-come-from)

## 1. Goals and non-goals

**Goals**

- An agent answers a business question without seeing the raw schema or writing SQL.
- Two people asking the same question get the same number, from one approved definition.
- No phrasing of a question returns a row or column the asker may not see.
- An agent can act on an answer through validated, auditable, reversible-by-design writes.
- The layer stays current as tables change, with a person approving every change in meaning.
- Every change is scored against real questions before anyone reviews it.

**Non-goals**

- Real-time object state. Data is as fresh as the warehouse.
- A point-and-click modelling or application tool.
- Fully automatic ontology generation. A model drafts; a person decides.
- Answering questions outside the modelled objects. Those are refused and logged as gaps.

## 2. Architecture

```mermaid
flowchart TB
    A[Agents and apps] -->|tool calls| S[Ontology server<br/>identity, policy, audit on every call]
    S -->|reads approved items| O[(Ontology in git<br/>objects, links, functions, actions, policies)]
    M[Maintenance pipeline<br/>gap queue, extractors, one worker, CI gate] -->|pull requests| O
    S -->|queries and actions| W[(Warehouse and source systems)]
    M -->|reads schema and query logs| W
    S -->|wrong answers become gaps| M
```

There are two paths around one set of files.

- **Serve path.** An agent calls a tool. The server identifies the caller, applies the policy, compiles a structured request to SQL, runs it read-only, and logs the call. No model runs on the server.
- **Maintain path.** A scheduled job compares the catalog and query history with the ontology, drafts changes, checks them, and opens a pull request. One step uses a model, and it cannot publish.

The ontology itself is YAML in git. Items carry `status: proposed` or `status: approved`, and the server loads approved items only. Merging a pull request is the only way to publish.

| Layer | Holds | Enforced in | Files |
| --- | --- | --- | --- |
| 1. Objects and links | Business nouns mapped to tables, columns, enums and join keys | `loader.py`, `compiler.py` | `ontology/schema.yaml` |
| 2. Functions | Approved metric and rule definitions | `compiler.py` | `ontology/functions/` |
| 3. Actions | Typed, validated writes to systems of record | `actions.py` | `ontology/actions/` |
| 4. Security | Per-role read, run and submit rules | `security.py`, `compiler.py`, `actions.py` | `ontology/policies/` |
| Serving | Eight tools over MCP or Python | `service.py`, `mcp_server.py` | |
| Maintenance | Gap queue, extractors, checks, one drafting step | `maintain/` | `ontology/rejections.yaml` |
| Evaluation | Golden questions with reference SQL | `evaluate.py` | `eval/golden.yaml` |

## 3. Layer 1: objects and links

**What it is.** A LinkML schema. Each class is a business object mapped to a table. Each attribute is either a property (mapped to a column) or a link to another class (mapped to a join key).

```yaml
Order:
  description: A purchase placed by a customer.
  aliases: [purchase, sale]
  annotations: {table: orders, status: approved}
  attributes:
    amount:
      description: Order value before refunds.
      range: integer
      annotations: {column: amount_cents, unit: cents, status: approved}
    status:
      range: OrderStatus           # enum: placed=1, shipped=2, refunded=3
      annotations: {column: status, status: approved}
    customer:
      range: Customer              # a link, because the range is a class
      annotations: {column: customer_id, cardinality: many_to_one, status: approved}
```

**Why LinkML.** It is an open standard with a linter and generators, and it is what the [original implementation](https://medium.com/@deepankar32/building-a-self-updating-ontology-service-for-text-to-sql-with-linkml-and-schema-automator-516b81ddf1c2) already uses. This design uses more of it than that article does: enums carry code meanings, annotations carry the table, column, unit and cardinality.

**Design decisions**

- **Objects are not tables.** The property name is the business name (`amount`); the column (`amount_cents`) is an annotation. The agent never sees the column.
- **Structure from the catalog, meaning from people.** Types, keys and nullability are refreshed from the database. Descriptions, aliases, enum labels and units are written or approved by people and never overwritten by the pipeline.
- **Enums translate both ways.** An agent filters on `status = refunded`; the compiler sends `3`. Result rows come back as labels.
- **Links declare cardinality.** The compiler follows `many_to_one` and `one_to_one` links freely, because they cannot multiply rows. It refuses to follow a `one_to_many` link and tells the agent to query from the other side.
- **Status gates serving.** A proposed class, attribute or link is invisible to agents, and so is anything that depends on it.

**Limits.** One object maps to one table in this version. An object that spans several tables needs a view in the warehouse or a dbt model underneath it.

## 4. Layer 2: functions

**What it is.** One file per approved metric or rule, with a named owner.

```yaml
function: net_revenue
description: Order value minus refunds, in dollars.
over: Order
sql: "SUM({amount} - COALESCE({refunded_amount}, 0)) / 100.0"
owner: finance
status: approved
```

**Design decisions**

- **Placeholders, not column names.** `{amount}` resolves through the object's properties. A function therefore inherits column security: if the caller's policy hides a property, every function that uses it is refused for that caller.
- **One definition, one owner.** CI rejects an approved function without an owner. CODEOWNERS routes changes to that owner.
- **Aggregates only, over one object.** A function is a single SQL expression. Grouping and filtering come from the request, so one definition serves every cut.
- **The answer names its definitions.** Every result lists the functions used and their owners, so a disputed number points to a person.

**Why not LinkML here.** LinkML describes structure and has no place for a metric expression. Functions are separate files so they can be exported to a metrics standard later; see section 13.

## 5. Layer 3: actions

**What it is.** A typed write with submission rules, executed against the system of record.

```yaml
action: refund_order
"on": Order
params: {order_id: integer, reason: string}
rules:
  - {property: status, op: in, value: [placed, shipped], message: Only placed or shipped orders can be refunded.}
  - {property: amount, op: lte, value: 20000, message: Orders above $200 need a finance refund.}
calls: billing.refund
risk: high
status: approved
```

**The gates, in order** (`actions.py`)

| Gate | What it checks | Failure |
| --- | --- | --- |
| Policy | The caller's role may submit this action | `forbidden` |
| Parameters | Exactly the declared parameters, of the declared types | `bad_params` |
| Visibility | The target row is readable under the caller's read policy | `not_found` |
| Rules | Each submission rule holds for that row | `rule_failed` |
| Dry run | Stops here and reports what would happen | |
| Idempotency | A repeated key returns the first result and does nothing | `idempotency_conflict` on reuse for a different request |
| Approval | A high-risk action from an agent waits for a person | `pending_approval` |
| Execute | Calls the registered connector and records the result | |

**Design decisions**

- **Never write to the warehouse.** A connector calls the owning system (billing, order management). The change returns through normal pipelines, so there is one write path per fact.
- **Visibility uses the read policy.** An agent restricted to one region cannot act on another region's order, and the error is the same whether the row is missing or hidden.
- **Risk decides approval, not the agent.** `risk: high` plus an agent caller means a person must approve. A person submitting the same action directly needs no second approval.
- **Approval re-runs every gate.** The row may have changed while the request waited.
- **Agents cannot approve.** `approve_action` rejects any caller with an agent identity, and the MCP server does not expose it at all.
- **Actions are written by people.** The maintenance pipeline never drafts an action or a policy.

**Limits.** No staged what-if scenarios. Compensation (undoing an executed action) is the source system's job.

## 6. Layer 4: security

**What it is.** One file per role, covering all three verbs.

```yaml
role: support_agent
read:
  Order:
    rows: [{property: region, op: eq, value: $caller.region}]
  Customer:
    rows: [{property: region, op: eq, value: $caller.region}]
    hide: [email]
run: [order_count, net_revenue]
submit: [add_order_note, refund_order]
```

**Rules**

- **Deny by default.** An object, function or action a policy does not name is unreachable. An unknown role is refused.
- **Hidden means everywhere.** A hidden property cannot be selected, filtered on, grouped by, reached through a link, used inside a function, or seen in `describe_object` and `search_ontology`.
- **Row rules are compiled in.** For the queried object they go in `WHERE`. For an object reached through a link they go in the join's `ON` clause, so restricted rows come back as NULL without dropping the base rows.
- **Caller attributes are required.** `$caller.region` with no region supplied denies the request. It never falls back to "all".
- **Agent plus user means the stricter of both.** When an agent acts for a person, the two policies are intersected: only objects both may read, the union of hidden columns, both sets of row rules, and only functions and actions both may use.
- **Identity comes from the transport.** The server derives the caller from the authenticated connection. It is never a tool argument, because an agent can put anything in a tool argument.

**Limits.** Policies are role-based with attribute substitution. There is no per-row ownership model and no column masking (a column is visible or hidden). Add database-level row security underneath for defence in depth.

## 7. Serving layer

**The tools** (`service.py`)

| Tool | Purpose |
| --- | --- |
| `search_ontology` | Find objects, properties and functions matching a phrase |
| `describe_object` | One object's properties, links, enum values and functions, as this caller sees them |
| `query` | Run a structured request; returns rows, the SQL and the definitions used |
| `explain` | Compile a request to SQL without running it |
| `list_actions` | Actions this caller may submit, with parameters and risk |
| `submit_action` | Validate and run an action, or preview it with `dry_run` |
| `approve_action` | A person approves or rejects a pending action (not exposed over MCP) |
| `report_problem` | File a wrong or missing answer as a gap |

**The structured request**

```json
{
  "object": "Order",
  "measures": ["net_revenue"],
  "group_by": ["customer.segment"],
  "filters": [{"property": "placed_on", "op": "in_last", "value": "90 days"}],
  "order_by": [{"by": "net_revenue", "dir": "desc"}],
  "limit": 100
}
```

Use `select` for row-level results, or `measures` with `group_by` for totals. Property paths follow links (`customer.segment`). Filter operators: `eq ne gt gte lt lte in not_in contains between is_null not_null in_last`.

**The compiler** (`compiler.py`) does three things in order, and the executor does the fourth.

```mermaid
sequenceDiagram
    participant Agent
    participant Server
    participant Compiler
    participant DB as Warehouse
    Agent->>Server: query(request)
    Server->>Server: identify caller, resolve policy
    Server->>Compiler: compile(request, policy, caller)
    Compiler->>Compiler: 1 validate names against approved ontology
    Compiler->>Compiler: 2 authorise: hide columns, add row filters
    Compiler->>Compiler: 3 compile: links to joins, functions to SQL
    Compiler-->>Server: SQL + bound parameters
    Server->>DB: 4 run read-only, with timeout and row limit
    DB-->>Server: rows
    Server->>Server: decode enums, write audit row
    Server-->>Agent: rows, SQL, definitions used, policy applied
```

**Design decisions**

- **The model never writes SQL.** It produces a small JSON object that is validated against a schema. Unknown fields are rejected.
- **Values are always bound parameters.** No request value is ever placed in the SQL text.
- **Errors teach.** Every rejection names what was wrong and lists what is valid, filtered by the caller's policy, so an agent can correct itself in one more call.
- **No model on the server.** Serving stays up when the model provider is down.
- **Dialect.** The compiler emits ANSI SQL with `?` parameters and double-quoted identifiers. It runs unchanged on SQLite and Postgres-family engines; use `sqlglot.transpile` for others.

**Why an intermediate request instead of generated SQL.** It is checkable. A structured request can be validated, authorised and explained field by field. Free-form SQL would need parsing and rewriting to enforce the same rules, and a wrong answer would not point to a definition.

## 8. Maintenance layer

```mermaid
flowchart LR
    C[Catalog snapshot] --> G
    Q[Query history] --> G
    R[report_problem] --> G
    G[(Gap queue<br/>ranked by demand)] --> E[Evidence extractors<br/>plain code]
    E --> T{Join test}
    T -->|fails| X[Dropped, listed in the PR]
    T -->|passes| D[Drafting worker<br/>one model step]
    D --> P[Proposed change<br/>status: proposed]
    P --> CI[CI gate] --> PR[Pull request] --> H[Owner approves]
```

**Steps** (`maintain/`)

| Step | Uses a model | What it does |
| --- | --- | --- |
| Snapshot and diff | No | Reads table metadata, compares with the last run |
| Find gaps | No | Queues unmodelled tables and columns, vanished columns, likely renames, and joins seen in query history |
| Rank | No | `asks x (1 - coverage) + 10 x wrong answers`, from the audit log and user reports |
| Extract evidence | No | Masked column profiles, mined joins with example queries |
| Join test | No | Match rate and uniqueness on sampled data; both directions for key-to-key joins |
| Draft | **Yes** | Adds a business name, description and synonyms to the catalog's structure |
| Apply | No | Writes the change into `schema.yaml` as `status: proposed`, keeping comments and order |
| Report | No | Writes the pull request body from the evidence |

**Design decisions**

- **One model step, bounded by code.** The drafter receives the structure from the catalog and may only add meaning. A type, key, join column or extra column in its reply is ignored. A malformed reply costs the descriptions and keeps the structure.
- **Evidence or nothing.** A gap with no evidence produces no proposal.
- **Popularity is not proof.** A join that appears often in query history is still run on data. The sample query log includes a join used three times that matches order ids against customer ids; the test drops it.
- **Rejections are remembered.** A declined proposal is recorded in `ontology/rejections.yaml` and is not drafted again.
- **Nothing is deleted.** A vanished column is marked `deprecated` and stops being served. A reviewer removes it.
- **Renames keep their meaning.** A dropped and an added column with the same type and position become one rename proposal; the description and synonyms stay, and the property goes back to `proposed` until confirmed.
- **Metadata is data.** Column comments and query text go to the model inside a delimited block, with an instruction that nothing inside it is to be followed. More importantly, nothing the model returns can publish or change structure.
- **The pipeline cannot merge.** It edits files and writes a pull request body. The workflow that runs it has permission to open a pull request and none to merge.

**Known weak spots**

- The join test cannot tell a real key from two integer columns whose values happen to line up in a many-to-one shape. A name-affinity check lowers confidence and puts a warning in the pull request, and the owner still has to look.
- Rename detection uses type and position only, because the old column's values are gone. Persist profiles of non-sensitive columns to sharpen it.
- The offline `HeuristicDrafter` writes no descriptions. Use `LLMDrafter` for those.

## 9. Evaluation layer

**What it is.** `eval/golden.yaml`: real questions, each with the reference SQL an analyst wrote and the structured request a good agent would send.

**How it runs.** The request is compiled and executed through the ontology, and the result rows are compared with the reference query's rows (execution match, not string match). `agent-ontology eval --baseline <main checkout>` scores a branch against `main` and exits non-zero on a drop.

**Two uses of the same file**

- **Test the ontology and compiler.** Replay the stored request. CI does this on every pull request.
- **Test your agent.** Pass `agent=` to `run_golden`: a function that turns the question into a request using the tools. This measures the model end to end.

**What it catches.** A changed metric definition, a wrong join, a broken enum mapping, a policy that returns the wrong rows. The suite includes a test that removes refunds from `net_revenue` and confirms the score drops.

**Growing it.** Start with 30 to 50 questions on the most-used objects. Add one for every `report_problem`. Analysts own the file through CODEOWNERS.

## 10. Operations

**State outside git** (`store.py`), four tables:

| Table | Holds |
| --- | --- |
| `audit` | Every tool call: caller, role, request, outcome, compiled SQL, row count, ontology version |
| `gap` | The maintenance work queue |
| `action_run` | One row per idempotency key, with status and result |
| `approval` | Pending and decided approvals, with the requester's identity |

The sample uses SQLite. In production these are four tables in an existing Postgres.

**Deployment**

- The server is stateless apart from the store. Run it wherever agents can reach it, behind your authentication.
- The ontology version is a hash of the YAML files and is stamped on every audit row and query result.
- Rollback is `git revert`. The server picks up the previous files on restart.

**What to monitor**

- Golden-set accuracy per pull request.
- Error rate by code. A rise in `unknown_property` means agents are guessing; a rise in `forbidden` may be probing.
- Open gaps and their age.
- Pending approvals and their age.
- Proposal acceptance rate.

## 11. Agent-safety rules

Each rule is enforced in code and covered by a test.

| Rule | Enforced by | Test |
| --- | --- | --- |
| Every agent has an identity; with a user, the stricter policy applies | `security.resolve_policy` | `test_agent_acting_for_a_user_gets_the_stricter_of_both_policies` |
| Reads are bounded | Read-only connection, timeout, capped limit | `test_executor_connection_is_read_only`, `test_limit_is_capped` |
| Output is structured | Pydantic schema, unknown fields rejected | `test_malformed_request_is_rejected_before_anything_runs` |
| Values are never inlined | Bound parameters | `test_values_are_bound_parameters_never_inlined` |
| Writes can be previewed | `dry_run` | `test_dry_run_changes_nothing` |
| Risk sets the approval | `ActionRunner.submit` | `test_high_risk_action_from_an_agent_waits_for_a_person` |
| Retries are harmless | Idempotency keys | `test_low_risk_action_runs_and_a_retry_does_nothing_twice` |
| Everything is logged | `OntologyService._call` | `test_every_call_is_audited_including_denials` |
| Errors teach | `OntologyError.valid` | `test_unknown_property_error_lists_what_is_valid` |
| Read text is data | Delimited prompt; structure cannot come from the model | `test_llm_adds_meaning_but_cannot_change_structure_or_add_columns` |
| Proposed is not served | `load_ontology` | `test_first_run_proposes_the_unmodelled_table...` |

## 12. Risks, mitigations and fallbacks

| Risk | Mitigation | Fallback |
| --- | --- | --- |
| Questions fall outside the modelled objects | Gaps ranked by demand; `report_problem` files each miss | The agent says it cannot answer yet; analysts keep a separate raw-SQL tool |
| A wrong join or metric is approved | Join test, owner approval, golden questions | `git revert`, then add the failing question to the golden set |
| A policy leaks rows or columns | Policies written by people, deny by default, policy tests in CI | Disable the role; the audit log shows what was returned |
| An agent submits a harmful action | Rules, risk tiers, dry run, human approval | Set the action's status to `proposed` to switch it off; reverse it in the source system |
| Text in data steers the model | Structured output; the policy binds whatever is asked; the model cannot publish | Remove free-text fields from the evidence |
| Proposals pile up unreviewed | Cap per run, named owners, one open pull request at a time | Pause drafting for unowned domains |
| The model provider is down | No model on the serve path | Structure-only maintenance with `HeuristicDrafter` |
| The warehouse lags the source system | Actions return the source system's own response | Show data freshness with results |
| The golden set is too small | Add a question per reported problem | Send every change to review until coverage improves |

If the maintenance pipeline stops, the last approved ontology keeps being served. If the server stops, nothing is written and nothing is lost.

## 13. What was left out, and when to add it

| Left out | Add it when |
| --- | --- |
| Parallel workers per domain | The gap queue grows faster than one worker drains it |
| Earned auto-merge by track record | Review is the bottleneck and acceptance for one change kind stays above 95% |
| A review UI for business owners | Stewards will not use pull requests |
| Export to Apache Ossie or dbt MetricFlow | A BI tool needs the same metric definitions |
| Objects spanning several tables | Views underneath are no longer enough |
| Agent-to-agent protocol endpoint | Another agent, not a tool-calling client, needs to ask |
| Prompt optimisation | Rejection history is large enough to learn from |
| Action staging and scenarios | Users need to compare outcomes before committing |

## 14. Where the ideas come from

- **Data, logic, action and security as one model** comes from Palantir's Ontology documentation: [The Ontology system](https://palantir.com/docs/foundry/architecture-center/ontology-system/) and [Why create an Ontology?](https://www.palantir.com/docs/foundry/ontology/why-ontology).
- **Structure from the database, meaning from people; pull request as the review gate; LinkML as the format** come from Kumar Deepankar's [Building a self-updating ontology service for text-to-SQL with LinkML and Schema Automator](https://medium.com/@deepankar32/building-a-self-updating-ontology-service-for-text-to-sql-with-linkml-and-schema-automator-516b81ddf1c2).
- **Join mining, rename handling, decision memory, demand ranking and the golden set** come from the same author's [An agent factory for text-to-SQL](https://medium.com/@deepankar32/an-agent-factory-for-text-to-sql-background-agents-that-build-and-maintain-the-semantic-layer-9ba0f59cd6b6). This design keeps those ideas and replaces the twelve-agent fleet with one pipeline and one model step.

This repository is an independent sample. It is not affiliated with Palantir or with the article's author.
