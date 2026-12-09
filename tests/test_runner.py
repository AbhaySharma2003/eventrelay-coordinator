"""Input file validation and the end-to-end "press run"."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eventrelay.event_config import InputError, validate
from eventrelay.runner import run

from tests.pg import test_database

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

    def test_poc_crew_size_and_can_lead_are_read(self):
        raw = minimal(crew=[{"name": "Asha", "department": "AV", "can_lead": True}],
                      department=[{"name": "AV", "keywords": ["mic"], "crew_size": 2}])
        raw["event"]["poc"] = "Kavita"
        config = validate(raw)
        self.assertEqual("poc_kavita", config["event"]["poc_id"])
        self.assertEqual(2, config["departments"][0]["crew_size"])
        self.assertTrue(config["crew"][0]["can_lead"])
        self.assertIsNone(validate(minimal())["event"]["poc_id"])

    def test_bad_crew_settings_are_reported(self):
        raw = minimal(crew=[{"name": "Asha", "department": "AV", "can_lead": "yes"}],
                      department=[{"name": "AV", "keywords": ["mic"], "max_head_attempts": 0}],
                      issue=[{"message": "x", "poc_outcome": "maybe"}])
        raw["event"]["poc"] = "  "
        text = self.problems(raw)
        self.assertIn("max_head_attempts must be a whole number", text)
        self.assertIn("available and can_lead must be true or false", text)
        self.assertIn("[event] poc must be a person's name", text)
        self.assertIn("poc_outcome must be one of", text)

    def test_bad_crew_size_and_the_old_reporter_outcome_are_explained(self):
        text = self.problems(minimal(department=[{"name": "AV", "crew_size": -1}],
                                     issue=[{"message": "mic dead", "reporter_outcome": "confirm"}]))
        self.assertIn("crew_size must be a whole number", text)
        self.assertIn("reporter_outcome is now poc_outcome", text)

    def test_duplicate_crew_names_are_rejected(self):
        text = self.problems(minimal(crew=[{"name": "Asha", "department": "AV"},
                                           {"name": "asha", "department": "AV"}]))
        self.assertIn("listed twice", text)


class RunTests(unittest.TestCase):
    def test_full_example_runs_end_to_end(self):
        test_database()   # skips the test when no database is configured
        with tempfile.TemporaryDirectory(dir=os.environ.get("EVENTRELAY_TEST_TEMP")) as out, \
                patch.dict(os.environ, {"GEMINI_API_KEY": "", "GROQ_API_KEY": ""}), \
                patch("eventrelay.runner.load_environment"):
            report = run(ROOT / "examples" / "full_wedding_example.toml", out)
            self.assertTrue((Path(out) / "run-report.md").exists())
            saved = json.loads((Path(out) / "run-report.json").read_text(encoding="utf-8"))
        outcomes = [result["outcome"] for result in report["results"]]
        self.assertEqual(["closed", "closed", "closed", "closed", "escalated", "awaiting_poc"], outcomes)
        first = report["results"][0]["issue"]
        self.assertEqual(("Neha", ["Farah"]), (first["crew_head"], first["crew_members"]))  # Arun declined
        self.assertEqual("Pooja", report["results"][3]["issue"]["crew_head"])               # Vikram timed out
        self.assertEqual(1, report["results"][1]["issue"]["reopen_count"])
        self.assertEqual("Security", report["results"][4]["issue"]["department"])
        self.assertEqual(len(report["results"]), len(saved["results"]))


if __name__ == "__main__":
    unittest.main()
