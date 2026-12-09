# EventRelay Coordinator: project brief for Claude

## What this is
B2B AI coordination for high-operations businesses (chemical plants are the lead use case; events and venues also fit). Someone reports a problem. EventRelay routes it to the right department, offers it to crew in rank order, follows up or escalates, and closes it only after verification. Co-founded by Abhay Sharma and Sibi Selvam. This repo is Abhay's own copy (`AbhaySharma2003/eventrelay-coordinator`). Never push to Sibi's repo.

## Standing decisions
- No Fetch.ai, uAgents, Agentverse or ASI:One. Free resources only.
- Orchestration: LangGraph (`eventrelay/graph.py`). State: `eventrelay/store.py` is the single source of truth.
- LLM: Gemini free tier, then Groq, then the manual guided form (`eventrelay/llm.py`).
- **Telegram is dropped.** We build our own web UI, and **UI/UX is the last step**. Until then, test locally with `python run.py` and `python -m eventrelay.cli`. Remind Abhay about UI/UX once the backend pieces work.
- Database: Supabase (Postgres) replaces local SQLite. The design is in `docs/plans/2026-12-03-supabase-database-design-plan.md`. Founder, client and crew dashboards are SQL views with RLS, not separate tables.
- Crews are formed PER TICKET: one crew head + N crew members (department default, e.g. 3), offered in parallel; each accepts or rejects and rejections roll to the next available person. Work starts as soon as the crew head accepts; crew formation must never block a ticket.
- Metrics are calculated in the database (SQL views; materialized views for heavy founder stats), not in app code. Sample exports of the three views: `docs/plans/2026-12-03-pov-sample-exports.xlsx`.
- Ticket closure: the crew head marks it resolved, then a POC verifies and closes it.

## Workflow
- Plans in `docs/plans/`, lessons in `docs/solutions/` (compound engineering skills: ce-plan, ce-work, ce-code-review, ce-compound).
- `docs/solutions/`: lessons from past problems (bugs, patterns, decisions), one folder per category, each with YAML front matter (`module`, `tags`, `problem_type`). Relevant when working in an area a lesson covers.
- Update `docs/PRODUCT_FLOW.md` with every behaviour change.
- Run tests: `.\.venv\Scripts\python -m unittest discover -s tests -v`
- Windows machine, PowerShell, Python 3.13 venv in `.venv`.
