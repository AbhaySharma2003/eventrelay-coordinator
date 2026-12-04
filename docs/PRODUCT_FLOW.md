# EventRelay: How the Product Flows

> A living document. It explains how an event-day problem moves through EventRelay, from the first message to a confirmed closure, and which code is responsible at each step.
> **Keep this file updated** whenever the flow, the states, the components or the rules change. See the [Change log](#change-log) at the bottom.

---

## 1. The product in one paragraph

EventRelay coordinates problems on the day of an event across the departments (crews) working it. Someone reports a problem in plain words, for example "the mic on the main stage keeps cutting out". EventRelay works out **which department** owns it and **where** it is, asking if unsure. It then offers the job to that department's crew members in order and waits for an **explicit acceptance**. It tracks the work and escalates to the organizer when nobody can take the job. It closes the issue **only after the reporter (or organizer) confirms** it is fixed. Delivering a message is never acceptance, and a crew saying "done" is never closure.

---

## 2. How you run it today

```
eventrelay_input.toml  ──►  python run.py  ──►  output/run-report.md  (+ run-report.json)
   (you fill this in)        (press run)         (what happened to every issue)
```

1. **Fill in [eventrelay_input.toml](../eventrelay_input.toml):**
   - the event: name, objective, organizer, locations, and other words people use for those locations
   - the departments: how many, their names, what each handles, and the keywords that point to each
   - the crew members in each department (the first listed is asked first)
   - the issues to test, written the way people would type them
   It ships with one small example (one department, one crew member, one issue). Copy a block to add more. [examples/full_wedding_example.toml](../examples/full_wedding_example.toml) shows every option: 5 departments, 10 crew, 6 issues covering decline, timeout, clarification, reopen and escalation.
2. **Run `python run.py`** (or `python run.py examples/full_wedding_example.toml`).
3. **Read `output/run-report.md`.** For every issue it shows who did what and the final status.

The run is a **simulation of people**, but not of the system:
- Crew replies (`accept` / `decline` / `no_response`) and reporter reactions (`confirm` / `reopen_once` / `no_reply`) come from the input file.
- Time is simulated, so an unanswered offer expires instantly.
- Every issue state change is the real logic in `store.py`.
- Language understanding is real when a free LLM key is set.

If the input file has a mistake, the run stops and lists each problem in plain words, for example "number_of_departments says 3, but 2 [[department]] blocks are filled in."

**Chatting instead of running a batch:** `python -m eventrelay.cli` opens an interactive chat for the same event. Type `as staff_neha` to act as a crew member.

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
                         store.py   (issue state machine + audit history, SQLite for now)
```

| File | Responsibility |
|---|---|
| [event_config.py](../eventrelay/event_config.py) | Reads the TOML input file and checks it. Turns department names into ids (`Hospitality` → `hospitality`) and crew names into `staff_<name>` |
| [graph.py](../eventrelay/graph.py) | Two LangGraph graphs (section 4). Orchestrates the flow and never changes state itself |
| [llm.py](../eventrelay/llm.py) | Calls the free LLMs through their OpenAI-compatible endpoints and validates the answer against the event's departments |
| [router.py](../eventrelay/router.py) | Turns an intent into an action: clarify, report, accept, confirm and so on. Wording, options and keyword routing come from the event |
| [store.py](../eventrelay/store.py) | **The single source of truth.** Events, departments, locations, crew, issues, offers, deadlines, dependencies and history |
| [presets.py](../eventrelay/presets.py) | The built-in synthetic wedding event used by the tests |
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
    report -->|no crew available| finish
    clarify -->|answered| crew_decision
    clarify -->|no answer in input| finish
    crew_decision -->|declined or no response: next crew member| crew_decision
    crew_decision -->|accepted| work
    crew_decision -->|nobody left: escalated| finish
    work -->|start, then done| reporter_decision
    reporter_decision -->|still a problem: same ID, offered again| crew_decision
    reporter_decision -->|confirmed, or no reply| finish
    finish --> stop([outcome])
```

This diagram matches `build_lifecycle_graph(...).get_graph().draw_mermaid()`. The graph declares only these transitions.

Today, the "act" nodes (`crew_decision`, `work`, `reporter_decision`) read behaviour from the input file. **Later**, they become LangGraph *interrupts* that pause and wait for a real crew member or reporter, for example through our own web app, with a checkpointer saving the paused state (section 9).

---

## 5. The issue state machine (`store.py`)

```mermaid
stateDiagram-v2
    [*] --> reported: report()
    reported --> offered: eligible crew found
    reported --> escalated: no eligible crew

    offered --> offered: decline / timeout / unavailable → next crew member
    offered --> escalated: nobody left
    offered --> accepted: offered crew member accepts

    accepted --> in_progress: start
    accepted --> awaiting_confirmation: done
    in_progress --> awaiting_confirmation: done (with a note)

    awaiting_confirmation --> closed: reporter / organizer confirms
    awaiting_confirmation --> reported: reopen → attempts cleared → offered again

    closed --> [*]
```

Any open issue can also be **blocked** while a linked prerequisite issue is open. `resume_status` remembers where to return.

### Rules enforced in code

| Rule | Where |
|---|---|
| A report needs a department and a location **configured for this event**. Otherwise EventRelay asks a clarification question and dispatches nobody | `router.handle` → `_clarify`, `store.report` |
| If a message matches keywords of **two or more departments**, EventRelay asks instead of guessing | `router.local_intent` |
| Crew are offered in **input-file order** within the department (first = primary). Anyone already tried, unavailable, or busy on another active issue is skipped | `store._offer`, `_busy` |
| Only the **currently offered** crew member can accept or decline. Only the **assigned** one can start or finish | `acknowledge`, `start`, `complete` |
| An offer **expires** after `crew_response_minutes` and moves to the next crew member | `store._tick_conn` |
| After acceptance, a **follow-up deadline** (`follow_up_minutes`) applies. When it passes, the issue is flagged for the organizer and the crew member stays responsible | `store._tick_conn` |
| Crew "done" leads to `awaiting_confirmation`, **never to closed** | `complete` |
| Only the **original reporter or the organizer** can confirm or reopen | `confirm` |
| A reopened issue **keeps its ID** and goes through the crew list again from the start | `confirm(resolved=False)` |
| **Optimistic locking**: every change bumps `version`, and a stale button is rejected | `_version`, `_change` |
| **Idempotency**: the same report sent twice creates one issue, and a repeated confirm does not close twice | `report_keys`, `confirm` |
| Every transition is written to `issue_history` (the audit trail) | `_history` |

---

## 6. Actions a person can take (`router.py`)

| Action | Who may do it | Effect |
|---|---|---|
| report (free text or form) | anyone | Clarify, or create an issue and offer it |
| `status ER-…` | reporter / assigned or offered crew / organizer (everyone in demo mode) | Runs the deadline check, then shows the card |
| show open issues | same visibility rules | Overview of up to 20 open issues |
| `accept` / `decline` / `start` / `done` | the crew member concerned. In demo mode, simulated buttons appear | Changes issue state |
| `confirm` / `reopen` | original reporter or organizer | Closes the issue, or reopens it under the same ID |
| `escalate ER-…` | original reporter or organizer | Records an organizer review. Ownership is unchanged and no human is notified |
| `escalate` with no ID | anyone | Queues an unlinked review request `RV-XXXXXXXX` |
| `roster`, `tick` | organizer (anyone in demo mode) | Shows crew availability / runs the deadline check |
| `link ER-A ER-B` | organizer or the assigned crew member | A waits for B |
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

## 8. Data (current: SQLite; planned: Supabase)

`store.py` keeps these tables. Both `run.py` and the chat CLI start from a fresh temporary database each time, so edits to the input file always apply. Nothing is kept between runs yet.

| Table | Holds |
|---|---|
| `events` | name, objective, organizer |
| `departments` | per event: id, name, what it handles, keywords, order |
| `locations` | per event: name, aliases, order |
| `staff` | crew: department, rank (offer order), available |
| `event_settings` | offer and follow-up deadlines |
| `issues` | status, owner, offer, deadlines, version, escalation |
| `attempts` | which crew members were already tried for an issue |
| `issue_history` | every transition (audit trail) |
| `dependencies` | issue A waits for issue B |
| `report_keys` | idempotency for duplicate reports |

> **Supabase: in progress.** The design is decided (`docs/plans/2026-12-03-supabase-database-design-plan.md`, v4) and the build follows `docs/plans/2026-12-04-supabase-build-plan.md`. Step 1 is live on the `eventrelay` Supabase project as a **star schema** (v5): dimension tables `dim_client`, `dim_site`, `dim_location`, `dim_department`, `dim_member`, `dim_date` around fact tables `fact_ticket`, `fact_crew_offer`, `fact_crew_assignment`, `fact_ticket_event`, `fact_ticket_review` (`supabase/migrations/`). Step 2 is live too: the five dashboard views (`v_founder_overview`, `v_client_dashboard`, `v_client_department_summary`, `v_crew_logbook`, `v_crew_worker_summary`) and Row Level Security read rules (founder sees every client; client admin and POC see their client; a worker sees tickets they were offered, crewed or raised; a reporter sees tickets they raised). Step 3 loaded demo data (`supabase/seed.sql`): Acme Chemicals (C001) with the workbook's 12 tickets and their offers, crew, reviews and events, plus four more client profiles. The views reproduce the sample workbook (`scripts/compare_workbook.py`). `store.py` still uses the SQLite tables above until step 4, so the app's behaviour has not changed yet.

---

## 9. What's next (Phase 2)

| Piece | Purpose | Free option |
|---|---|---|
| **Supabase** (schema decided; being built) | Persistent shared database | Supabase free tier |
| **FastAPI** service | One API for the web chat, the bot and the cron ping | open source |
| **Own web UI** (last step; Telegram dropped) | Reporters report; crews get offers with Accept/Decline buttons | free |
| **Web chat** | Report and track issues in a browser; organizer view | served by FastAPI |
| **APScheduler + `/tick` cron ping** | Expire offers and flag overdue jobs in real time | APScheduler + cron-job.org |
| **LangGraph interrupts + checkpointer** | Wait for real people instead of simulated replies | LangGraph (Postgres checkpointer on Supabase) |
| **Hosting** | Run the service online | Render or Google Cloud Run free tier |
| **UI/UX** | Screens for POC users, crew members, and client onboarding | later |

---

## 10. Observations and open questions

- **No automatic recovery from `escalated` (no available crew).** Making a crew member available again does not re-offer waiting issues. The organizer has no chat action for this yet.
- Roster availability changes (`set_availability`) and deadline changes (`configure_timeouts`) exist in the store, but **no chat action exposes them**.
- Escalations and organizer reviews are recorded, but **no human is notified** yet. That arrives with our own web UI and notifications.
- In a run, issues are processed **one after another**, so a crew member is never busy with two issues at once. Concurrent issues will matter once real people are involved.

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
