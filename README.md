# EventRelay

EventRelay coordinates event-day problems across the departments working an event. Someone reports a problem in plain words. EventRelay finds the responsible department and location, offers the job to that department's crew in order, and waits for an explicit acceptance. It follows up or escalates to the organizer, and closes the issue only when the reporter confirms it is fixed.

**How it works, step by step:** [docs/PRODUCT_FLOW.md](docs/PRODUCT_FLOW.md)

## Quick start

Requires Python 3.11+ (verified with 3.13).

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python run.py
```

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
