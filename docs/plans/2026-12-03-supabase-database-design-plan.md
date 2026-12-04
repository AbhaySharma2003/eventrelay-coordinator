---
title: Supabase database design (founder, client, crew views)
type: plan
date: 2026-12-03
status: decided v4 - ready to build (see 2026-12-04-supabase-build-plan.md)
---

# Plan: Supabase database design

## Decisions already made (user-directed, 2026-12-03)
- **Telegram is dropped.** We build our own web UI, and the UI/UX is the LAST step. Until then, test locally with `run.py` and `python -m eventrelay.cli`. Remind the user about UI/UX once everything else runs.
- **Database: Supabase (Postgres).** It replaces the local SQLite in `data/`.
- **The founder view is the master view.** The `clients` table is the founder's list of onboarded businesses. Live numbers per client come from `v_founder_overview`.
- **Positioning:** B2B coordination for high-operations industries (chemical plants first), not weddings.
- **Crews are put together PER TICKET, not fixed teams (v2).** When a ticket is raised, the system automatically picks available people from the department: **one crew head + N crew members** (default 3, set per department). Each person is notified with their role for that ticket and can **accept or reject**. A rejection or no reply means the next available person is offered the same role. The crew head is responsible for resolving the ticket and managing the crew members. The crew head marks it resolved, then the POC verifies and closes it.

## Core principle
Founder, client and crew "POVs" are **views, not separate tables**. Each fact is stored once. Three SQL views plus Supabase Row Level Security (RLS) decide who sees which rows:
- `v_founder_overview`: all clients
- `v_client_dashboard`: only the viewer's `client_id`
- `v_crew_logbook`: only tickets the viewer was offered or worked on

## Tables

| Table | Columns |
|---|---|
| `clients` | id PK, name, sector, size_band, plan, onboarded_at, status |
| `sites` | id PK, client_id FK, name, site_type, environment, city, starts_at, ends_at |
| `site_locations` | site_id FK, name, aliases (jsonb), position |
| `departments` | id PK, client_id FK, name, handles, keywords (jsonb), sla_minutes, **default_crew_size** (crew members per ticket, e.g. 3), offer_timeout_seconds, resolution_timeout_seconds |
| `members` | id PK, client_id FK, department_id FK, auth_user_id, full_name, role (client_admin / poc / worker), **can_lead** (bool: eligible to be a crew head), skills, rank, **availability** (on_shift / off / busy) |
| `tickets` | id PK, client_id, site_id, department_id, raised_by, poc_id, **crew_head_id** (member, set when a head accepts), **crew_size_target**, title, category, location, priority, status, version, created_at, started_at (= crew head accepted; work begins), **crew_formed_at** (metric only: full crew reached, may stay empty), crew_resolved_at, closed_at, sla_due_at, escalated_at, escalation_reason, completion_note, reopen_count, root_cause |
| `ticket_offers` | id PK, ticket_id FK, member_id FK, **offered_role** (crew_head / crew_member), status (offered / accepted / rejected / expired), offered_at, responded_at, reject_reason |
| `ticket_crew` | ticket_id FK, member_id FK, **role** (crew_head / crew_member), joined_at, released_at. The crew for this ticket. Rule: exactly one active crew_head per ticket (partial unique index). |
| `notifications` | id PK, member_id FK, ticket_id FK, type (crew_offer / role_confirmed / reminder / escalation), message, sent_at, read_at. For the web UI later. |
| `ticket_events` | id PK, ticket_id, actor_id, event_type, from_status, to_status, version, details (jsonb), created_at. Append-only log = crew logbook. |
| `ticket_dependencies` | parent_id FK, child_id FK |
| `report_keys` | client_id, reporter_id, key_hash, request_hash, ticket_id (duplicate-safe reporting) |
| `ticket_reviews` | ticket_id FK, reviewer_id FK, rating 1-5, comment |

**Removed in v2:** `crews` and `crew_members` (fixed teams). `ticket_assignments` is renamed to `ticket_crew`, with a role.

## Crew formation flow (what the code does): crew formation must NEVER block work
1. Ticket raised → `tickets` row, status `assigning`.
2. Offer the crew head role to the best available member with `can_lead = true`, and offer the crew member role to N available members AT THE SAME TIME (parallel, not one by one). Notify each person.
3. **Work starts as soon as the crew head accepts.** Status becomes `in_progress` and `started_at` is set. Crew members join as they accept; the head never waits for a full crew.
4. Rejection or no reply in time → offer that same role to the next available person automatically. Missing members never stop the ticket; the crew head can work short-handed or ask for more.
5. No crew head accepts within the head timeout → offer it to the next eligible lead; after N tries, auto-assign or escalate to the POC so a person always owns the ticket.
6. `crew_formed_at` (target size reached) is ONLY a metric for analytics, never a gate.
7. The crew head marks it resolved (`crew_resolved_at`) → the POC verifies and closes it (`closed_at`) or reopens it. The crew is released and becomes available again.

## Store raw data, derive metrics IN THE DATABASE
Never store counts or averages. Calculate them inside Postgres, so dashboards and exports only read finished numbers:
- **Live, per-client or per-crew numbers** (open tickets, today's SLA, crew logbook summaries) → regular SQL views. Always current, and RLS applies automatically.
- **Heavy cross-client founder numbers** (p90 times, sector trends, root-cause rankings) → materialized views refreshed every 5-15 min with `pg_cron`.
- **Deep or one-off analysis** (forecasting, clustering root causes, AI insights) → Python on data pulled from the views, not the raw tables.

Metrics:
- Time to start (head accepted): `started_at - created_at`, the key speed metric
- Time to full crew (metric only): `crew_formed_at - created_at`
- Fix time: `crew_resolved_at - started_at`
- POC verification lag: `closed_at - crew_resolved_at`
- Resolution time: `closed_at - created_at`
- Acceptance and rejection rates per member and per role: from `ticket_offers`
- How often each person leads vs. assists; crew-head success rate (tickets closed without reopen)
- Available workforce now: `members.availability` per department
- SLA breach, reopen and escalation rates, ratings, crew utilization

## Decided questions (2026-12-04)
1. **A ticket needing two departments** (e.g. maintenance + safety) is split into **linked child tickets**, one per department, each with its own crew, SLA and closure, linked through `ticket_dependencies`. No mixed-department crews and no `ticket_departments` table.
2. **`environment`** stays on `sites` and means the site's **operating conditions**: `hazardous` or `standard`. Later it can decide who is allowed to work there.

Build plan: `docs/plans/2026-12-04-supabase-build-plan.md`.

## Next steps
1. ~~Answer the open questions.~~ Done 2026-12-04.
2. Write the Supabase migration: tables, FKs, indexes, the one-crew-head-per-ticket constraint.
3. Create the three views and the RLS policies.
4. Seed demo data (a chemical-plant client).
5. Update `store.py`: replace the "offer to ranked staff one by one" logic with crew formation (one head + N members), behind the same interface, and keep the tests passing.
6. FastAPI service and timers (offer timeouts, SLA checks).
7. Web UI and dashboards come LAST.
