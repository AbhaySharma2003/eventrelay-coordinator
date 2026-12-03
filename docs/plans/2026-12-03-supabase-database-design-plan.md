---
title: Supabase database design (founder, client, crew views)
type: plan
date: 2026-12-03
status: draft - 3 open questions before migration
---

# Plan: Supabase database design

## Decisions already made (user-directed, 2026-12-03)
- **Telegram is dropped.** We build our own web UI, and the UI/UX is the LAST step. Until then, test locally with `run.py` and `python -m eventrelay.cli`. Remind the user about UI/UX once everything else runs.
- **Database: Supabase (Postgres).** It replaces the local SQLite in `data/` (`eventrelay.db`, `conversations.db`).
- **The founder view is the master view.** It monitors all clients and finds insights across businesses. Clients and crew each get their own analytics or logbook on top of the same data.
- **Positioning:** B2B coordination for high-operations industries (chemical plants as the lead use case), not weddings.

## Core principle
Founder, client and crew "POVs" are **views, not separate tables**. Each fact is stored once in normalized tables. Three SQL views sit on top, and Supabase Row Level Security (RLS) controls which rows each user can see:
- `v_founder_overview`: all clients, everything
- `v_client_dashboard`: only rows where `client_id` is the viewer's client
- `v_crew_logbook`: only tickets and assignments the viewer is part of

## Tables

| Table | Columns |
|---|---|
| `clients` | id PK, name, sector, size_band, plan, onboarded_at, status |
| `sites` | id PK, client_id FK, name, site_type, environment, city, starts_at, ends_at. A plant, venue or one-off event. Replaces `events`. |
| `site_locations` | site_id FK, name, aliases (jsonb), position. Replaces `locations`. |
| `departments` | id PK, client_id FK, name, handles, keywords (jsonb), sla_minutes, offer_timeout_seconds, resolution_timeout_seconds |
| `members` | id PK, client_id FK, department_id FK (home), auth_user_id (Supabase Auth), full_name, role (client_admin / poc / crew_head / crew), rank, status (on_shift / off / busy), skills. Replaces `staff`. |
| `crews` | id PK, department_id FK, head_member_id FK, name |
| `crew_members` | crew_id FK, member_id FK, joined_at |
| `tickets` | id PK, client_id, site_id, department_id, crew_id, raised_by, poc_id, title, category, location, priority, status, version, assigned_to, offered_to, offer_expires_at, created_at, assigned_at, started_at, crew_resolved_at, closed_at, sla_due_at, escalated_at, escalation_reason, completion_note, reopen_count, root_cause. Replaces `issues`. |
| `ticket_offers` | ticket_id FK, member_id FK, status (offered / accepted / declined / expired), offered_at, responded_at. Replaces `attempts`. Gives the offer-acceptance analytics. |
| `ticket_assignments` | ticket_id FK, member_id FK, role_on_ticket, assigned_at, released_at |
| `ticket_events` | id PK, ticket_id, actor_id, event_type, from_status, to_status, version, details (jsonb), created_at. Append-only audit log and crew logbook. Replaces `issue_history`. |
| `ticket_dependencies` | parent_id FK, child_id FK. Kept from the current store. |
| `report_keys` | client_id, reporter_id, key_hash, request_hash, ticket_id. Kept for idempotent (duplicate-safe) reporting. |
| `ticket_reviews` | ticket_id FK, reviewer_id FK, rating 1-5, comment |

Closure flow: the crew head marks the ticket resolved (`crew_resolved_at`). The POC verifies the fix and closes it (`closed_at`).

### Mapping from the current SQLite store (`eventrelay/store.py`)
`events` → `sites` (+ `clients` above it) · `departments` → `departments` · `locations` → `site_locations` · `staff` → `members` · `event_settings` → timeout columns on `departments` · `issues` → `tickets` · `attempts` → `ticket_offers` · `issue_history` → `ticket_events` · `dependencies` → `ticket_dependencies` · `report_keys` → `report_keys`.
`store.py` stays the single source of truth for state transitions. Only its storage backend changes. Keep `version` for optimistic locking.

## Store raw data, derive metrics
Do NOT store counts or averages as columns. Compute them in views, or in materialized views refreshed every few minutes once the data grows.
- Issues raised or resolved per client or department: count over `tickets`
- Resolution time: `closed_at - created_at`
- Time to assign: `assigned_at - created_at`
- Time to first action: `started_at - assigned_at`
- Fix time: `crew_resolved_at - started_at`
- Verification lag (POC): `closed_at - crew_resolved_at`
- Offer acceptance rate and decline-to-backup rate: from `ticket_offers`
- Available crew per department: `members.status` plus open `ticket_assignments`
- SLA breach rate: `closed_at > sla_due_at`
- Reopen rate, escalation rate, rating trend, crew utilization

## Insights each view should support
- **Founder:** volume, resolution %, median and 90th-percentile resolve time, SLA breach, reopen and escalation rates, cut by sector, client size and department. Recurring `category` + `root_cause` patterns across clients point to new problems worth solving.
- **Client:** their tickets, department load, crew utilization, SLA performance, ratings trend.
- **Crew:** their assignments, the event log, their own resolve times, acceptance rate and ratings.

## Open questions (answer before writing the migration)
1. Can one ticket need two departments at once (e.g. maintenance + safety)? If yes, add a `ticket_departments` link table. `ticket_dependencies` may already cover this as linked child tickets.
2. Are crews fixed teams, or assembled per ticket? If per ticket, drop `crews` / `crew_members` and rely on `ticket_offers` + `ticket_assignments`.
3. What does "environment" mean? Currently it is a column on `sites` (operating conditions, e.g. hazardous vs standard).

## Next steps
1. Answer the open questions above.
2. Write the Supabase migration: tables, FKs, indexes on (client_id, status, created_at).
3. Create the three views and the RLS policies.
4. Seed realistic demo data (a chemical-plant client) so the analytics have something to show.
5. Add a Postgres backend to `store.py` behind the same interface, and keep the 95 tests passing.
6. FastAPI service and timers.
7. Web UI and dashboards come LAST.
