"""Checks for scripts/compare_workbook.py: reading the sample workbook and building the diff query."""

import datetime as dt
import importlib.util
import json
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("compare_workbook", ROOT / "scripts" / "compare_workbook.py")
compare = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = compare  # dataclasses look the module up while the class is built
_spec.loader.exec_module(compare)


class ReadWorkbookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tables = {t.table.view: t for t in compare.read_workbook(compare.DEFAULT_WORKBOOK)}

    def test_finds_all_five_tables_with_their_rows_and_columns(self):
        shape = {view: (len(t.rows), len(t.header)) for view, t in self.tables.items()}
        self.assertEqual(shape, {
            "v_founder_overview": (5, 27),
            "v_client_dashboard": (12, 30),
            "v_client_department_summary": (5, 10),
            "v_crew_logbook": (21, 24),
            "v_crew_worker_summary": (7, 12),
        })

    def test_formula_markers_are_stripped_from_column_names(self):
        self.assertIn("open_tickets", self.tables["v_founder_overview"].header)
        self.assertIn("sla_due_at", self.tables["v_client_dashboard"].header)
        self.assertFalse(any("*" in col for t in self.tables.values() for col in t.header))

    def test_stops_before_the_total_row_and_the_next_table(self):
        founder_keys = [row["client_id"] for row in self.tables["v_founder_overview"].rows]
        self.assertEqual(founder_keys, ["C001", "C002", "C003", "C004", "C005"])
        self.assertEqual(self.tables["v_client_dashboard"].rows[-1]["ticket_id"], "T-1012")
        self.assertEqual(self.tables["v_crew_logbook"].rows[-1]["log_id"], "L-2021")


class NormaliseTests(unittest.TestCase):
    def test_logbook_ids_become_offer_ids(self):
        self.assertEqual(compare.normalise("log_id", "L-2001"), 2001)
        log_table = next(t for t in compare.TABLES if t.key == "log_id")
        self.assertEqual(compare.row_key(log_table, "L-2001"), "2001")

    def test_dates_and_timestamps(self):
        self.assertEqual(compare.normalise("onboarded_on", dt.datetime(2026, 11, 15)), "2026-11-15")
        self.assertEqual(compare.normalise("raised_at", dt.datetime(2026, 12, 1, 8, 12)), "2026-12-01 08:12:00")

    def test_other_values_pass_through(self):
        self.assertEqual(compare.normalise("rating", 5), 5)
        self.assertIsNone(compare.normalise("note", None))


class BuildSqlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tables = compare.read_workbook(compare.DEFAULT_WORKBOOK)
        cls.sql = compare.build_sql(tables, compare.DEFAULT_WORKBOOK)
        cls.rows = json.loads(re.search(r"\$rows\$(.*?)\$rows\$", cls.sql, re.S).group(1))
        cls.headers = json.loads(re.search(r"\$headers\$(.*?)\$headers\$", cls.sql, re.S).group(1))

    def test_every_view_is_read_with_its_filter(self):
        for table in compare.TABLES:
            self.assertIn(f"from public.{table.view} x where {table.view_filter}", self.sql)

    def test_founder_rows_carry_only_the_seeded_columns(self):
        founder = [r for r in self.rows if r["v"] == "v_founder_overview"]
        self.assertEqual(len(founder), 5)
        self.assertEqual(list(founder[0]["r"]), self.headers["v_founder_overview"][:compare.FOUNDER_SEEDED_COLUMNS])
        self.assertEqual(len(self.headers["v_founder_overview"]), 27)

    def test_other_rows_carry_every_column(self):
        ticket = next(r for r in self.rows if r["k"] == "T-1009")
        self.assertEqual(list(ticket["r"]), self.headers["v_client_dashboard"])
        self.assertIsNone(ticket["r"]["poc_closed_at"])
        self.assertEqual(ticket["r"]["status"], "Awaiting POC check")

    def test_known_differences_are_listed(self):
        self.assertIn("('v_crew_logbook', 'work_hrs',", self.sql)
        self.assertIn("('v_crew_worker_summary', 'total_work_hrs',", self.sql)


if __name__ == "__main__":
    unittest.main()
