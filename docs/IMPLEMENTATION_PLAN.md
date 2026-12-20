# Implementation plan

Eight phases. Each one ends in an exit test that must pass before the next starts. The plan fixes the order and the tests, not the calendar: durations depend on team size, warehouse and how many metric owners you need to find.

The sample code in this repository covers every phase against a small SQLite database. "Sample status" in each phase says what already exists here and what you still have to build for a real warehouse.

## Summary

| Phase | Outcome | Exit test |
| --- | --- | --- |
| 0. Baseline | One domain chosen, golden questions written, a number to beat | A baseline accuracy figure exists |
| 1. Objects and links | A served, read-only ontology for the domain | Golden-set accuracy through the ontology beats the baseline |
| 2. Security | Callers identified, policies enforced, calls audited | A restricted role cannot reach a hidden column or row through any golden question |
| 3. Functions | Approved metrics with owners | Owners have approved the metrics behind the most-asked questions |
| 4. Evaluation gate | CI blocks regressions | A pull request that breaks a metric fails CI |
| 5. Maintenance | The ontology follows the schema, with review | A schema change yields a reviewed pull request within one run, and a rejected proposal does not return |
| 6. Actions | Agents can act, safely | An agent completes a low-risk and a high-risk action in staging, and a repeated call changes nothing |
| 7. Scale out | A second domain, same components | The second domain reaches the first domain's accuracy without new components |

Phases 1 to 4 give a working, governed text-to-SQL system before any model drafts ontology content. Start phase 5 earlier if your schema changes weekly.

## Phase 0. Baseline

**Build**

- Pick one data domain with an engaged owner and five to fifteen tables. Sales or support usually works.
- Write 30 to 50 golden questions with reference SQL. Take them from real requests: dashboards, recurring tickets, analyst chat.
- Run your current text-to-SQL approach (raw schema in the prompt) on the questions and record execution accuracy.

**Decisions to make**

- Which domain, and who owns it.
- Where the golden set lives and who may change it (`eval/golden.yaml`, analysts via CODEOWNERS).

**Sample status.** `eval/golden.yaml` has seven questions for the demo domain. The baseline run is yours to do; this repository has no raw-schema agent to compare with.

**Exit test.** A baseline accuracy number, written down.

## Phase 1. Objects and links

**Build**

1. Generate a first `schema.yaml` from the catalog. Either adapt `maintain/snapshot.py` to your warehouse with SQLAlchemy's `inspect()`, or run the maintenance pipeline once against an empty ontology and review the result.
2. Rename classes and attributes to business names. Keep the physical name in the `table` and `column` annotations.
3. Write descriptions and aliases for the objects the golden questions touch. Leave the rest `proposed`.
4. Declare enums for coded columns, with `code` annotations.
5. Declare links with cardinality. Start from foreign keys; add the joins the golden questions need.
6. Stand up the server with `search_ontology`, `describe_object`, `query` and `explain`.
7. Connect your agent to the four tools and re-run the golden questions.

**Files.** `ontology/schema.yaml`, `loader.py`, `compiler.py`, `executor.py`, `service.py`, `mcp_server.py`.

**To adapt for your warehouse**

- `executor.py`: replace the SQLite connection with your driver. Keep the read-only role, the statement timeout and the capped fetch.
- `compiler.py`: if your engine is not Postgres-compatible, pass the output through `sqlglot.transpile` and change the parameter style.
- `in_last`: the sample compares ISO date strings. For native date columns bind a date value.

**Sample status.** Done for SQLite, with tests in `tests/test_compiler.py`.

**Exit test.** Golden-set accuracy through the ontology is higher than the phase 0 baseline. If it is not, the usual causes are missing aliases (the agent cannot find the object) and missing links.

## Phase 2. Security

**Build**

1. Decide how callers are identified. Each agent gets its own credential. When it acts for a person, the person's identity travels with the call.
2. Map identities to roles and attributes (region, team) in your identity provider.
3. Write one policy file per role. Start with two: a broad read-only role and one restricted role.
4. Derive the `Caller` from the authenticated connection in the server. Never accept it as a tool argument.
5. Turn on the audit log and decide its retention.
6. Add policy tests: for each restricted role, the hidden columns and out-of-scope rows that must never come back.

**Files.** `ontology/policies/`, `security.py`, `store.py`, `tests/test_security.py`.

**To adapt**

- `mcp_server.py` reads the caller from environment variables, which suits a local process started for one agent. For a shared HTTP server, build the `Caller` from the validated token.
- Add database-level row security under the same roles as a second line of defence.

**Sample status.** Policies, intersection of agent and user policies, row and column rules and the audit log are implemented and tested. Token-based identity is not: it depends on your identity provider.

**Exit test.** For a restricted role, no golden question and no adversarial variant (filtering on a hidden column, reaching it through a link, asking a metric that uses it) returns hidden data.

## Phase 3. Functions

**Build**

1. List the metrics behind the golden questions.
2. Import existing definitions first: dbt metrics, BI calculated fields, the SQL in trusted dashboards. These are human-written meaning and should not be re-derived.
3. Write each as a function file with `{property}` placeholders.
4. Find an owner for each and get their approval in a pull request. An unowned metric stays `proposed`.
5. Add each function to the policies of the roles that may run it.

**Files.** `ontology/functions/`, `.github/CODEOWNERS`.

**Sample status.** Five functions. No importer is included: the source formats vary too much to write one generically.

