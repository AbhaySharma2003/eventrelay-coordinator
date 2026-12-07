"""LangGraph orchestration: conversation turns and simulated issue lifecycles."""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from eventrelay import graph as graph_module
from eventrelay.graph import build_conversation_graph, build_lifecycle_graph, run_issue
from eventrelay.llm import LLMError
from eventrelay.router import ConversationService
from eventrelay.store import EventStore


class Clock:
    def __init__(self):
        self.value = time.time()

    def now(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("EVENTRELAY_TEST_TEMP"))
        root = Path(self.temp.name)
        self.clock = Clock()
        self.store = EventStore(root / "events.db", now=self.clock.now, offer_timeout_seconds=60)
        self.store.seed_demo()
        self.service = ConversationService(root / "conversations.db", self.store)
        self.env = patch.dict(os.environ, {"EVENTRELAY_DEMO_MODE": "1", "GEMINI_API_KEY": "", "GROQ_API_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def lifecycle(self, behaviour=None):
        return build_lifecycle_graph(self.service, behaviour or {}, self.clock.advance, 60)

    def case(self, message, outcome="confirm", **extra):
        return {"number": 1, "reporter": "Guest", "reporter_id": "reporter_guest", "message": message,
                "request_id": "case-" + message[:12], "poc_outcome": outcome, **extra}

    # ---- conversation graph -------------------------------------------
    def test_turn_without_llm_uses_keywords(self):
        turn = build_conversation_graph(self.service)
        response = turn.invoke({"actor": "reporter_a", "text": "The microphone is silent at the Stage."})["response"]
        self.assertEqual("keywords", response["interpreted_by"])
        self.assertEqual("audio", response["issue"]["category"])

    def test_turn_with_failing_llm_returns_guided_form_and_dispatches_nobody(self):
        turn = build_conversation_graph(self.service)
        with patch.object(graph_module, "llm_available", return_value=True), \
                patch.object(graph_module, "extract_intent", side_effect=LLMError("all down")):
            response = turn.invoke({"actor": "reporter_a", "text": "Something broke near the stage"})["response"]
        self.assertEqual("llm_failed", response["interpreted_by"])
        self.assertTrue(response["manual_guided"])
        self.assertEqual([], self.store.list_issues("wedding-demo"))

    def test_turn_with_llm_uses_its_intent(self):
        turn = build_conversation_graph(self.service)
        intent = {"action": "report", "category": "power", "location": "Entrance",
                  "summary": "Lights are off", "priority": "medium", "provider": "gemini"}
        with patch.object(graph_module, "llm_available", return_value=True), \
                patch.object(graph_module, "extract_intent", return_value=intent):
            response = turn.invoke({"actor": "reporter_a", "text": "batti chali gayi entrance pe"})["response"]
        self.assertEqual("llm:gemini", response["interpreted_by"])
        self.assertEqual("power", response["issue"]["category"])

    def test_card_json_and_commands_never_call_the_llm(self):
        turn = build_conversation_graph(self.service)
        with patch.object(graph_module, "llm_available", return_value=True), \
                patch.object(graph_module, "extract_intent", side_effect=AssertionError("LLM called")):
            self.assertEqual("rules", turn.invoke({"actor": "a", "text": "help"})["response"]["interpreted_by"])
            card = json.dumps({"action": "status", "issue_id": "ER-00000000"})
            self.assertEqual("card", turn.invoke({"actor": "a", "text": card})["response"]["interpreted_by"])

    # ---- lifecycle graph ----------------------------------------------
    def test_happy_path_forms_the_crew_and_closes_after_the_poc_check(self):
        state = run_issue(self.lifecycle(), self.case("The microphone is silent at the Stage."))
        self.assertEqual("closed", state["outcome"])
        self.assertEqual(["report", "accept crew head offer", "accept crew member offer",
                          "mark resolved (crew head)", "check and close"],
                         [step["action"] for step in state["steps"]])
        issue = self.store.issue(state["issue"]["issue_id"])
        self.assertEqual(["Ravi", "Sara"], [seat["name"] for seat in issue["crew"]])

    def test_a_declining_member_does_not_stop_the_work(self):
        state = run_issue(self.lifecycle({"staff_neha": "decline"}),
                          self.case("Drinking water has run out in the Dining Hall"))
        self.assertEqual("closed", state["outcome"])
        issue = self.store.issue(state["issue"]["issue_id"])
        self.assertEqual(("Arun", 0), (issue["crew_head_name"], issue["members_joined"]))

    def test_a_silent_crew_head_times_out_and_the_ticket_escalates(self):
        state = run_issue(self.lifecycle({"staff_vikram": "no_response"}),
                          self.case("Power is out at the Entrance"))
        self.assertIn("no response to crew head offer (timed out)", [step["action"] for step in state["steps"]])
        self.assertEqual("escalated", state["outcome"])   # Pooja cannot lead in the preset

    def test_a_declining_head_with_no_other_lead_escalates(self):
        state = run_issue(self.lifecycle({"staff_meena": "decline"}),
                          self.case("A spill needs cleanup at the Entrance"))
        self.assertEqual("escalated", state["outcome"])

    def test_poc_reopen_keeps_the_same_ticket_and_crew_head(self):
        state = run_issue(self.lifecycle(), self.case("The microphone is silent at the Stage.", "reopen_once"))
        self.assertEqual("closed", state["outcome"])
        issue = self.store.issue(state["issue"]["issue_id"])
        self.assertEqual((1, "Ravi"), (issue["reopen_count"], issue["crew_head_name"]))
        self.assertEqual(1, len(self.store.list_issues("wedding-demo")))

    def test_unclear_report_uses_supplied_answer(self):
        state = run_issue(self.lifecycle(), self.case("Water on the floor at the Entrance", department_id="cleanup"))
        self.assertEqual("answer clarification", state["steps"][1]["action"])
        self.assertEqual("cleanup", state["issue"]["category"])

    def test_unclear_report_without_answer_stops_for_clarification(self):
        state = run_issue(self.lifecycle(), self.case("Something is wrong"))
        self.assertEqual("needs_clarification", state["outcome"])
        self.assertEqual([], self.store.list_issues("wedding-demo"))

    def test_no_reply_leaves_the_ticket_awaiting_the_poc(self):
        state = run_issue(self.lifecycle(), self.case("The microphone is silent at the Stage.", "no_reply"))
        self.assertEqual("awaiting_poc", state["outcome"])


if __name__ == "__main__":
    unittest.main()
