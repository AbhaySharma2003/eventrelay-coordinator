"""Input file validation and the end-to-end "press run"."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eventrelay.event_config import InputError, validate
from eventrelay.runner import run

ROOT = Path(__file__).resolve().parents[1]


def minimal(**changes):
    raw = {"event": {"name": "Expo", "objective": "Fast fixes", "number_of_departments": 1,
                     "locations": ["Hall"]},
           "department": [{"name": "AV", "keywords": ["mic"]}],
           "crew": [{"name": "Asha", "department": "AV"}],
           "issue": [{"message": "mic dead in hall"}]}
    raw.update(changes)
    return raw


class InputValidationTests(unittest.TestCase):
    def problems(self, raw):
        with self.assertRaises(InputError) as caught:
            validate(raw)
        return "\n".join(caught.exception.problems)

    def test_minimal_input_is_valid(self):
        config = validate(minimal())
        self.assertEqual("av", config["departments"][0]["department_id"])
        self.assertEqual({"staff_asha": "accept"}, config["crew_behaviour"])
        self.assertEqual(60, config["timing"]["offer_timeout_seconds"])

    def test_department_count_must_match(self):
        raw = minimal()
        raw["event"]["number_of_departments"] = 3
        self.assertIn("number_of_departments says 3, but 1", self.problems(raw))

    def test_crew_must_belong_to_a_known_department(self):
        self.assertIn('department "Catering" is not one of the departments',
                      self.problems(minimal(crew=[{"name": "Asha", "department": "Catering"}])))

    def test_department_without_crew_is_reported(self):
        raw = minimal(department=[{"name": "AV"}, {"name": "Food"}])
        raw["event"]["number_of_departments"] = 2
        self.assertIn('Department "Food" has no crew members', self.problems(raw))

    def test_bad_crew_response_and_unknown_issue_location(self):
        text = self.problems(minimal(crew=[{"name": "Asha", "department": "AV", "response": "maybe"}],
                                     issue=[{"message": "x", "location": "Roof"}]))
        self.assertIn("response must be one of", text)
        self.assertIn('location "Roof" is not in [event] locations', text)

    def test_duplicate_crew_names_are_rejected(self):
        text = self.problems(minimal(crew=[{"name": "Asha", "department": "AV"},
                                           {"name": "asha", "department": "AV"}]))
        self.assertIn("listed twice", text)


class RunTests(unittest.TestCase):
    def test_full_example_runs_end_to_end(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("EVENTRELAY_TEST_TEMP")) as out, \
                patch.dict(os.environ, {"GEMINI_API_KEY": "", "GROQ_API_KEY": ""}), \
                patch("eventrelay.runner.load_environment"):
            report = run(ROOT / "examples" / "full_wedding_example.toml", out)
            self.assertTrue((Path(out) / "run-report.md").exists())
            saved = json.loads((Path(out) / "run-report.json").read_text(encoding="utf-8"))
        outcomes = [result["outcome"] for result in report["results"]]
        self.assertEqual(["closed", "closed", "closed", "closed", "escalated", "awaiting_confirmation"], outcomes)
        self.assertEqual("Neha", report["results"][0]["issue"]["owner"])      # Arun declined
        self.assertEqual("Pooja", report["results"][3]["issue"]["owner"])     # Vikram timed out
        self.assertEqual("Security", report["results"][4]["issue"]["department"])
        self.assertEqual(len(report["results"]), len(saved["results"]))


if __name__ == "__main__":
    unittest.main()
