---
title: Supabase build plan (migration, views, seed, store.py)
type: plan
date: 2026-12-04
status: in progress - steps 1 (star schema v5), 2 (views + RLS) and 3 (seed) done on 2026-12-04; step 4a (crew formation on SQLite) and step 4b (store on Postgres) done on 2026-12-07
design: docs/plans/2026-12-03-supabase-database-design-plan.md
sample: docs/plans/2026-12-03-pov-sample-exports.xlsx
---

# Plan: build the Supabase database

> **Update 2026-12-04:** step 1 was redone as a **star schema** (dimensions `dim_*`, facts `fact_*`) following the Supabase Postgres best-practice rules. Table names in steps 2 to 4 below now map as: clients → `dim_client`, sites → `dim_site`, site_locations → `dim_location`, departments → `dim_department`, members → `dim_member`, tickets → `fact_ticket`, ticket_offers → `fact_crew_offer`, ticket_crew → `fact_crew_assignment`, ticket_events → `fact_ticket_event`, ticket_reviews → `fact_ticket_review`. The current design is in `docs/plans/2026-12-03-supabase-database-design-plan.md` (v5).

Four steps, in order. Each step ends with the tests running and one commit.
Nothing is pushed, and nothing touches a live Supabase project until you say so.

## Decisions this plan makes (from the workbook; change any before approving)
The sample workbook needs a few things the design doc does not spell out yet:

| Gap | Decision in this plan |
|---|---|
| Priority: the workbook uses Low / Medium / High / Critical; the code uses normal / urgent | Four levels everywhere: `low`, `medium`, `high`, `critical`. Default `medium`; the old `urgent` maps to `high`. |
| SLA: the workbook's target hours vary by priority inside one department (Maintenance: 2, 4, 6 h) | New table `department_sla (department_id, priority, target_minutes)`. `tickets.sla_due_at` is set once, when the ticket is created. |
| Reporters: "A. Verma (shift lead)" | Reporters are `members` with role `reporter` plus a `job_title`. `tickets.raised_by` is a member FK. |
| Founder access | Table `founders (auth_user_id)` plus an `is_founder()` function. Only founders can read `v_founder_overview`. |
| Ticket statuses: Forming crew / In progress / Awaiting POC check / Closed | `forming_crew`, `in_progress`, `awaiting_poc`, `closed`, plus `blocked` (a parent waiting on child tickets). Escalation stays a flag (`escalated_at`), not a status. |
| Department and worker summary tables in the workbook | Two extra views: `v_client_department_summary` and `v_crew_worker_summary`, so every table in the workbook has a view behind it. |
| IDs | Text primary keys (`C001`, `M011`, `T-1001`, or app-made `ER-XXXXXXXX`), as the current store uses. `auth_user_id` is a uuid. |
| Chat state (`data/conversations.db`) | Moves to a `conversation_state (actor, client_id, state jsonb)` table, so no SQLite remains. |

## Step 1: migration with tables, keys, indexes and the one-crew-head rule
File: `supabase/migrations/20261204122644_core_schema.sql` (the Supabase CLI layout).
- Every table in the design doc, plus `department_sla`, `founders` and `conversation_state`. Foreign keys use `on delete restrict`, and allowed values are enforced with `check` constraints.
- Rules enforced by the database, not just by the code:
  - **At most one active crew head per ticket:** a partial unique index on `ticket_crew (ticket_id) where role = 'crew_head' and released_at is null`.
  - At most one open crew-head offer per ticket, and one open offer per person per ticket (partial unique indexes on `ticket_offers`).
  - Only a member with `can_lead = true` can join as crew head (enforced by a trigger).
  - `tickets.crew_head_id` must match the active `ticket_crew` head (deferred trigger).
  - `ticket_events` is append-only: a trigger blocks update and delete.
  - Ratings are between 1 and 5. A ticket cannot depend on itself. `environment` is `hazardous` or `standard`.
- Indexes: `tickets (client_id, status, created_at)`, `tickets (department_id, status)`, `ticket_offers (member_id, offered_at)`, `ticket_offers (ticket_id, status)`, `ticket_crew (member_id)`, `members (department_id, availability)`, `ticket_events (ticket_id, created_at)`.
- RLS is switched on for every table in this step. No policies yet, so only the backend service role can read anything until step 2.
- **Check:** apply the migration to an empty Postgres, then run `tests/sql/test_schema.sql`. That file tries every rule above and expects each bad insert to fail.

## Step 2: the views and access rules
Files: `supabase/migrations/20261204132932_views_rls.sql`, then `..._views_rls_tidy`, `..._views_rls_review_fixes` and `..._private_functions_closed_by_default` after review (**done 2026-12-04**; 80 of 80 checks in `tests/sql/test_rls.sql` pass)
- Helper functions in the `private` schema (`security definer`, `stable`, as built): `is_founder()`, `my_member_id()`, `my_client_id()`, `my_admin_client_id()` (set only for `client_admin` and `poc`) and `my_ticket_ids()` (tickets I raised, am POC on, was offered or crewed).
- Read policies:
  - Founders read everything.
  - A `client_admin` or `poc` reads all rows for their client.
  - A `worker` reads tickets they were offered, crewed or raised, their own offers, and the crew, events and reviews of those tickets.
  - A `reporter` reads tickets they raised.
  - The client dashboard and department summary return rows only to founders, admins and POCs. Workers use the crew logbook and worker summary.
