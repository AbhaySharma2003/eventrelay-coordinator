---
title: Remove Fetch.ai/ASI:One, add LangGraph, free LLMs and an input-file runner
type: refactor
date: 2026-12-01
status: phase-1-complete
---

# Plan: Remove Fetch.ai/ASI:One, add LangGraph, free LLMs and an input-file runner

## Goal

EventRelay should run with no Fetch.ai, uAgents, Agentverse or ASI:One dependency and use only free resources. The user fills in one input file (event objective, departments, crew, issues, locations), presses run, and the workflow runs on that data.

## Decisions (session-settled: user-directed, 2026-12-01)

- **Orchestration:** LangGraph (the user wants it kept for clarity). `store.py` stays the single source of truth for issue state. LangGraph orchestrates *who acts next*.
- **LLM:** free providers only. Gemini (Google AI Studio free tier) first, Groq `openai/gpt-oss-20b` second, then the existing manual guided form. Both are called through the `openai` client with a base URL. No paid models.
- **Database:** Supabase (Postgres) for the MVP, **but the schema design is to be discussed with the user first**. Until then, local SQLite stays.
- **Channels later:** our own web UI (Telegram dropped 2026-12-03; UI is the last step). Hosting on Render or Cloud Run. Timers via APScheduler and a free cron ping. (Phase 2.)
- **Docs:** `docs/PRODUCT_FLOW.md` is updated alongside every change.

## Phase 1 units (this change)

### U1. Generalize the store from the hard-coded wedding to a configured event
Departments, locations and the event objective become per-event data instead of module constants. `seed_demo()` becomes a preset built on the new `configure_event()`. Crew can have any number of members per department, ranked by order.
Tests: existing store tests still pass. A custom event with 3 departments rejects a category from another event.

### U2. Make the router event-driven and UI-neutral
Labels, clarification questions, help text, location aliases and keyword routing come from the event's departments. "ASI" and "wedding" wording is removed. The response `card` stays as a neutral view model (form/detail + actions) that any UI can render.
Tests: existing router tests still pass. A custom event's keywords route correctly.

### U3. Replace ASI1 with a free LLM chain (`llm.py`)
Gemini, then Groq, then raise `LLMError`, which leads to the guided form. The prompt is built from the event's departments and locations. Model output is still validated, and it never grants identity or authority.
Tests: mocked provider success, fallback to the second provider, all fail leads to `LLMError`, invalid category is rejected.

### U4. LangGraph orchestration (`graph.py`)
- `conversation graph`: one chat turn: interpret (rules, then LLM, then fallback), then handle or guided form.
- `lifecycle graph`: drives one issue: report, clarify, crew decision loop, work, reporter decision, done. Crew and reporter behaviour come from the input file (simulation). Later, these nodes become LangGraph interrupts waiting for real people.
Tests: a full lifecycle run reaches closed; decline routes to backup; all-decline escalates; reopen keeps the ID.

### U5. Input file + "press run"
`eventrelay_input.toml` (stdlib `tomllib`, no extra dependency) and `run.py`. Validation explains mistakes in plain words (e.g. number of departments does not match the list). Output: console summary + `output/run-report.md` + `output/run-report.json`.
Tests: the example input runs end to end. Invalid input produces readable errors.

### U6. Remove Fetch.ai/ASI:One
Delete `hosted_runtime.py`, `hosted_state.py`, `fetch_agents.py`, `asi.py`, `build_hosted.py`, `bootstrap.py`, `demo.py`, `hosted/` and their tests. Move Fetch-era docs to `docs/archive/fetch-ai/`. Update requirements, `.env.example`, `.gitignore`, CI and README.

### U7. Docs
Rewrite `docs/PRODUCT_FLOW.md` for the new architecture. Record lessons in `docs/solutions/`.

## Phase 2 (not in this change)

- **Supabase schema design discussion (remind the user)**, then move `store.py` to Postgres.
- FastAPI service (Telegram dropped 2026-12-03; own web UI comes last), APScheduler + `/tick` cron ping, deploy to Render or Cloud Run.
- LangGraph interrupts + checkpointer for real (non-simulated) crew and reporter waits.
- UI/UX for POC users, crew members and client onboarding.

## Phase 1 result (2026-12-01)

U1–U7 done. 95 tests pass (65 original + 30 new). `python run.py` runs the example input end to end: 4 closed, 1 escalated, 1 awaiting confirmation. Real Gemini and Groq calls are **not yet verified**: no API keys were available, and the fallback chain is covered only by mocked tests. Lesson recorded in `docs/solutions/architecture-patterns/langgraph-orchestrates-store-owns-state.md`.
