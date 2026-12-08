"""Interactive local chat with EventRelay for the event in an input file.

    python -m eventrelay.cli                      # uses eventrelay_input.toml
    python -m eventrelay.cli --input other.toml --as staff_neha

Each message goes through the LangGraph conversation turn: rules first, then a
free LLM (if GEMINI_API_KEY or GROQ_API_KEY is set), then keyword fallback.
Type "as <actor>" to switch who you are, e.g. "as staff_neha", "as reporter_guest"
or "as poc_<name>" (the POC closes tickets; without a POC it is "as organizer_demo").
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from .db import scratch_schema
from .event_config import InputError, load_input
from .graph import build_conversation_graph
from .llm import configured_providers
from .router import ConversationService
from .settings import ROOT, load_environment
from .store import EventStore


def make_service(input_path: Path, url: str, schema: str) -> ConversationService:
    """A fresh schema per chat session, so edits to the input file always apply."""
    config = load_input(input_path)
    event = config["event"]
    store = EventStore(url, schema=schema,
                       offer_timeout_seconds=config["timing"]["offer_timeout_seconds"],
                       resolution_timeout_seconds=config["timing"]["resolution_timeout_seconds"])
    store.configure_event(event["event_id"], event["name"], config["departments"], event["locations"],
                          config["crew"], objective=event["objective"], poc_id=event["poc_id"],
                          location_aliases=event["location_aliases"])
    return ConversationService(store, event_id=event["event_id"])


def main():
    parser = argparse.ArgumentParser(description="EventRelay local chat")
    parser.add_argument("--input", default=str(ROOT / "eventrelay_input.toml"))
    parser.add_argument("--as", dest="actor", default="reporter_local")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_environment()
    os.environ.setdefault("EVENTRELAY_DEMO_MODE", "1")
    # A throwaway copy of the schema for this chat; dropped when you exit.
    with scratch_schema("er_chat") as (url, schema):
        try:
            service = make_service(Path(args.input), url, schema)
        except InputError as exc:
            print("Fix the input file first:" + "".join("\n  - " + problem for problem in exc.problems))
            return
        chat(service, args.actor)


def chat(service, actor):
    turn = build_conversation_graph(service)
    providers = [p["name"] for p in configured_providers()]
    print(f"EventRelay — {service.profile()['name']}")
    print("Language understanding: " + (" → ".join(providers) if providers else "keyword rules (no LLM key set)"))
    print(f'Type "as staff_<name>" to act as crew, "as {service.profile()["poc_id"]}" to close tickets as the POC, '
          '"exit" to quit.')
    while True:
        try:
            text = input(f"\n[{actor}] ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if text.casefold() in {"exit", "quit"}:
            break
        if text.casefold().startswith("as "):
            actor = text[3:].strip() or actor
            continue
        if not text:
            continue
        response = turn.invoke({"actor": actor, "text": text})["response"]
        print(f"\nEventRelay ({response.get('interpreted_by')}): " + response["text"])


if __name__ == "__main__":
    main()
