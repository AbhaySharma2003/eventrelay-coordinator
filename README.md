# EventRelay

EventRelay coordinates problems across the departments of a busy operation (a chemical plant, a venue, an event). Someone reports a problem in plain words. EventRelay finds the responsible department and location, then forms a crew for that ticket: it offers the crew-head role and N crew-member roles in parallel and waits for each explicit acceptance. Work starts as soon as the crew head accepts; a rejection or timeout passes the role to the next free person. It follows up or escalates to the POC, and closes the ticket only after the POC checks the crew head's fix.

**How it works, step by step:** [docs/PRODUCT_FLOW.md](docs/PRODUCT_FLOW.md)

## Quick start

Requires Python 3.11+ (verified with 3.13).

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python run.py
```

EventRelay stores everything in Supabase (Postgres). Copy `.env.example` to `.env` and set `EVENTRELAY_DATABASE_URL` to your project's **Session pooler** connection string (Supabase > Connect; port 5432). If the password contains `@`, `#`, `/`, `:`, `?` or `%`, URL-encode it (`@` becomes `%40`). Runs and tests use a throwaway copy of the schema and never touch real data.

1. Describe your event in **[eventrelay_input.toml](eventrelay_input.toml)**: objective, locations, departments, crew members and test issues.
2. Run `python run.py`.
3. Open `output/run-report.md`.

To chat with EventRelay interactively instead: `python -m eventrelay.cli`.

## Free language understanding (optional)

Without keys, EventRelay routes messages using the keywords in the input file. For natural language, including Hindi and Hinglish, copy `.env.example` to `.env` and add a free key:

- `GEMINI_API_KEY` from [Google AI Studio](https://aistudio.google.com/apikey) (tried first)
- `GROQ_API_KEY` from the [Groq console](https://console.groq.com/keys) (fallback)

If every provider fails, EventRelay shows a manual form instead of guessing.

## Tests

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

The store, router, graph and runner tests need `EVENTRELAY_DATABASE_URL`; without it they are skipped. Over the internet the full suite takes about a quarter of an hour.

## Project layout

| Path | What it is |
|---|---|
| `eventrelay_input.toml` | The input file you fill in (one simple example) |
| `examples/full_wedding_example.toml` | A full example showing every option |
| `run.py` | Press run: runs the input file and writes the report |
| `eventrelay/store.py` | Issue state machine and audit history (the source of truth) |
| `eventrelay/router.py` | Conversation: interpret, clarify, authorize, build cards |
| `eventrelay/graph.py` | LangGraph orchestration (one message; one issue lifecycle) |
| `eventrelay/llm.py` | Free LLM chain: Gemini, then Groq |
| `eventrelay/event_config.py` | Reads and checks the input file |
| `eventrelay/runner.py` | Runs the issues and writes the report |
| `docs/PRODUCT_FLOW.md` | Living explanation of the product flow |
| `docs/plans/`, `docs/solutions/` | Implementation plans and recorded lessons |
| `docs/archive/fetch-ai/` | The earlier Fetch.ai / ASI:One hackathon version's docs |

## Status

MVP core. Crew and reporter replies in a run are simulated from the input file; issue state changes are real. Next: Supabase database (design in docs/plans/2026-12-03-supabase-database-design-plan.md), a FastAPI service, real-time deadline checks and free-tier hosting. Our own web UI comes last (Telegram dropped). See section 9 of the product flow.
