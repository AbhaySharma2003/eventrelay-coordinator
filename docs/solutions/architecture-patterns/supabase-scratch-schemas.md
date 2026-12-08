---
title: Run tests and simulations in throwaway er_* schemas on the shared Supabase project
date: 2026-12-08
category: architecture-patterns
module: eventrelay.db
problem_type: architecture_pattern
component: database
severity: high
applies_when:
  - Code, tests or simulations need a real Postgres but the only database is the live Supabase project that holds client data
  - A new migration is added to supabase/migrations
  - A new entry point (script, CLI, test helper) needs its own database to write to
tags: [supabase, postgres, scratch-schema, test-isolation, migrations, psycopg]
---

# Run tests and simulations in throwaway er_* schemas on the shared Supabase project

## Context

Build step 4b moved `eventrelay/store.py` from SQLite onto Supabase Postgres. The project is free-only and testing happens on Supabase itself, with no local Postgres (decided 2026-12-04 in `docs/plans/2026-12-04-supabase-build-plan.md`). So `run.py`, the chat CLI and the test suite all connect to the same project whose `public` schema holds real client data and the seeded demo client. With SQLite, each run got a fresh file for free. On Postgres, a test that empties tables, or a simulation that writes tickets, would do it to real data unless something keeps it out.

Alternatives considered and not used:
- **A second Supabase project for testing.** It uses up a free-tier project slot, and keeping its schema in step with the live one becomes a manual chore.
- **Supabase branching.** Per Supabase's pricing at the time of writing, branches are billed, which breaks the project's free-only rule.
- **A local Postgres.** Ruled out by the 2026-12-04 decision. CI is planned to use a free `postgres:17` service container, which the same scratch-schema code is meant to serve unchanged (that CI job is not set up yet).

## Guidance

Every run that writes works in its own schema, built from the migrations and dropped at the end (`eventrelay/db.py`):

1. **Build the schema from `supabase/migrations`, not from a dump.** `migration_script(schema)` concatenates every migration file in order and rewrites `public.` to `<schema>.` and `private.` to `<schema>_private.`, plus `schema public` / `schema private` clauses (which catches `alter default privileges ... in schema public`). The `PUBLIC` *role* in grants and revokes is left alone. The copy therefore always matches what the live project was built from, with views, RLS, triggers and checks included.
2. **Fail closed on anything the rewrite missed.** After rewriting, `migration_script` searches for any remaining `public.` / `private.` reference (any case, quoted or not) or a `search_path` naming them, and raises `ValueError` naming the file. A missed reference would run DDL or DML against real data. Comments are stripped before this check: the migration `20261204134648_private_functions_closed_by_default.sql` has a comment containing "executable by PUBLIC." that tripped it.
3. **Only `er_*` names can be created or dropped.** `create_schema` and `drop_schema` call `_check_scratch`, which accepts only `^er_[a-z0-9_]{1,37}$`. `drop_schema` runs `DROP SCHEMA ... CASCADE`, so a typo such as `public` must be impossible, not just unlikely.
4. **Each entry point uses its own prefix and drops on exit.** `scratch_schema("er_run")` in `eventrelay/runner.py`, `scratch_schema("er_chat")` in `eventrelay/cli.py`, and `er_test_<random>` in `tests/pg.py` (dropped via `atexit`). Point the pool at it with `search_path`, set per connection, which is why the URL must be the Supabase *session* pooler: a transaction pooler would lose it.
5. **Label each scratch schema and sweep old ones.** `create_schema` writes a `COMMENT ON SCHEMA` holding its creation time. Before building, it calls `drop_stale_scratch_schemas`, which drops labelled `er_*` schemas older than 24 hours. A run killed hard (no `atexit`, no `finally`) otherwise leaves its schema behind for good. Unlabelled schemas are never touched.
6. **Test-only allowances stay in the test helper.** `tests/pg.py` empties tables between tests with one `TRUNCATE ... RESTART IDENTITY CASCADE` and, only in its own scratch schema, disables the `fact_ticket_event_no_truncate` trigger that protects the append-only event log.

The guards are pinned by `tests/test_db.py`, which needs no database: only `er_*` names pass, the real migrations rewrite with no `public.` left, four reference shapes the rewrite would miss (`PUBLIC.x`, `"public"."x"`, `set search_path = public`, `"private".x`) each stop the build, and only labelled schemas over a day old are swept.

## Why This Matters

The failure mode is silent and permanent: a test that truncates `fact_ticket`, or a simulation that writes tickets, against `public` destroys or pollutes real client data, and nothing about a passing test run would show it. Building from the migrations also tests the migrations themselves on every run, so a migration that fails on a clean database is caught before it is applied anywhere.

The per-schema copy is not free: building it sends all migrations (about 90 KB of SQL) over the network on every run. So the tests build one schema per run and empty it between tests, rather than building one per test.

## When to Apply

- Adding a migration: keep every object schema-qualified as `public.` / `private.` (or inside a `schema public` clause), so the rewrite can move it. Build a scratch schema (or run `tests/test_db.py`) to confirm nothing is left behind.
- Adding a script or tool that writes data for a simulation or demo: wrap it in `scratch_schema("er_<purpose>")` rather than connecting to `public`.
- Writing to `public` on purpose (real onboarding, seeding): use the migration tooling, not these helpers, which refuse non-`er_*` names by design.

## Examples

A new simulation entry point:

```python
import time

from eventrelay.db import scratch_schema
from eventrelay.store import EventStore

with scratch_schema("er_demo") as (url, schema):
    store = EventStore(url, time.time, schema=schema)
    ...  # everything here writes to er_demo_<hex>, dropped on exit
```

What the guards refuse:

```python
db.drop_schema(url, "public")            # ValueError: only er_* scratch schemas are allowed
db.migration_script("er_x")               # ValueError if a migration says PUBLIC.fact_ticket
```

## Related

- [langgraph-orchestrates-store-owns-state](langgraph-orchestrates-store-owns-state.md): the store is the only owner of ticket state, which is what made swapping its database a single-module change.
- `docs/PRODUCT_FLOW.md` section 8 (data) and the "As built" notes for step 4b in `docs/plans/2026-12-04-supabase-build-plan.md`.
