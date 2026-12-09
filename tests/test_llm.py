"""Free LLM chain: Gemini first, Groq second, validated output, safe errors."""

import json
import os
import unittest
from unittest.mock import patch

from eventrelay import llm
from eventrelay.llm import LLMError, extract_intent

CONTEXT = {"categories": ["audio", "cleanup"], "locations": ["Stage"]}
GOOD = json.dumps({"action": "report", "category": "audio", "location": "Stage",
                   "summary": "Microphone is silent", "priority": "normal", "missing_fields": []})


class LLMTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "g", "GROQ_API_KEY": "q"}, clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_gemini_is_tried_first(self):
        calls = []
        with patch.object(llm, "_complete", lambda provider, payload, timeout: calls.append(provider["name"]) or GOOD):
            intent = extract_intent("mic is dead at stage", CONTEXT)
        self.assertEqual(["gemini"], calls)
        self.assertEqual("audio", intent["category"])
        self.assertEqual("gemini", intent["provider"])

    def test_falls_back_to_groq_when_gemini_fails(self):
        def complete(provider, payload, timeout):
            if provider["name"] == "gemini":
                raise LLMError("gemini free-tier limit reached (HTTP 429).")
            return GOOD
        with patch.object(llm, "_complete", complete):
            self.assertEqual("groq", extract_intent("mic is dead", CONTEXT)["provider"])

    def test_all_providers_failing_raises_for_the_guided_form(self):
        with patch.object(llm, "_complete", side_effect=LLMError("down")):
            with self.assertRaises(LLMError):
                extract_intent("mic is dead", CONTEXT)

    def test_category_outside_the_event_is_rejected_then_next_provider_used(self):
        answers = iter([json.dumps({"action": "report", "category": "drinking_water"}), GOOD])
        with patch.object(llm, "_complete", lambda *args: next(answers)):
            self.assertEqual("groq", extract_intent("mic", CONTEXT)["provider"])

    def test_priorities_use_four_levels_and_several_departments_are_checked(self):
        legacy = json.dumps({"action": "report", "category": "audio", "priority": "urgent",
                             "categories": ["audio", "cleanup"]})
        with patch.object(llm, "_complete", lambda *args: legacy):
            intent = extract_intent("mic dead and a spill", CONTEXT)
        self.assertEqual(("high", ["audio", "cleanup"]), (intent["priority"], intent["categories"]))
        unknown = json.dumps({"action": "report", "category": "audio", "categories": ["audio", "power"]})
        with patch.object(llm, "_complete", lambda *args: unknown):
            with self.assertRaises(LLMError):
                extract_intent("mic dead and no power", CONTEXT)
        for bad in ({"categories": [["audio"], "cleanup"]}, {"priority": ["high"]}):
            reply = json.dumps({"action": "report", "category": "audio", **bad})
            with patch.object(llm, "_complete", lambda *args, reply=reply: reply):
                with self.assertRaises(LLMError):
                    extract_intent("mic dead and a spill", CONTEXT)

    def test_fenced_json_is_accepted(self):
        with patch.object(llm, "_complete", lambda *args: "```json\n" + GOOD + "\n```"):
            self.assertEqual("Stage", extract_intent("mic", CONTEXT)["location"])

    def test_no_keys_means_not_available(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GROQ_API_KEY": ""}):
            self.assertFalse(llm.llm_available())
            with self.assertRaises(LLMError):
                extract_intent("mic", CONTEXT)

    def test_model_and_base_url_can_be_overridden(self):
        with patch.dict(os.environ, {"GEMINI_MODEL": "gemini-x", "GROQ_API_KEY": ""}):
            providers = llm.configured_providers()
        self.assertEqual([("gemini", "gemini-x")], [(p["name"], p["model"]) for p in providers])


if __name__ == "__main__":
    unittest.main()
