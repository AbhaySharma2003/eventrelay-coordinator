# EventRelay: How the Product Flows

> A living document. It explains how a reported problem moves through EventRelay, from the first message to a POC-checked closure, and which code is responsible at each step.
> **Keep this file updated** whenever the flow, the states, the components or the rules change. See the [Change log](#change-log) at the bottom.

---

## 1. The product in one paragraph

EventRelay coordinates problems across the departments of a busy operation: a chemical plant, a venue or an event. Someone reports a problem in plain words, for example "the mic on the main stage keeps cutting out". EventRelay works out **which department** owns it and **where** it is, asking if unsure. It then **forms a crew for that ticket**: it offers the **crew-head** role to someone who can lead and the **crew-member** role to N more people, all at the same moment, and waits for each person's **explicit acceptance**. **Work starts as soon as the crew head accepts**; members join as they accept and never hold the ticket up. A rejection or timeout offers that role to the next free person. If no crew head can be found, the ticket is **escalated to the POC** (point of contact). The crew head marks the work resolved, and the ticket closes **only after the POC checks it** (or reopens it). Delivering a message is never acceptance, and a crew head saying "done" is never closure.

---

## 2. How you run it today

```
eventrelay_input.toml  ──►  python run.py  ──►  output/run-report.md  (+ run-report.json)
   (you fill this in)        (press run)         (what happened to every issue)
```

1. **Fill in [eventrelay_input.toml](../eventrelay_input.toml):**
   - the event: name, objective, organizer, the **POC** who checks and closes tickets (optional; the organizer otherwise), locations, and other words people use for those locations
   - the departments: how many, their names, what each handles, the keywords that point to each, and optionally `crew_size` (crew members who join the head, default 3) and `max_head_attempts` (crew-head offers before escalating, default 3)
   - the crew members in each department, in offer order, with `can_lead = true` for those who can be crew head (if nobody in a department has it, the first person listed leads)
   - the issues to test, written the way people would type them
   It ships with one small example (one department, two crew, one issue). Copy a block to add more. [examples/full_wedding_example.toml](../examples/full_wedding_example.toml) shows every option: 5 departments, 13 crew, 6 issues covering a declining crew head, a timeout, clarification, a POC reopen, escalation and a POC who has not replied.
2. **Run `python run.py`** (or `python run.py examples/full_wedding_example.toml`).
3. **Read `output/run-report.md`.** For every issue it shows who did what and the final status.

The run is a **simulation of people**, but not of the system:
- Crew replies (`accept` / `decline` / `no_response`) and the POC's reaction (`poc_outcome`: `confirm` / `reopen_once` / `no_reply`) come from the input file. The old `reporter_outcome` key is refused with a message saying to rename it.
- Time is simulated, so an unanswered offer expires instantly.
- Every issue state change is the real logic in `store.py`.
- Language understanding is real when a free LLM key is set.

If the input file has a mistake, the run stops and lists each problem in plain words, for example "number_of_departments says 3, but 2 [[department]] blocks are filled in."

**Chatting instead of running a batch:** `python -m eventrelay.cli` opens an interactive chat for the same event. Type `as staff_neha` to act as a crew member and `as poc_<name>` to act as the POC. Crew and POC commands need the ticket reference, for example `accept ER-1A2B3C4D`.

---

## 3. Architecture

```
eventrelay_input.toml ─► event_config.py  (read + check the input file)
                              │
                              ▼
run.py / cli.py ─────► graph.py  (LangGraph: decides what happens next and who acts)
                              │
                              ├─► llm.py     (free LLM: Gemini → Groq; suggests intent only)
                              ▼
                         router.py  (conversation: interpret, clarify, authorize, build cards)
                              ▼
                         store.py   (issue state machine + audit history, Postgres on Supabase)
```

| File | Responsibility |
|---|---|
| [event_config.py](../eventrelay/event_config.py) | Reads the TOML input file and checks it. Turns department names into ids (`Hospitality` → `hospitality`) and crew names into `staff_<name>` |
| [graph.py](../eventrelay/graph.py) | Two LangGraph graphs (section 4). Orchestrates the flow and never changes state itself |
| [llm.py](../eventrelay/llm.py) | Calls the free LLMs through their OpenAI-compatible endpoints and validates the answer against the event's departments |
| [router.py](../eventrelay/router.py) | Turns an intent into an action: clarify, report, accept, confirm and so on. Wording, options and keyword routing come from the event |
| [store.py](../eventrelay/store.py) | **The single source of truth.** Events, departments, locations, crew, tickets, offers, crew seats, deadlines, dependencies and history. Forms each ticket's crew |
| [presets.py](../eventrelay/presets.py) | The built-in synthetic wedding event used by the tests (four departments of two people: a crew head and one member each) |
| [runner.py](../eventrelay/runner.py) | Runs every input-file issue through the lifecycle graph and writes the report |

**The one rule across all layers:** the LLM only *suggests* an intent. Code decides identity, authority, routing and state.

---

## 4. The LangGraph flows

### 4a. One message: the conversation graph

```mermaid
graph TD
    start([message]) --> interpret
    interpret -->|understood| handle
    interpret -->|LLM needed but every provider failed| guided_form
    handle --> done([reply + card])
    guided_form --> done
```

`interpret` tries these in order and stops at the first that applies:

| Order | Source | Example | `interpreted_by` |
|---|---|---|---|
| 1 | A card or button click (JSON) | `{"action":"confirm","issue_id":"ER-…"}` | `card` |
| 2 | Fixed rules for help, capability questions, open-issue lists and escalation | "what can you do?" | `rules` |
| 3 | Typed commands | `status ER-1A2B3C4D`, `accept ER-…` | `command` |
| 4 | Free LLM, if a key is set: Gemini, then Groq | "stage pe speaker se awaaz nahi aa rahi" | `llm:gemini` / `llm:groq` |
| 5 | Keyword rules from the input file, used when no LLM key is set | "mic dead at stage" | `keywords` |

If the LLM was needed and **every provider failed**, `guided_form` returns a form to pick the department and location manually. It says clearly that no AI interpretation was used, and nobody is dispatched.

### 4b. One issue: the lifecycle graph (used by `run.py`)

```mermaid
graph TD
    start([issue from input file]) --> report
    report -->|clear| crew_decision
    report -->|unclear dept or location| clarify
    report -->|no crew head free: escalated| finish
    clarify -->|answered| crew_decision
    clarify -->|no answer in input| finish
    crew_decision -->|declines and timeouts: roles offered again| crew_decision
    crew_decision -->|crew head accepted, no offers left open| work
    crew_decision -->|no crew head: escalated to the POC| finish
    work -->|crew head marks it resolved| poc_decision
    poc_decision -->|reopen: same crew head, back to work| work
    poc_decision -->|reopen and new offers are open| crew_decision
    poc_decision -->|closed, or the POC did not reply| finish
    finish --> stop([outcome])
```

This diagram matches `build_lifecycle_graph(...).get_graph().draw_mermaid()`. The graph declares only these transitions.

`crew_decision` answers **every open offer in one round**: each person accepts or declines as the input file says, and everyone set to `no_response` times out together (the simulated clock jumps past the deadline). New offers made after a decline or timeout are answered in the next round.

Today, the "act" nodes (`crew_decision`, `work`, `poc_decision`) read behaviour from the input file. **Later**, they become LangGraph *interrupts* that pause and wait for a real crew member or POC, for example through our own web app, with a checkpointer saving the paused state (section 9).

---

## 5. The ticket state machine (`store.py`)

```mermaid
stateDiagram-v2
    [*] --> forming_crew: report() → crew-head offer + N crew-member offers, in parallel

    forming_crew --> forming_crew: decline / timeout / unavailable → that role offered to the next free person
    forming_crew --> forming_crew: no crew head → escalated to the POC (a flag)
    forming_crew --> in_progress: crew head accepts (work starts)

    in_progress --> in_progress: crew members join as they accept
    in_progress --> awaiting_poc: crew head marks it resolved (done + note)

    awaiting_poc --> closed: POC / organizer closes (crew released)
    awaiting_poc --> in_progress: POC / organizer reopens (same crew head)

    closed --> [*]
```

The status names and labels match Supabase and the sample workbook: Forming crew, In progress, Awaiting POC check, Closed, and Blocked.

**Blocked.** Any open ticket can also be **blocked** while a linked prerequisite ticket is open; `resume_status` remembers where to return. A problem for **two or more departments** becomes a **parent ticket** in `blocked` plus one child ticket per department, each forming its own crew. The parent has no crew of its own and **closes itself when every child is closed**.

### Rules enforced in code

| Rule | Where |
|---|---|
| A report needs a department and a location **configured for this event**. Otherwise EventRelay asks a clarification question and dispatches nobody | `router.handle` → `_clarify`, `store.report` |
| If a message matches keywords of **two or more departments**, EventRelay asks instead of guessing. A card or the LLM can send `categories` (two or more departments) to make a parent ticket on purpose | `router.local_intent`, `store.report` |
| **Crew formation:** the crew-head role goes to the first free person who `can_lead`; the crew-member role goes to `crew_size` more people, people who cannot lead first (so the leads stay free as backup heads). Everyone is asked in input-file order. Anyone unavailable or held by another open ticket (an open offer, or a seat on a ticket still being worked) is skipped. **Each person is offered at most once per ticket** | `store._form_crew`, `_candidate`, `_busy` |
| **Work starts when the crew head accepts** (`in_progress`, `started_at`). Members join as they accept and never block the ticket. `crew_formed_at` is set when the target size is reached; it is a metric only | `store._join` |
| Only the person **holding an offer** can accept or decline it, once. Accepting is guarded by the offer, not the ticket version, because other people answering their own offers change the ticket | `acknowledge` |
| An offer **expires** after `crew_response_minutes`; that role is offered to the next free person. Each deadline check also lets every open ticket fill empty roles, most urgent first | `store._tick_conn` |
| **No crew head** after `max_head_attempts` offers, or nobody free who can lead: the ticket is **escalated to the POC** (`no_crew_head`). It stays `forming_crew`, and the head role keeps going to anyone free who can lead and has not been asked yet, now or at a later check, so the ticket is never stuck. This escalation replaces an earlier review request on the same ticket. A crew head accepting clears it | `store._form_crew` |
| After the crew head accepts, a **follow-up deadline** (`follow_up_minutes`) applies. When it passes, the ticket is flagged for the POC and the crew head stays responsible | `store._tick_conn` |
| Only the **crew head** can mark the work resolved, which leads to `awaiting_poc`, **never to closed**. Open member offers are withdrawn then | `complete` |
| Only the **POC or the organizer** can close or reopen. Closing releases the crew. Reopening keeps the ticket ID and the same crew head, counts `reopen_count`, and refills missing members. Anyone from the crew who took other work while the ticket waited for the POC is released; if that is the crew head, the ticket goes back to `forming_crew` and the head role is offered again | `confirm` |
| A crew is busy only while its ticket is being worked (`forming_crew`, `in_progress`, `blocked`). Once the head marks it resolved, the crew can take new tickets | `_busy` |
| Priorities are `low`, `medium` (default), `high`, `critical`. Older inputs saying `normal` / `urgent` mean `medium` / `high` | `normalise_priority` |
| **Optimistic locking**: changes a card shows (status, crew head, deadlines) bump `version`, and a stale button is rejected. New offers, members joining and organizer reviews do not, so they never make an open card stale | `_version`, `_change` |
| **Idempotency**: the same report sent twice creates one ticket, and a repeated close does not close twice | `report_keys`, `confirm` |
| Every transition is written to `issue_history` (the audit trail) | `_history` |

---

## 6. Actions a person can take (`router.py`)

| Action | Who may do it | Effect |
|---|---|---|
| report (free text or form) | anyone | Clarify, or create a ticket and start forming its crew |
| `status ER-…` | reporter / crew / anyone with an open offer on it / POC / organizer (everyone in demo mode) | Runs the deadline check, then shows the card |
| show open issues | same visibility rules | Overview of up to 20 open tickets with their crew heads |
| `accept` / `decline` | the person holding the offer. In demo mode, simulated buttons appear for every open offer | Joins the crew, or passes the role to the next person |
| `done` | the crew head | Marks the work resolved (`awaiting_poc`) |
| `start` | nobody | Explains that work starts when the crew head accepts |
| `confirm` / `reopen` | the POC or the organizer | Closes the ticket, or reopens it under the same ID and crew head |
| `escalate ER-…` | reporter, POC or organizer | Records an organizer review. The crew is unchanged and no human is notified |
| `escalate` with no ID | anyone | Queues an unlinked review request `RV-XXXXXXXX` |
| `roster`, `tick` | organizer (anyone in demo mode) | Shows crew availability and who can lead / runs the deadline check |
| `link ER-A ER-B` | the crew head of A, the POC or the organizer | A waits for B |
| help, "what can you do?" | anyone | Lists this event's departments and locations |

Replies are text plus a **UI-neutral card**: a `form` (to clarify) or a `detail` (the issue, with action buttons that depend on its status). Our own web UI (built last) will render these cards.

---

## 7. Language understanding (free only)

| Order | Provider | Default model | Set with |
|---|---|---|---|
| 1 | Google Gemini (AI Studio free tier) | `gemini-flash-lite-latest` | `GEMINI_API_KEY`, optionally `GEMINI_MODEL` |
| 2 | Groq (free tier) | `openai/gpt-oss-20b` | `GROQ_API_KEY`, optionally `GROQ_MODEL` |
| 3 | Manual guided form | none | always available |
| no key set | Keyword rules from the input file | none | nothing to set |

- The prompt sends the event's departments (id, name, what they handle) and locations as **data**.
- The answer must use one of this event's department ids, or `unknown`. Anything else is rejected and the next provider is tried.
- Ambiguous messages ("water on the floor": a spill or drinking water?) should come back as `unknown`, which leads to a clarification question.
- Hindi and Hinglish messages are supported by the LLM. The keyword rules handle them only if the words appear in a department's `keywords`, for example `"pani"` or `"awaaz"`.

Free-tier limits change often. Check your real limits in Google AI Studio and the Groq console.

---

## 8. Data (Supabase Postgres)

`store.py` keeps everything in Postgres on Supabase, through `psycopg`. The connection string is `EVENTRELAY_DATABASE_URL` in `.env` (the Supabase **Session pooler**, port 5432; a password with `@`, `#`, `/`, `:`, `?` or `%` must be URL-encoded, e.g. `@` → `%40`). Without it, `run.py`, the chat CLI and the database tests stop or skip with a message saying so.

Real client data lives in the `public` schema. `run.py`, the chat CLI and the tests never touch it: each run builds a throwaway copy of the schema from `supabase/migrations/` (`er_run_…`, `er_chat_…`, `er_test_…`) and drops it at the end, so edits to the input file always apply and nothing is kept between runs. Each copy is labelled with its creation time; a copy left behind by a run that was killed is dropped by the next run once it is a day old. Any single database query is stopped after 30 seconds, and a transaction left open for a minute is ended, so a stuck run cannot hold an event's lock forever.

| App idea | Supabase table |
|---|---|
| event: name, objective, organizer, POC | `dim_client` + its one `dim_site` (code `main`) |
| department: name, what it handles, keywords, `crew_size`, `max_head_attempts`, offer and follow-up deadlines | `dim_department` |
| location and its aliases | `dim_location` |
| crew (rank = offer order, available, `can_lead`); organizer, POC and reporters | `dim_member` (roles `worker`, `client_admin`, `poc`, `reporter`) |
| the ticket: status, crew head, crew size target, milestones, `reopen_count`, deadlines, SLA due time, version, escalation, parent flag | `fact_ticket` |
| one role offered to one person (offered / accepted / rejected / expired / withdrawn) | `fact_crew_offer` |
| one seat per person who accepted | `fact_crew_assignment` (a trigger keeps the ticket's crew head in step) |
| every transition (audit trail, append-only) | `fact_ticket_event` |
| ticket A waits for ticket B; a parent waits for its department tickets | `ticket_dependency` |
| duplicate-report protection | `report_key` |
| chat short-term memory per person | `conversation_state` |
| messages that a person should receive (crew offer, role confirmed, escalation, ticket update) | `notification` (recorded; nobody delivers them until the web UI) |

Each change is one transaction that takes a per-client lock, so two messages about the same event never interleave. A ticket's SLA due time comes from the department's target for its priority (`department_sla`), else the department's `sla_minutes`.

> **Supabase: in progress.** The design is decided (`docs/plans/2026-12-03-supabase-database-design-plan.md`, v4) and the build follows `docs/plans/2026-12-04-supabase-build-plan.md`. Step 1 is live on the `eventrelay` Supabase project as a **star schema** (v5): dimension tables `dim_client`, `dim_site`, `dim_location`, `dim_department`, `dim_member`, `dim_date` around fact tables `fact_ticket`, `fact_crew_offer`, `fact_crew_assignment`, `fact_ticket_event`, `fact_ticket_review` (`supabase/migrations/`). Step 2 is live too: the five dashboard views (`v_founder_overview`, `v_client_dashboard`, `v_client_department_summary`, `v_crew_logbook`, `v_crew_worker_summary`) and Row Level Security read rules (founder sees every client; client admin and POC see their client; a worker sees tickets they were offered, crewed or raised; a reporter sees tickets they raised). Step 3 loaded demo data (`supabase/seed.sql`): Acme Chemicals (C001) with the workbook's 12 tickets and their offers, crew, reviews and events, plus four more client profiles. The views reproduce the sample workbook (`scripts/compare_workbook.py`). Step 4a changed the app's behaviour to per-ticket crews. Step 4b moved `store.py` onto Supabase: the app now reads and writes these tables directly (migration `app_store_columns` added the few columns it needed: site objective, organizer and POC, parent flag, resume status, follow-up deadline, and one offer per person per ticket).

---

## 9. What's next (Phase 2)

| Piece | Purpose | Free option |
|---|---|---|
| **Supabase** (schema, views and the app store on Postgres are built; dashboards and sign-in next) | Persistent shared database | Supabase free tier |
| **FastAPI** service | One API for the web chat, the bot and the cron ping | open source |
| **Own web UI** (last step; Telegram dropped) | Reporters report; crews get offers with Accept/Decline buttons | free |
| **Web chat** | Report and track issues in a browser; organizer view | served by FastAPI |
| **APScheduler + `/tick` cron ping** | Expire offers and flag overdue jobs in real time | APScheduler + cron-job.org |
| **LangGraph interrupts + checkpointer** | Wait for real people instead of simulated replies | LangGraph (Postgres checkpointer on Supabase) |
| **Hosting** | Run the service online | Render or Google Cloud Run free tier |
| **UI/UX** | Screens for POC users, crew members, and client onboarding | later |

---

## 10. Observations and open questions

- **A crew head is never promoted from inside the crew.** If the crew head declines and the only other person who can lead already holds a crew-member offer on the same ticket, the ticket escalates instead of moving that person up. Worth revisiting with real plant rosters.
- **Escalated tickets recover only through the deadline check.** When someone who can lead becomes free, the next `tick` offers them the crew-head role. The POC has no chat action to pick a crew head by hand yet.
- Roster availability changes (`set_availability`) and deadline changes (`configure_timeouts`) exist in the store, but **no chat action exposes them**.
- Escalations, offers and updates are written to the `notification` table, but **no human is notified** yet. Delivery arrives with our own web UI.
- Crew and POC commands need the ticket reference (`accept ER-…`); only the reporter's own last ticket is remembered by the chat.
- **Runs are slow over the internet.** Every step is a round trip to the Supabase pooler (about 30 ms from here), so the full wedding example takes about a minute and the full test suite about a quarter of an hour. A hosted API next to the database will not have this cost.
- In a run, issues are processed **one after another**, so a crew member is never busy with two tickets at once. Concurrent tickets will matter once real people are involved.

---

## Change log

| Date | Change |
|---|---|
| 2026-12-01 | Initial version written from the code at commit `a0da482` (Fetch.ai/ASI:One architecture). |
| 2026-12-01 | **Removed Fetch.ai / uAgents / Agentverse / ASI:One entirely.** Added LangGraph orchestration (`graph.py`), a free LLM chain (Gemini → Groq → guided form, `llm.py`), configurable events (departments, locations, crew and objective now live in the database, not in code), the input file `eventrelay_input.toml` and `run.py`. Old hackathon docs moved to `docs/archive/fetch-ai/`. Supabase schema design is pending discussion. |
| 2026-12-01 | Simplified `eventrelay_input.toml` to one example of each block. The full 6-issue scenario moved to `examples/full_wedding_example.toml`. |
| 2026-12-04 | Supabase design decided (per-ticket crews, linked child tickets for two departments, site environment = hazardous/standard). Build step 1 applied: the core schema on the `eventrelay` Supabase project, with database-enforced rules checked by `tests/sql/test_schema.sql`. No app behaviour change yet. |
| 2026-12-04 | Database redesigned as a **star schema** following the Supabase Postgres best-practice rules: bigint keys with readable codes, a calendar dimension, per-row measures computed by Postgres, a private schema for helper functions, read-only access for signed-in users. 35 of 35 schema checks pass. No app behaviour change yet. |
| 2026-12-04 | Supabase build step 2: the founder, client and crew dashboard views (with the department and worker summaries) and the read rules for who sees what. Views show the sample workbook's columns and labels. After code review, the client dashboard and department summary are limited to founders, client admins and POCs, and new private functions are closed by default. 80 of 80 access checks pass (`tests/sql/test_rls.sql`), plus 36 of 36 schema checks. No app behaviour change yet. |
| 2026-12-04 | Supabase build step 3: demo data seeded (`supabase/seed.sql`, Acme Chemicals C001 plus C002-C005 profiles). `scripts/compare_workbook.py` diffs the five views against the sample workbook inside the database: 1058 cells and 103 column names, 0 unexpected differences (15 known: per-person work hours, and SLA labels of tickets that were still open when the workbook was exported). Dev tools now install from `requirements-dev.txt`. No app behaviour change yet. |
| 2026-12-07 | **Supabase build step 4a: per-ticket crew formation, still on SQLite.** A report now forms a crew: the crew-head role (people with `can_lead`) and `crew_size` crew-member roles are offered in parallel; work starts when the crew head accepts; members never block; a rejection or timeout offers that role to the next free person; no crew head after `max_head_attempts` escalates to the POC while free leads keep being asked; a reopen releases crew who took other work meanwhile. The crew head marks the work resolved and **the POC (or organizer) closes or reopens it**, which replaces reporter confirmation. The `start` step is gone. Two-department problems become a parent ticket plus one child per department. Statuses are now `forming_crew` / `in_progress` / `awaiting_poc` / `closed` / `blocked`; priorities are `low` / `medium` / `high` / `critical`. The input file gains `poc`, `crew_size`, `max_head_attempts`, `can_lead` and `poc_outcome` (which replaces `reporter_outcome`). 118 tests pass. |
| 2026-12-08 | **Supabase build step 4b: the store runs on Postgres (Supabase) through psycopg; SQLite is gone.** The connection string comes from `EVENTRELAY_DATABASE_URL` in `.env` (session pooler). `run.py`, the chat CLI and the tests each build a throwaway `er_*` schema from `supabase/migrations` and drop it afterwards, so real client data in `public` is never touched; only `er_*` schemas can be created or dropped, and the build stops if a migration still names the real schemas. Chat memory now lives in `conversation_state`. Tickets get an SLA due time, and crew offers, role changes, ticket updates and escalations are written as notification rows. A new migration adds the columns the app needs. After code review: fewer round trips to the database (set-based queries, pipelined reads, cached event profile), the overview and pending-offer lists skip closed tickets, the roster shows who is busy, idle pooled connections are checked before reuse, and a wrong database URL fails fast with the real reason. Ticket behaviour is unchanged. 123 tests pass against Supabase. |
| 2026-12-08 | Throwaway database copies left behind by a killed run are now cleaned up after a day, and database queries have time limits (30 s per query, 60 s for an idle open transaction). Lesson recorded in `docs/solutions/architecture-patterns/supabase-scratch-schemas.md`. No ticket behaviour change. 124 tests pass against Supabase. |
