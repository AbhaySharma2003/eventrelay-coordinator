"""Scratch-schema safety in eventrelay/db.py (no database needed)."""

import pathlib
import re
import unittest
from unittest.mock import patch

from eventrelay import db


class ScratchSchemaTests(unittest.TestCase):
    def test_only_er_scratch_schemas_can_be_created_or_dropped(self):
        for name in ["public", "private", "auth", "extensions", "er_", "ER_RUN_1", "er_run;drop"]:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    db.drop_schema("postgresql://unused", name)
                with self.assertRaises(ValueError):
                    db.create_schema("postgresql://unused", name)

    def test_the_real_migrations_move_into_the_scratch_schema(self):
        script = re.sub(r"--[^\n]*", "", db.migration_script("er_check_1"))
        self.assertIn("er_check_1.fact_ticket", script)
        self.assertIn("er_check_1_private.", script)
        self.assertNotRegex(script.lower(), r"\bpublic\.")
        # The PUBLIC role in grants and revokes is not a schema and stays.
        self.assertRegex(script.lower(), r"from public\b")

    def test_a_reference_the_rewrite_would_miss_stops_the_build(self):
        for sql in ['select * from PUBLIC.fact_ticket;', 'select * from "public"."fact_ticket";',
                    "set search_path = public;", 'alter table "private".x add column y int;']:
            with self.subTest(sql=sql), patch.object(pathlib.Path, "read_text", return_value=sql):
                with self.assertRaises(ValueError):
                    db.migration_script("er_check_1")

    def test_only_labelled_scratch_schemas_older_than_a_day_are_cleaned_up(self):
        now = 1_000_000.0
        day = 24 * 3600
        label = db._SCRATCH_LABEL
        rows = [
            ("er_run_old", f"{label}{now - day - 1:.0f}"),       # left by a killed run
            ("er_run_old_private", f"{label}{now - day - 1:.0f}"),  # dropped with its parent
            ("er_run_new", f"{label}{now - 60:.0f}"),            # still running
            ("er_manual", None),                                 # not ours: no label
            ("er_odd", f"{label}yesterday"),                     # unreadable label
            ("public", f"{label}0"),                             # never a scratch name
        ]
        self.assertEqual(db.stale_scratch_schemas(rows, now), ["er_run_old"])


if __name__ == "__main__":
    unittest.main()