- Write policies: none for logged-in users yet. All writes go through the backend with the service key. The web UI gets write rules when the UI is built.
- Views are created `with (security_invoker = true)`, so each view respects the RLS of whoever is reading it:
  - `v_founder_overview`: one row per client, with the 27 columns of the "Founder POV" sheet.
  - `v_client_dashboard`: one row per ticket, with the 30 columns of the "Client POV" sheet.
  - `v_client_department_summary`: the department summary table.
  - `v_crew_logbook`: one row per offer, with the 24 columns of the "Crew POV" sheet.
  - `v_crew_worker_summary`: the worker summary table.
- Columns use the workbook's names and order exactly, so the CSV exports can be compared column for column. The founder p90 times use `percentile_cont`. The design wants a materialized view refreshed by `pg_cron` for this; that waits until real data makes the plain view slow. The plan file will say so.
- **Check:** `tests/sql/test_rls.sql` signs in as a founder, a client admin, a worker and a member of another client (by setting `request.jwt.claims`), and checks the row counts each one gets back.

## Step 3: seed a chemical-plant demo client
File: `supabase/seed.sql` (**done 2026-12-04**, loaded on Supabase; it refuses to run twice)
- Acme Chemicals Ltd (C001), with the Dahej and Taloja plants, five departments, and members M011 to M051 plus the reporters and POCs named in the workbook. It also gets the SLA table and the 12 tickets T-1001 to T-1012, with every offer, crew row and event behind them.
- The timestamps are the workbook's, so `v_client_dashboard` and `v_crew_logbook` should reproduce the Client POV and Crew POV sheets value for value.
- The other four clients (C002 to C005) are seeded only as `clients` rows with sites, departments and members, so the founder view has five rows. Their ticket numbers in the workbook are illustrative and will not match.
- **Check (as built, done 2026-12-04):** `scripts/compare_workbook.py` reads the workbook and writes one SQL query (`output/compare_workbook.sql`) that holds the workbook's values and diffs them against the five views inside the database. Run it through the Supabase connector or SQL editor. It checks every column name and position, every value of C001's tickets, the department summary and the Maintenance logbook and worker summary, and the founder sheet's profile and workforce columns. Result: 1058 cells and 103 column names, **0 unexpected differences, 15 known**:
  - 12 per-person work hours: the views count hours from when each person joined the crew; the workbook used one figure per ticket.
  - 3 open-ticket SLA labels: the workbook was exported while they were inside their SLA ("Pending"); they are now "No (overdue)".
- `scripts/export_views.py` (CSV export) is deferred to step 4b, when Python connects to Supabase with `EVENTRELAY_DATABASE_URL`. Running the comparison in SQL needs no driver or connection string now.
- The founder sheet's ticket numbers for C001 to C005 are illustrative and are not compared. Placeholder crew (`<Dept> crew NN`) fill each department to the workbook's headcount.

## Step 4: crew formation and Supabase in `store.py`
Split into two commits, so the tests pass after each one:

**4a. Behaviour first, still on SQLite** (**done 2026-12-07**; 118 tests pass). Replace "offer to ranked staff one by one" with per-ticket crew formation, keeping the same public methods where they still make sense:
- A new ticket starts as `forming_crew`. At the same moment, the head role goes to the best available `can_lead` member and the member role goes to N available members (`departments.default_crew_size`).
- Work starts when the head accepts: status becomes `in_progress` and `started_at` is set. Members join as they accept, and the ticket never waits for them.
- A rejection or timeout offers the same role to the next available person. After `max_head_attempts` (default 3) with no head, the ticket is escalated to the POC.
- `crew_formed_at` is set when the target size is reached. It is a metric only.
- The crew head marks the ticket resolved (`awaiting_poc`). The POC closes it or reopens it. A reopen increments `reopen_count` and goes back to `in_progress` with the same head. On closure the crew is released.
- A two-department problem becomes a parent ticket in `blocked` plus one child ticket per department.
- Router, graph, CLI, `run.py`, the input TOML (`can_lead`, `crew_size`, `poc`) and `docs/PRODUCT_FLOW.md` are updated to match. Tests about the old one-by-one offer flow and reporter confirmation are rewritten for the new rules. The count may change from 95, and I will list which tests changed and why.
- **As built:**
  - SQLite gains `offers` (one row per role offered to one person, each person at most once per ticket) and `crew` (one seat per acceptance), shaped like `fact_crew_offer` and `fact_crew_assignment`; `attempts` is gone. An old database file is refused with a message to delete it.
  - Statuses `forming_crew` / `in_progress` / `awaiting_poc` / `closed` / `blocked` and priorities `low` / `medium` / `high` / `critical` (`normal` / `urgent` still accepted as `medium` / `high`) now match Supabase.
  - The `start` step is removed; `acknowledge` no longer takes a version, because the open offer is the guard. New offers, members joining and organizer reviews do not bump the ticket version.
  - Member offers go to people who cannot lead first, so leads stay free as backup crew heads. Each deadline check also lets open tickets fill empty roles, so an escalated ticket gets a head offer when a lead becomes free.
  - The input file gains `[event] poc`, `crew_size`, `max_head_attempts`, `can_lead` and `poc_outcome`; the old `reporter_outcome` is refused with a rename message.
  - Tests: `test_store.py` was rewritten around a chemical-plant event (28 tests: formation, rollover, escalation, POC closure, parent tickets, review, configuration). Router, graph and runner tests changed from reporter confirmation and `start` to crew heads and the POC; new tests cover a two-department report, `poc` / `crew_size` / `can_lead` input, and four-level LLM priorities. 95 → 113, then 118 after the code review (the head role keeps going after `max_head_attempts` escalates; a reopen releases crew now busy elsewhere; malformed LLM priorities/categories are refused; priority ordering and input checks tested).
  - Not in 4a: SLA targets (`department_sla`) and notifications, which come with 4b.

