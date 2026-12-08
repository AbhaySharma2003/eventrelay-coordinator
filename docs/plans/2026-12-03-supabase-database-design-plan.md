---
title: Supabase database design (star schema; founder, client, crew views)
type: plan
date: 2026-12-03
updated: 2026-12-04
status: v5 star schema approved; steps 1-2 LIVE on Supabase project eventrelay (ydvoxafrafvwxiwhphnj)
migrations: supabase/migrations/20261204125930_star_schema.sql, supabase/migrations/20261204132932_views_rls.sql, supabase/migrations/20261204133704_views_rls_tidy.sql, supabase/migrations/20261204134356_views_rls_review_fixes.sql, supabase/migrations/20261204134648_private_functions_closed_by_default.sql
checks: tests/sql/test_schema.sql (36 of 36 pass), tests/sql/test_rls.sql (80 of 80 pass)
---

# Plan: Supabase database design

## Decisions already made (user-directed)
- **Telegram is dropped.** We build our own web UI, and the UI/UX is the LAST step. Until then, test locally with `run.py` and `python -m eventrelay.cli`.
- **Database: Supabase (Postgres)**, free tier, Mumbai (`ap-south-1`). It replaces the local SQLite in `data/`.
- **The founder view is the master view.** `dim_client` is the founder's list of onboarded businesses. Live numbers per client come from `v_founder_overview`.
- **Positioning:** B2B coordination for high-operations industries (chemical plants first).
- **Crews are formed PER TICKET (v2):** one crew head + N crew members (default 3, set per department), offered in parallel. Each person accepts or rejects. A rejection or no reply moves that role to the next available person. Work starts when the head accepts. The crew head marks the ticket resolved; the POC verifies and closes it.
- **Two-department problem (2026-12-04):** a parent ticket plus one linked child ticket per department (`ticket_dependency`). Each child has its own crew, SLA and closure.
- **`environment` (2026-12-04):** the site's operating conditions, `hazardous` or `standard`, on `dim_site`. Later it can decide who may work there.
- **Star schema (v5, 2026-12-04):** the tables are organised as dimensions around facts, following the Supabase Postgres best-practice rules (section "Best practices applied").

## Core principle
Founder, client and crew "POVs" are **views, not separate tables**. Each fact is stored once. Views plus Row Level Security (RLS) decide who sees which rows:
- `v_founder_overview`: all clients
- `v_client_dashboard`: only the viewer's client
- `v_crew_logbook`: only tickets the viewer was offered or worked on

## Star schema

```
                         dim_date (calendar)
                               |
   dim_client --- dim_site --- dim_location
        |                         |
   dim_department ------- FACTS ------- dim_member
   (+ department_sla)       |
                 fact_ticket            one row per ticket
                 fact_crew_offer        one row per role offered to a person
                 fact_crew_assignment   one row per person who joined a crew
                 fact_ticket_event      one row per change (append-only)
                 fact_ticket_review     one row per POC rating
```

**Dimensions** describe *who, where and when*. They change rarely.
**Facts** record *what happened*, with timestamps and measures. They grow every day.
Every fact row carries `client_id` plus the key of each dimension it is analysed by, so a dashboard question is one join from fact to dimension.

### Dimensions

