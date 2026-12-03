"""Run every issue in the input file through the LangGraph lifecycle.

Crew and reporter replies are simulated from the input file, and time is
simulated too: an unanswered offer expires instantly instead of after real
minutes. Issue state transitions are real (store.py), and so is the language
understanding when a free LLM key is configured.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import time

from .event_config import load_input
from .graph import build_lifecycle_graph, run_issue
from .llm import configured_providers
from .router import ConversationService
from .settings import ROOT, load_environment
from .store import EventStore

OUTCOME_LABELS = {
    "closed": "Closed (reporter confirmed)",
    "escalated": "Escalated to organizer (no crew accepted)",
    "needs_clarification": "Waiting for clarification",
    "awaiting_confirmation": "Crew finished, waiting for reporter",
    "blocked": "Blocked by another issue",
}


class SimClock:
    def __init__(self):
        self.value = time.time()

    def now(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def run(input_path: str | Path, output_dir: str | Path | None = None) -> dict:
    load_environment()
    config = load_input(input_path)
    previous_mode = os.environ.get("EVENTRELAY_DEMO_MODE")
    os.environ["EVENTRELAY_DEMO_MODE"] = "1"   # crew replies are simulated in a run
    try:
        return _run(config, input_path, output_dir)
    finally:
        if previous_mode is None:
            os.environ.pop("EVENTRELAY_DEMO_MODE", None)
        else:
            os.environ["EVENTRELAY_DEMO_MODE"] = previous_mode


def _run(config, input_path, output_dir) -> dict:
    output = Path(output_dir) if output_dir else ROOT / "output"
    output.mkdir(parents=True, exist_ok=True)
    clock = SimClock()
    event = config["event"]
    timing = config["timing"]
    providers = [p["name"] for p in configured_providers()]

    with tempfile.TemporaryDirectory(prefix="eventrelay_run_") as work:
        store = EventStore(Path(work) / "event.db", now=clock.now,
                           offer_timeout_seconds=timing["offer_timeout_seconds"],
                           resolution_timeout_seconds=timing["resolution_timeout_seconds"])
        store.configure_event(event["event_id"], event["name"], config["departments"], event["locations"],
                              config["crew"], objective=event["objective"],
                              location_aliases=event["location_aliases"])
        service = ConversationService(Path(work) / "conversations.db", store, event_id=event["event_id"])
        graph = build_lifecycle_graph(service, config["crew_behaviour"], clock.advance,
                                      timing["offer_timeout_seconds"])
        names = {d["department_id"]: d["name"] for d in config["departments"]}
        results = []
        for case in config["issues"]:
            state = run_issue(graph, case)
            issue = state.get("issue")
            if issue:
                issue = store.issue(issue["issue_id"])
            results.append({"number": case["number"], "reported_by": case["reporter"], "message": case["message"],
                            "outcome": state.get("outcome", "unknown"), "steps": state.get("steps", []),
                            "issue": _issue_summary(issue, names)})
            clock.advance(5)
        roster = store.roster(event["event_id"])

    report = {"generated_at": datetime.now().isoformat(timespec="seconds"), "input_file": str(input_path),
              "event": event, "departments": config["departments"], "timing": timing,
              "language_understanding": " → ".join(providers + ["guided form"]) if providers
              else "keyword rules only (no GEMINI_API_KEY / GROQ_API_KEY set)",
              "roster": [{"name": r["name"], "department": r["vendor_name"], "role": r["role"],
                          "available": r["available"]} for r in roster],
              "results": results, "totals": _totals(results)}
    (output / "run-report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (output / "run-report.md").write_text(_markdown(report, config), encoding="utf-8")
    report["output_dir"] = str(output)
    return report


def _issue_summary(issue, names):
    if not issue:
        return None
    return {"issue_id": issue["issue_id"], "department": names.get(issue["category"], issue["category"]),
            "category": issue["category"], "location": issue["location"], "priority": issue["priority"],
            "status": issue["status"], "owner": issue["assigned_to_name"], "summary": issue["summary"],
            "escalation_reason": issue["escalation_reason"],
            "history": [{"event": item["event"], "actor": item["actor_id"], "details": item["details"]}
                        for item in issue["history"]]}


def _totals(results):
    totals = {}
    for result in results:
        totals[result["outcome"]] = totals.get(result["outcome"], 0) + 1
    return totals


def _markdown(report, config):
    event = report["event"]
    lines = [f"# EventRelay run: {event['name']}", "",
             f"*Generated {report['generated_at']} from `{Path(report['input_file']).name}`. "
             "Crew and reporter replies are simulated from the input file; issue state changes are real.*", "",
             f"**Objective:** {event['objective']}  ",
             f"**Organizer:** {event['organizer']}  ",
             f"**Locations:** {', '.join(event['locations'])}  ",
             f"**Language understanding:** {report['language_understanding']}  ",
             f"**Crew response deadline:** {report['timing']['offer_timeout_seconds'] // 60 or 1} min · "
             f"**Follow-up deadline:** {report['timing']['resolution_timeout_seconds'] // 60 or 1} min", "",
             f"## Departments ({len(report['departments'])})", "",
             "| Department | Handles | Crew (offer order) |", "|---|---|---|"]
    for department in report["departments"]:
        crew = [f"{m['name']} (" + (config['crew_behaviour'][m['staff_id']].replace('_', ' ')
                                    if m["available"] else "unavailable") + ")"
                for m in config["crew"] if m["department_id"] == department["department_id"]]
        lines.append(f"| {department['name']} | {department['handles'] or '—'} | {', '.join(crew) or '—'} |")
    lines += ["", "## Summary", ""]
    for outcome, count in report["totals"].items():
        lines.append(f"- **{OUTCOME_LABELS.get(outcome, outcome)}:** {count}")
    lines += ["", "## Issues", ""]
    for result in report["results"]:
        issue = result["issue"]
        title = (f"{issue['issue_id']} · {issue['department']} · {issue['location']}" if issue
                 else "not created")
        lines += [f"### {result['number']}. {title}", "",
                  f"> {result['message']}", "",
                  f"- **Reported by:** {result['reported_by']}",
                  f"- **Outcome:** {OUTCOME_LABELS.get(result['outcome'], result['outcome'])}"]
        if issue:
            lines.append(f"- **Owner:** {issue['owner'] or 'nobody accepted'} · **Priority:** {issue['priority']}")
        lines += ["", "| # | Who | Did what | Status after |", "|---|---|---|---|"]
        for number, step in enumerate(result["steps"], start=1):
            how = f" *(understood by {step['interpreted_by']})*" if step.get("interpreted_by") in (
                "keywords", "llm_failed") or str(step.get("interpreted_by", "")).startswith("llm:") else ""
            lines.append(f"| {number} | {step['actor']} | {step['action']}{how} | {step['status'].replace('_', ' ')} |")
        lines.append("")
    return "\n".join(lines)