**4b. Storage swap to Postgres.** `store.py` talks to Postgres through `psycopg` (free), and the connection string comes from `EVENTRELAY_DATABASE_URL` in `.env`. Transactions use `select ... for update` plus the existing `version` column for optimistic locking. SQLite is removed.
- Tests need a Postgres: on your machine, the URL in `.env`; in GitHub Actions, a free `postgres:17` service container. Each test run uses a throwaway schema.
- **Check:** the full test suite and `python run.py` pass against Postgres.
- **As built (done 2026-12-07):**
  - `eventrelay/db.py` reads `EVENTRELAY_DATABASE_URL`, keeps one small `psycopg_pool` pool per schema (session pooler, no prepared statements, `search_path` set per connection, idle connections pinged before reuse because the pooler drops them), and builds throwaway schemas by running every file in `supabase/migrations/` with `public`/`private` renamed.
  - `store.py` keeps its public methods and talks to the star schema directly (mapping in `docs/PRODUCT_FLOW.md` section 8). Instead of `select ... for update`, each change takes a per-client advisory lock (`pg_advisory_xact_lock`) for the whole transaction; reads run `REPEATABLE READ, READ ONLY`. The DB trigger sets `crew_head_member_id`; the app only writes assignments. Ticket snapshots batch their reads in one pipeline, and the event profile is cached per store.
  - It now also sets `sla_due_at` (from `department_sla`, else `sla_minutes`), the ticket's POC, and writes `notification` rows. Chat memory moved to `conversation_state`; no SQLite remains.
  - Migration `20261207043607_app_store_columns`: `dim_site` objective, synthetic flag, organizer and POC; `fact_ticket` parent flag, resume status, follow-up deadline (with two checks); one offer per person per ticket.
  - `run.py`, the chat CLI and the tests each work in their own `er_*` scratch schema, dropped at the end. Tests skip when no URL is set.
  - Code review fixes (2026-12-08): crew candidates, the roster and history writes each run as one set-based query instead of one query per person; the tick only visits tickets with an empty role; the overview and pending-offer lists skip closed tickets; only `er_*` schemas can be created or dropped, and the build stops if a migration still names `public`/`private`; the pool waits for its first connection and shows the real error on a bad URL. New tests cover notification rows, open-only lists, the busy roster, a missing schema and the scratch-schema guards (`tests/test_db.py`).
  - Hardening (2026-12-08): pooled connections get `statement_timeout` 30 s and `idle_in_transaction_session_timeout` 60 s; scratch schemas carry a creation-time comment and labelled ones older than 24 h are dropped when the next one is built.
  - Results: 123 tests pass against Supabase (about 13 minutes over the network, down from 26 before the review fixes); `python run.py` and `examples/full_wedding_example.toml` run end to end. The GitHub Actions `postgres:17` job is not set up yet.

## What I need from you
1. **Approve or change the decisions table above.**
2. **Testing happens on Supabase itself (decided 2026-12-04, no local Postgres).** Migrations are applied through the Supabase connector and also kept as files in `supabase/migrations/`, so the database can be rebuilt. The SQL checks run through the connector inside a transaction that is rolled back, so the database stays clean. The Python tests in step 4b connect to the same project through `EVENTRELAY_DATABASE_URL` and use their own throwaway schema. In GitHub Actions they use a free `postgres:17` service container.
3. **A dedicated EventRelay Supabase project** (free tier, Mumbai `ap-south-1`). The only project on the connector today is OnePager, which EventRelay must not share. Put `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` and `EVENTRELAY_DATABASE_URL` in `.env` yourself, never in chat.
4. **`pip install psycopg[binary]`** into `.venv` in step 4b, added to `requirements.txt`.

## Out of scope here
FastAPI service, timers (`pg_cron` / APScheduler), notifications delivery and the web UI. UI/UX stays the last step.