| Table | Key | Main columns | Notes |
|---|---|---|---|
| `dim_date` | `date_key` int (20261204) | full_date, year, quarter, month, month_name, week_of_year, day_of_month, day_of_week (1 = Mon), day_name, is_weekend | One row per day, 2024-01-01 to 2035-12-31 (4,383 rows). Lets reports group by week, month or weekday without date maths. |
| `dim_client` | `id` bigint | **code** (C001, unique), name, sector, size_band, plan (starter / pro / enterprise), status (onboarding / active / paused / churned), **timezone** (default Asia/Kolkata), onboarded_on | `timezone` decides which calendar day a ticket belongs to. |
| `dim_site` | `id` bigint | client_id, code, name, site_type (plant / venue / event / warehouse / office / other), **environment** (hazardous / standard), city, starts_at, ends_at | A plant, venue or one-off event. |
| `dim_location` | `id` bigint | client_id, site_id, name, aliases (jsonb list), position | A spot inside a site ("Tank farm"). Name is unique per site. |
| `dim_department` | `id` bigint | client_id, code, name, handles, keywords (jsonb), sla_minutes (fallback), **default_crew_size**, offer_timeout_seconds, resolution_timeout_seconds, **max_head_attempts** | |
| `department_sla` | (department_id, priority) | target_minutes | SLA per department **and** priority (the sample workbook's targets differ by priority). |
| `dim_member` | `id` bigint | client_id, department_id (home), **code** (M011), auth_user_id (Supabase login), full_name, job_title, role (client_admin / poc / worker / reporter), **can_lead**, skills (jsonb), rank, availability (on_shift / off / busy), **is_active** | People who leave are set inactive, never deleted, so their history stays. |
| `founder` | auth_user_id | full_name | EventRelay founders; they see every client. |

### Facts

| Table | Grain (one row = …) | Dimension keys | Measures (computed by Postgres) |
|---|---|---|---|
| `fact_ticket` | one ticket. An "accumulating snapshot": the milestone timestamps fill in as it moves. | client, site, location, department, raised_by_member, poc_member, crew_head_member, created_date_key, closed_date_key | `minutes_to_start`, `minutes_to_full_crew`, `fix_hours`, `poc_verify_minutes`, `resolve_hours`, `sla_met` |
| `fact_crew_offer` | one role offered to one person on one ticket | ticket, client, department, member, offered_date_key | `response_minutes` (also a free-text `note`, step 2) |
| `fact_crew_assignment` | one person on one ticket's crew | ticket, client, department, member, offer, joined_date_key | `hours_on_crew` |
| `fact_ticket_event` | one change to a ticket (append-only audit log = crew logbook) | ticket, client, actor_member, date_key | |
| `fact_ticket_review` | one POC rating of a ticket | ticket, client, reviewer_member, date_key | `rating` 1-5 |

`fact_ticket` also holds the ticket's descriptive fields: **ref** (T-1001 or ER-XXXXXXXX, unique), title, category, root_cause, completion_note, escalation_reason, priority (low / medium / high / critical), status (forming_crew / in_progress / awaiting_poc / closed / blocked), version (optimistic locking), crew_size_target, reopen_count, and the milestones created_at, started_at, crew_formed_at, crew_resolved_at, closed_at, sla_due_at, escalated_at.

### Supporting tables (operational, not analysed)

| Table | Key | Purpose |
|---|---|---|
| `ticket_dependency` | (parent_ticket_id, child_ticket_id) | Parent and child tickets (two-department problems). Both must belong to the same client. |
| `report_key` | (client_id, reporter_key, key_hash) | Duplicate-safe reporting: the same request from the same reporter maps to one ticket. |
| `notification` | id | Messages for the future web UI (crew_offer, role_confirmed, reminder, escalation, ticket_update). |
| `conversation_state` | (client_id, actor) | Chat short-term memory (replaces `data/conversations.db`). |

## Rules the database enforces
- **One active crew head per ticket** (partial unique index). A released head does not count, so a hand-over works.
- One open crew-head offer per ticket; one open offer per person per ticket; one active crew seat per person per ticket; one crew seat per accepted offer (step 2).
- Offers and crew seats only go to **active workers of the ticket's department**; the crew-head role needs `can_lead` (trigger).
- `fact_ticket.crew_head_member_id` is filled in automatically from `fact_crew_assignment`, and cannot be set by hand.
- **Client lock:** every link between client data is a two-column foreign key that includes `client_id`, so one client's ticket can never point at another client's site, location, department, member or ticket.
- Status rules: `awaiting_poc` needs `crew_resolved_at`; `closed` needs `closed_at` (and vice versa); `in_progress` needs `started_at`.
- `fact_ticket_event` is append-only (update, delete and truncate are blocked).
- Computed measures cannot be written by hand.
- Date keys are filled automatically from timestamps, in the client's time zone.

## Best practices applied (Supabase Postgres best-practices skill)
| Rule | How it is applied |
|---|---|
| Primary keys | `bigint generated always as identity` surrogate keys. Human codes (`code`, `ref`) are separate unique columns, so a code can be corrected without breaking links. |
| Data types | `text` (no varchar limits), `text` + check constraints for fixed lists, `timestamptz` for every moment, `numeric` for measures, `boolean` for flags, `jsonb` for flexible lists, `uuid` only for Supabase logins. |
| Index every foreign key | Every FK has an index with its columns leading (verified: 0 missing). |
| Composite indexes | Equality columns first, range last, e.g. `fact_ticket (client_id, status, created_at)`. |
| Partial indexes | Open tickets (`status <> 'closed'`), pending offers (`status = 'offered'`), on-shift workers, unread notifications. |
| Lowercase identifiers | All snake_case, unquoted. |
| RLS | Enabled on all 17 tables, with read policies (step 2) on 15 of them. Policies wrap `auth.uid()` as `(select auth.uid())` and call `security definer` helper functions in `private`, also wrapped in `(select ...)` so they run once per query. `report_key` and `conversation_state` are backend-only (no policy, no grant). |
| Least privilege | `anon` (signed out): no table access. `authenticated`: read-only (rows filtered by RLS). All writes go through the backend's `service_role`. |
| Private schema | Trigger and helper functions live in `private`, which the API does not expose, with `search_path = ''` and EXECUTE revoked from API roles. Signed-in users can use the schema (the RLS helpers need it), so new functions made by `postgres` start with no EXECUTE for PUBLIC (a global default privilege); each helper is granted on purpose. |
| Partitioning | Not used: it only pays off around 100M+ rows. `fact_ticket_event` is the first candidate if it ever gets there. |
| Queue claiming (step 4) | Crew-formation code will claim offers with `select … for update skip locked` and keep transactions short. |

## Views (step 2, live)
Every view is `security_invoker = true`, so it runs with the reader's rights and the RLS rules below decide which rows feed it. The workbook's columns come first, with the workbook's names, order and labels ("High", "Closed", "Awaiting POC check", "Yes"). Extra filter columns are appended at the end.

| View | One row per | Workbook sheet | Extra columns |
|---|---|---|---|
| `v_founder_overview` | client | Founder POV (27 columns) | none. Returns rows only to founders and the backend. |
| `v_client_dashboard` | ticket | Client POV (30 columns) | none. Returns rows only to founders, the client's admins and POCs, and the backend. |
| `v_client_department_summary` | department | Client POV, department summary | `client_id`. Same readers as the dashboard. |
| `v_crew_logbook` | crew offer | Crew POV (24 columns) | `client_id`, `department` |
| `v_crew_worker_summary` | worker with at least one offer | Crew POV, worker summary | `client_id`, `department` |

How the trickier columns are worked out:
- **Crew head** (`crew_head_id`, `ticket_crew_head`): the active head, or the last head once closure has released the crew.
- **crew_form_min**: `minutes_to_full_crew`, i.e. raised until the target crew size was reached. The time to start work (`minutes_to_start`) stays on `fact_ticket`.
- **sla_met**: `Yes` / `No` once closed; while open, `No (overdue)` after `sla_due_at`, else `Pending`.
- **work_hrs** (logbook) and **total_work_hrs** (worker summary): per person, from joining the crew until the crew resolved the ticket (or until that person was released, if earlier). The sample workbook used one figure per ticket (crew formed until resolved); per person is fairer to people who joined late. Step 4 must clear `crew_resolved_at` when a POC reopens a ticket, or reopened work would show a stale figure.
- **Rates** are rounded to 4 decimals, averages to 2, ratings to 1 (per ticket) or 2 (averages).
- **acceptance / offer_accept_rate**: accepted divided by (accepted + rejected + expired). Pending and withdrawn offers do not count.
- **log_id** is the offer's id. The step-3 seed sets the ids to 2001 onwards so they line up with the workbook's L-2001.

## Who sees what (RLS read rules, step 2, live)
| Reader | Sees |
|---|---|
| Founder (`founder` table) | Everything, all clients. The only reader of `v_founder_overview`. |
| Client admin, POC | Every row of their own client, and the two management views (`v_client_dashboard`, `v_client_department_summary`). |
| Worker | Tickets they were offered, crewed or raised; **their own** offers (reject reasons are private); the crew, events and ratings of those tickets; their notifications. Their own lines in `v_crew_logbook` and `v_crew_worker_summary`. Not the management views: under their rights those would show partial counts. |
| Reporter | Tickets they raised, plus the crew, events and ratings of those tickets. |
| Any active member | Their client's sites, locations, departments, SLA targets and staff list. |
| Signed in, but not a founder or active member | Only the calendar (`dim_date`). |
| Signed out (`anon`) | Nothing. |
| Backend (`service_role`) | Everything; it is the only writer. |

A member set inactive loses access at once. Signed-in users can never write, whether to a table or through a view.

Rules for step 4 (from the step-2 review):
- Never record offer responses as actor-attributed rows in `fact_ticket_event` (for example "W3 declined"): workers on the ticket can read its events, and a reject is private to the person. Offer responses live only in `fact_crew_offer`.
- `v_crew_logbook` is built from offers, so a crew seat added without an offer (`offer_id` null) does not appear there. Always create the seat from an accepted offer.
- A seat can only come from one offer (unique index), so a hand-over makes a new offer first.

## Store raw data, derive metrics IN THE DATABASE
- **Per-row measures** (minutes to start, fix hours, response minutes, SLA met) are **stored generated columns** on the fact tables. Postgres computes them from the timestamps, so they can never be stale or wrong.
- **Counts, averages, rates, percentiles** are never stored. Regular views compute live per-client and per-crew numbers (RLS applies). Heavy cross-client founder numbers move to materialized views refreshed by `pg_cron` once data grows.
- **Deep analysis** (forecasting, clustering root causes, AI insights) runs in Python on data pulled from the views.

Metrics:
- Time to start (head accepted): `minutes_to_start`, the key speed metric
- Time to full crew (metric only): `minutes_to_full_crew`
- Fix time: `fix_hours`; POC verification lag: `poc_verify_minutes`; resolution time: `resolve_hours`
- Acceptance and rejection rates per member and role: `fact_crew_offer`
- Lead vs assist counts, crew-head success rate: `fact_crew_assignment` + `fact_ticket.reopen_count`
- Available workforce now: `dim_member.availability`
- SLA breach (`sla_met`), reopen, escalation rates, ratings, crew utilisation; any of these by day, week, month or weekday through `dim_date`

## Crew formation flow (crew formation must NEVER block work)
1. A problem is reported → `fact_ticket` row, status `forming_crew`, `sla_due_at` from `department_sla`, an event in `fact_ticket_event`.
2. At the same moment: the crew-head role is offered to the best available `can_lead` worker, and the crew-member role to N available workers (`fact_crew_offer`, one row each). Each gets a `notification`.
3. **Work starts as soon as the head accepts:** a `fact_crew_assignment` row (crew_head) is added; the database fills `crew_head_member_id`; status `in_progress`, `started_at` set.
4. Members join as they accept (more assignment rows). A rejection or timeout marks the offer `rejected` / `expired` and the same role is offered to the next available person.
5. No head after `max_head_attempts` → escalate to the POC (`escalated_at`), so a person always owns the ticket.
6. Target crew size reached → `crew_formed_at` (metric only, never a gate).
7. The crew head marks it resolved (`crew_resolved_at`, status `awaiting_poc`). The POC closes it (`closed_at`, status `closed`) and may rate it (`fact_ticket_review`), or reopens it (`reopen_count` + 1, back to `in_progress`). The crew is released (`released_at`).
8. A two-department problem: the parent ticket is `blocked`; each child ticket runs steps 1-7 in its own department; the parent closes when all children are closed.

## History
- v1-v4 (2026-12-03/04): normalized design; v4 core schema applied as migration `20261204122644_core_schema` (no data).
- **v5 (2026-12-04): star schema** applied as migration `20261204125930_star_schema`, which replaced the v4 tables (they held no rows).
- **Step 2 (2026-12-04):** views and RLS read rules applied as migration `20261204132932_views_rls`. It also adds `fact_crew_offer.note` and a one-seat-per-offer unique index. Migration `20261204133704_views_rls_tidy` (after review) adds a `ticket_dependency (client_id)` index and moves the ticket status labels into one function, `private.ticket_status_label`, which both views use. Migration `20261204134356_views_rls_review_fixes` (after the full code review) limits `v_client_dashboard` and `v_client_department_summary` to founders, admins and POCs. Migration `20261204134648_private_functions_closed_by_default` makes new functions closed by default. The review-fix migration tried a schema-level revoke first, which Postgres ignores, so the follow-up revokes globally.

- **Step 3 (2026-12-04):** `supabase/seed.sql` loads Acme Chemicals (C001) from the sample workbook: 12 tickets, offers 2001-2045, crew, reviews, events and notifications, plus C002-C005 profiles and workforce. `scripts/compare_workbook.py` diffs the views against the workbook in SQL: 0 unexpected differences across 1058 cells (15 known: per-person work hours and open-ticket SLA labels).
- **Step 4a (2026-12-07):** the app now forms a crew per ticket on SQLite, with tables shaped like `fact_crew_offer` and `fact_crew_assignment`, the same statuses and four priorities. The crew head marks it resolved and the POC closes it. No database change on Supabase.
- **Step 4b (2026-12-07):** `store.py` now runs on Supabase. Migration `20261207043607_app_store_columns` adds what the app needs: `dim_site.objective`, `is_synthetic`, `organizer_member_id`, `poc_member_id`; `fact_ticket.is_parent`, `resume_status`, `follow_up_due_at` (a parent has no crew; a resume status only while blocked); and one offer per person per ticket. SQLite is gone.

## Next steps
1. ~~Answer the open questions.~~ Done.
2. ~~Write the Supabase migration.~~ Done (v5 star schema, 35 of 35 checks pass).
3. ~~Step 2: the founder, client and crew views (plus the department and worker summaries) and the RLS read policies.~~ Done (80 of 80 access checks pass).
4. ~~Step 3: seed the Acme Chemicals demo client from the sample workbook.~~ Done (views match the workbook).
5. Step 4: crew formation in `store.py` (**4a and 4b done 2026-12-07**; the app now runs on Supabase).
6. FastAPI service and timers (offer timeouts, SLA checks).
7. Web UI and dashboards come LAST.
