"""LangGraph orchestration around the deterministic issue store.

Two graphs:

* ``build_conversation_graph`` handles ONE chat turn:
  interpret (rules, then free LLM, then keyword fallback) -> handle, or
  guided_form when the LLM was needed but failed.

* ``build_lifecycle_graph`` drives ONE issue from report to an end state for a
  simulation run: crew offers answered, the crew head marks it resolved, the
  POC closes or reopens it. Crew and POC behaviour come from the input file.
  In a live deployment these "act" nodes become LangGraph interrupts that wait
  for real people.

``store.py`` stays the single source of truth for issue state. The graphs
decide *what happens next and who acts*. They never change state directly.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from .llm import LLMError, extract_intent, llm_available
from .router import ConversationService, descriptive_intent, local_intent

EXPLICIT_COMMAND = re.compile(
    r"(?:help|roster|tick)|"
    r"(?:done|reopen)\s+ER-[0-9A-F]{8}:[ \t]*\S[^\r\n]*|"
    r"(?:status|accept|decline|start|done|confirm|reopen)(?:\s+ER-[0-9A-F]{8}(?:\s+.*)?)?",
    re.IGNORECASE)


# --------------------------------------------------------------------------
# Conversation graph: one chat turn
# --------------------------------------------------------------------------

class TurnState(TypedDict, total=False):
    actor: str
    text: str
    request_id: str | None
    intent: dict | None
    interpreted_by: str          # card | rules | command | llm:<provider> | keywords | llm_failed
    llm_error: str
    response: dict


def build_conversation_graph(service: ConversationService):
    def interpret(state: TurnState) -> TurnState:
        text = state["text"]
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return {"intent": parsed, "interpreted_by": "card"}
        described = descriptive_intent(text)
        if described is not None:
            return {"intent": described, "interpreted_by": "rules"}
        if EXPLICIT_COMMAND.fullmatch(text.strip()):
            return {"intent": local_intent(text, service.profile()), "interpreted_by": "command"}
        if llm_available():
            try:
                intent = extract_intent(text, service.context(state["actor"]))
                return {"intent": intent, "interpreted_by": "llm:" + intent.get("provider", "?")}
            except LLMError as exc:
                return {"interpreted_by": "llm_failed", "llm_error": str(exc)}
        return {"intent": local_intent(text, service.profile()), "interpreted_by": "keywords"}

    def handle(state: TurnState) -> TurnState:
        response = service.handle(state["actor"], state["text"], intent=state.get("intent"),
                                  request_id=state.get("request_id"))
        return {"response": {**response, "interpreted_by": state["interpreted_by"]}}

    def guided_form(state: TurnState) -> TurnState:
        response = service.guided_report(state["actor"], state["text"], request_id=state.get("request_id"))
        return {"response": {**response, "interpreted_by": "llm_failed",
                             "llm_error": state.get("llm_error", "")}}

    graph = StateGraph(TurnState)
    graph.add_node("interpret", interpret)
    graph.add_node("handle", handle)
    graph.add_node("guided_form", guided_form)
    graph.add_edge(START, "interpret")
    graph.add_conditional_edges("interpret",
                                lambda s: "guided_form" if s["interpreted_by"] == "llm_failed" else "handle",
                                {"handle": "handle", "guided_form": "guided_form"})
    graph.add_edge("handle", END)
    graph.add_edge("guided_form", END)
    return graph.compile()


# --------------------------------------------------------------------------
# Lifecycle graph: one issue, simulated actors
# --------------------------------------------------------------------------

class IssueState(TypedDict, total=False):
    case: dict                   # one [[issue]] entry from the input file
    issue: dict | None           # latest store snapshot
    pending_form: dict | None    # clarification card, when one was asked
    reopened: int
    clarified: bool
    outcome: str
    steps: list


def _step(state: IssueState, actor: str, action: str, response: dict) -> list:
    issue = response.get("issue") or {}
    entry = {"actor": actor, "action": action, "status": issue.get("status", "needs_clarification"),
             "message": response.get("text", "").splitlines()[0] if response.get("text") else ""}
    if response.get("interpreted_by"):
        entry["interpreted_by"] = response["interpreted_by"]
    return [*state.get("steps", []), entry]


def outcome_of(issue: dict | None) -> str:
    """The run outcome: the status, except a ticket nobody would lead is 'escalated'."""
    if issue is None:
        return "needs_clarification"
    if issue["status"] == "forming_crew" and issue["escalated"]:
        return "escalated"
    return issue["status"]


def build_lifecycle_graph(service: ConversationService, crew_behaviour: dict[str, str],
                          advance_clock: Callable[[float], None], offer_timeout: float,
                          poc_name: str = "POC"):
    """crew_behaviour maps staff_id -> accept | decline | no_response."""
    turn = build_conversation_graph(service)
    event_id = service.event_id
    poc_id = service.profile()["poc_id"]

    def say(actor: str, text: str, request_id: str | None = None) -> dict:
        return turn.invoke({"actor": actor, "text": text, "request_id": request_id})["response"]

    def report(state: IssueState) -> IssueState:
        case = state["case"]
        response = say(case["reporter_id"], case["message"], request_id=case["request_id"])
        card = response.get("card") or {}
        return {"issue": response.get("issue"), "steps": _step(state, case["reporter"], "report", response),
                "pending_form": card if card.get("kind") == "form" else None}

    def clarify(state: IssueState) -> IssueState:
        case = state["case"]
        form = state["pending_form"]["payload"]
        answer = {"action": "report", **form["submit_cta"]["selection"]}
        if case.get("department_id"):
            answer["category"] = case["department_id"]
        if case.get("location"):
            answer["location"] = case["location"]
        response = say(case["reporter_id"], json.dumps(answer))
        card = response.get("card") or {}
        return {"issue": response.get("issue"), "clarified": True,
                "steps": _step(state, case["reporter"], "answer clarification", response),
                "pending_form": card if card.get("kind") == "form" else None}

    def crew_decision(state: IssueState) -> IssueState:
        """Everyone with an open offer answers it; silent people time out together."""
        issue_id = state["issue"]["issue_id"]
        steps = state.get("steps", [])
        silent = []
        for offer in state["issue"]["offers"]:
            role = offer["role"].replace("_", " ")
            behaviour = crew_behaviour.get(offer["staff_id"], "accept")
            if behaviour == "no_response":
                silent.append(offer)
                continue
            response = service.staff_response(issue_id, offer["staff_id"], behaviour)
            steps = _step({"steps": steps}, offer["staff_name"], f"{behaviour} {role} offer", response)
        if silent:
            advance_clock(offer_timeout + 1)
            service.store.tick(event_id)
            response = service._render(service.store.issue(issue_id))
            for offer in silent:
                steps = _step({"steps": steps}, offer["staff_name"],
                              f"no response to {offer['role'].replace('_', ' ')} offer (timed out)", response)
        return {"issue": service.store.issue(issue_id), "steps": steps}

    def work(state: IssueState) -> IssueState:
        issue = state["issue"]
        name = issue["crew_head_name"]
        response = say(issue["crew_head_id"], json.dumps({
            "action": "done", "issue_id": issue["issue_id"], "version": issue["version"],
            "note": f"{name} (crew head) reports the work resolved (simulated)."}))
        return {"issue": response["issue"], "steps": _step(state, name, "mark resolved (crew head)", response)}

    def poc_decision(state: IssueState) -> IssueState:
        case = state["case"]
        issue = state["issue"]
        if case["poc_outcome"] == "no_reply":
            return {"outcome": "awaiting_poc"}
        wants_reopen = case["poc_outcome"] == "reopen_once" and not state.get("reopened")
        action = "reopen" if wants_reopen else "confirm"
        payload = {"action": action, "issue_id": issue["issue_id"], "version": issue["version"]}
        if wants_reopen:
            payload["note"] = "The POC found the problem is still there."
        response = say(poc_id, json.dumps(payload))
        return {"issue": response.get("issue"), "reopened": state.get("reopened", 0) + int(wants_reopen),
                "steps": _step(state, poc_name, "reopen" if wants_reopen else "check and close", response)}

    def finish(state: IssueState) -> IssueState:
        if state.get("outcome"):
            return {}
        return {"outcome": outcome_of(state.get("issue"))}

    def next_step(state: IssueState) -> str:
        if state.get("outcome"):
            return "finish"
        issue = state.get("issue")
        if issue is None:
            return "clarify" if state.get("pending_form") and not state.get("clarified") else "finish"
        if issue["offers"] and issue["status"] in ("forming_crew", "in_progress"):
            return "crew_decision"
        return {"in_progress": "work", "awaiting_poc": "poc_decision"}.get(issue["status"], "finish")

    graph = StateGraph(IssueState)
    for name, node in (("report", report), ("clarify", clarify), ("crew_decision", crew_decision),
                       ("work", work), ("poc_decision", poc_decision), ("finish", finish)):
        graph.add_node(name, node)
    # Only the transitions that can really happen are declared, so the drawn
    # graph (graph.get_graph().draw_mermaid()) is an accurate flow diagram.
    allowed = {
        "report": ("clarify", "crew_decision", "finish"),
        "clarify": ("crew_decision", "finish"),
        "crew_decision": ("crew_decision", "work", "finish"),
        "work": ("poc_decision", "finish"),
        "poc_decision": ("crew_decision", "work", "finish"),
    }

    def router_for(targets):
        return lambda state: next_step(state) if next_step(state) in targets else "finish"

    graph.add_edge(START, "report")
    for name, targets in allowed.items():
        graph.add_conditional_edges(name, router_for(targets), {target: target for target in targets})
    graph.add_edge("finish", END)
    return graph.compile()


def run_issue(graph, case: dict[str, Any]) -> IssueState:
    return graph.invoke({"case": case, "steps": [], "reopened": 0}, config={"recursion_limit": 200})