**Exit test.** Every metric used by the ten most-asked golden questions is `approved` with a named owner.

**Expect this to be the slowest phase.** Agreeing what "revenue" means is a business decision, and it is the reason two dashboards disagree today.

## Phase 4. Evaluation gate

**Build**

1. Add the CI workflow: static validation, LinkML lint, tests, golden questions against the base branch.
2. Protect `main`: required checks, required review, CODEOWNERS.
3. Record accuracy per pull request somewhere visible.
4. Wire `report_problem` so each report becomes a candidate golden question.

**Files.** `.github/workflows/ci.yml`, `evaluate.py`, `eval/golden.yaml`.

**Sample status.** The workflow passed on the first push to `main`. Its comparison against a base branch has not yet been exercised by a pull request. The `eval --baseline` command it calls is tested locally (`tests/test_eval.py`).

**Exit test.** Open a pull request that removes refunds from `net_revenue`. CI must fail on the golden step.

## Phase 5. Maintenance

**Build**

1. Point `snapshot.py` at the warehouse catalog. For large warehouses, snapshot schemas in parallel or read from an existing catalog (OpenMetadata, DataHub).
2. Export query history on a schedule and feed it to `mine_joins`. Start with 30 days.
3. Choose a model and wire `LLMDrafter` with your provider. Set a daily spend cap.
4. Mark non-sensitive columns safe for profiling. Everything else stays masked.
5. Schedule the pipeline hourly. It runs on a branch and opens one pull request at a time.
6. Add a webhook so a merged migration queues a gap immediately instead of waiting for the next hour.
7. Decide the auto-merge rule. Suggested start: structure-only additions merge after CI; everything carrying meaning needs an owner.

**Files.** `maintain/`, `.github/workflows/maintain.yml`, `ontology/rejections.yaml`.

**To adapt**

- `jointest.py` thresholds (95% match, no duplicate keys) are starting points. Sparse foreign keys need a lower match rate.
- `extractors.rename_score` uses type and position. Persist value profiles of safe columns between runs to use value overlap as well.

**Sample status.** The pipeline, gap queue, extractors, join test, both drafters, rename and deprecation handling and the pull request body are implemented and tested. The Anthropic adapter (`anthropic_complete`) and the scheduled workflow have not been run. Profiling has a `safe` flag but no registry of which columns are safe.

**Exit tests**

- Add a column in the warehouse. Within one run there is a pull request proposing it, with evidence.
- Reject a proposal and add it to `rejections.yaml`. The next run does not propose it again.
- Put a wrong but frequent join in the query log. The pull request lists it under "Dropped by checks".

## Phase 6. Actions

**Build**

1. Pick one low-risk write that support or operations does many times a day (add a note, tag a record).
2. Write its action file and a connector that calls the owning system's API with a service credential scoped to that operation.
3. Require an idempotency key and pass it through to the source system if it supports one.
4. Add the action to one role's `submit` list. Test in staging with an agent.
5. Add one high-risk action with `risk: high`. Build the approval surface: a Slack message with approve and reject, or a page listing pending approvals. The sample has a CLI command.
6. Set an expiry for pending approvals.

**Files.** `ontology/actions/`, `actions.py`, connectors (the sample's are in `demo_data.py`).

**To adapt**

- Connectors in the sample write to the demo database so effects are visible. Real connectors make HTTP calls and return the source system's response.
- Add per-caller rate limits at the server or gateway.
- Approval expiry and notification are not implemented.

**Sample status.** All gates, dry run, idempotency, approval and re-validation on approval are implemented and tested in `tests/test_actions.py`.

**Exit test.** In staging, an agent completes the low-risk action and the high-risk action (with a person approving). Repeating either call with the same key changes nothing.

## Phase 7. Scale out

**Build**

- Add a second domain by adding files: classes, functions, policies, golden questions.
- Split `schema.yaml` per domain with LinkML imports if the file becomes hard to review.
- If the gap queue backs up, run one pipeline worker per domain. They share the queue.
- Revisit section 13 of the design for what to add next.

**Exit test.** The second domain reaches the first domain's golden-set accuracy with no new components, only new files.

## Roles

| Role | Does |
| --- | --- |
| Platform engineer | Runs the server and pipeline; adapts the executor, snapshot and connectors |
| Data steward (per domain) | Reviews proposed descriptions, joins and renames |
| Metric owner | Approves function definitions |
| Security reviewer | Writes and approves policies and actions |
| Analyst | Owns the golden questions |

## What to measure

| Measure | Source | Healthy direction |
| --- | --- | --- |
| Golden-set accuracy | CI | Up, never down on merge |
| Coverage: share of asked-about objects that are approved | Audit log and ontology | Up |
| Unanswerable rate: `unknown_object` and `unknown_property` errors per 100 calls | Audit log | Down |
| Proposal acceptance rate | Pull requests | Stable; a fall means the drafter or evidence needs work |
| Time to review a proposal | Pull requests | Down |
| Reported problems per week | Gap queue | Down |
| Pending approvals older than a day | Approval table | Zero |

## First two weeks, concretely

1. Choose the domain and owner. Write the golden questions.
2. Run `agent-ontology maintain` against an empty ontology to get a draft schema. Rename, describe and approve what the questions need.
3. Stand up the server with one read-only role. Connect one agent.
4. Run the golden set, fix gaps, repeat until it beats the baseline.
5. Add CI.

Everything after that builds on a system people can already use.
