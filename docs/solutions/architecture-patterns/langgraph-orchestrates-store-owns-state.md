---
module: eventrelay.graph
tags: [langgraph, state-machine, orchestration, diagrams]
problem_type: architecture_decision
component: graph.py, store.py
root_cause: two candidate sources of truth for issue state
last_updated: 2026-12-08
---

# LangGraph orchestrates; `store.py` owns the issue state

## Context

When LangGraph was added, there were two places that could hold "the issue lifecycle": LangGraph's own state, and the existing state machine in `store.py` (SQLite then; Supabase Postgres since build step 4b, 2026-12-07). `store.py` already enforces versions, idempotency, authorization, deadlines and the audit history.

## Guidance

1. **`store.py` is the only source of truth.** Graph nodes never edit issue state directly. They call the router or service (`service.handle`, `service.staff_response`), which call the store. The graph state holds only a *copy* (`issue` snapshot) plus orchestration data: steps, how many times reopened, pending form.
2. **Route on the stored status.** The next node is chosen from the snapshot's `status` (`forming_crew` or `in_progress` with open offers → crew_decision, `in_progress` → work, `awaiting_poc` → poc_decision, …), not from what a node *meant* to do. If the store rejected an action, the graph still follows reality.
3. **Declare only the transitions that can really happen.** A single shared router with every node in its path map makes `get_graph().draw_mermaid()` connect every node to every other node, which makes the diagram useless. Give each node its own allowed-target list, and send anything unexpected to `finish`.
4. **Simulated actors become interrupts later.** `crew_decision`, `work` and `poc_decision` read behaviour from the input file today. For real people, replace them with LangGraph interrupts plus a checkpointer. The routing does not change.

## Why this matters

Business rules stay in one place: the reopen rules, "resolved is not closed" (the POC closes), and offer expiry each exist once. All 65 store and router tests kept passing unchanged through the LangGraph refactor, and the same rule paid off again in step 4b: moving the store from SQLite to Supabase Postgres changed no graph code. The drawn graph doubles as accurate documentation in `docs/PRODUCT_FLOW.md`.

## When to apply

Whenever a new flow is added (for example, the web UI's actions or organizer actions): add graph nodes that call the service, and route on stored status. Do not add issue fields to graph state.

## Examples

- `eventrelay/graph.py`: `build_lifecycle_graph` with its `allowed` map.
- `tests/test_graph.py`: decline, timeout, escalation, reopen and clarification paths.
- Related: [supabase-scratch-schemas](supabase-scratch-schemas.md) for how runs and tests stay out of real client data on Postgres.
