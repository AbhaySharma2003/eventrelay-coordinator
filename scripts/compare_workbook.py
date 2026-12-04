"""Compare the Supabase dashboard views with the sample workbook (build step 3).

Reads docs/plans/2026-12-03-pov-sample-exports.xlsx and writes one SQL query
(output/compare_workbook.sql) that holds the workbook's values and diffs them
against the five views. Run that query as the backend: in the Supabase SQL
editor, or through the Supabase connector. It returns one row per difference
and a final CHECKED row with the totals.

The comparison runs inside the database on purpose: it then needs no database
driver or connection string here, and the same query can be run from Python
once the backend connects to Supabase (build step 4b).

What is compared:
- Every column name and its position, for all five tables.
- Every value of C001's tickets, the department summary, the Maintenance crew
  logbook and the Maintenance worker summary.
- For the founder sheet, only each client's profile and workforce columns. Its
  ticket numbers are illustrative and are not seeded.

Numbers match when they agree at the precision of the less precise side (the
workbook shows 4.9 where the view has 4.92). Timestamps are compared in India
time. Two known differences are labelled as known, not as mismatches:
- work_hrs / total_work_hrs: the views count hours per person, from joining the
  crew; the workbook used one figure per ticket, from crew formed.
- sla_met on open tickets: the workbook was exported while they were still
  inside their SLA ("Pending"); now they are "No (overdue)".

Usage:
    python scripts/compare_workbook.py [--workbook PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKBOOK = ROOT / "docs" / "plans" / "2026-12-03-pov-sample-exports.xlsx"
DEFAULT_OUT = ROOT / "output" / "compare_workbook.sql"

# Founder sheet: profile and workforce columns are seeded; the rest is illustrative.
FOUNDER_SEEDED_COLUMNS = 12

KNOWN_DIFFERENCES = [
    ("v_crew_logbook", "work_hrs",
     "hours per person from joining the crew; the workbook used one figure per ticket"),
    ("v_crew_worker_summary", "total_work_hrs",
     "hours per person from joining the crew; the workbook used one figure per ticket"),
]


@dataclass(frozen=True)
class Table:
    sheet: str
    key: str                 # first column of the table's header row
    key_pattern: str         # a data row's first cell matches this
    view: str
    view_key: str            # SQL expression for the row key in the view
    view_filter: str         # SQL condition limiting the view to the workbook's rows
    seeded_columns: int | None = None   # compare only the first N columns' values


TABLES = [
    Table("Founder POV", "client_id", r"^C\d{3}$", "v_founder_overview",
          "x.client_id", "true", seeded_columns=FOUNDER_SEEDED_COLUMNS),
    Table("Client POV", "ticket_id", r"^T-\d+$", "v_client_dashboard",
          "x.ticket_id", "x.client_id = 'C001'"),
    Table("Client POV", "department", r"^[A-Z][a-z]", "v_client_department_summary",
          "x.department", "x.client_id = 'C001'"),
    Table("Crew POV", "log_id", r"^L-\d+$", "v_crew_logbook",
          "x.log_id::text", "x.client_id = 'C001' and x.department = 'Maintenance'"),
    Table("Crew POV", "member_id", r"^M\d+$", "v_crew_worker_summary",
          "x.member_id", "x.client_id = 'C001' and x.department = 'Maintenance'"),
]


@dataclass
class ParsedTable:
    table: Table
    header: list[str]
    rows: list[dict[str, object]]


def read_workbook(path: Path) -> list[ParsedTable]:
    """Find each table in the workbook by its header row and read its data rows."""
    book = openpyxl.load_workbook(path, data_only=True, read_only=True)
    parsed = []
    for table in TABLES:
        sheet_rows = list(book[table.sheet].iter_rows(values_only=True))
        start = next((i for i, row in enumerate(sheet_rows) if row and row[0] == table.key), None)
        if start is None:
            raise ValueError(f"{table.sheet}: no header row starting with {table.key!r}")
        raw_header = sheet_rows[start]
        width = next((i for i, cell in enumerate(raw_header) if cell is None), len(raw_header))
        header = [str(cell).rstrip("*") for cell in raw_header[:width]]
        rows = []
        for row in sheet_rows[start + 1:]:
            first = row[0] if row else None
            if not isinstance(first, str) or not re.match(table.key_pattern, first):
                break
            rows.append(dict(zip(header, row[:width])))
        if not rows:
            raise ValueError(f"{table.sheet}: table {table.key!r} has no rows")
        parsed.append(ParsedTable(table, header, rows))
    book.close()
    return parsed


def row_key(table: Table, value: object) -> str:
    """The workbook's logbook ids are L-2001; the view's log_id is the offer id 2001."""
    text = str(value)
    return text[2:] if table.key == "log_id" and text.startswith("L-") else text


def normalise(column: str, value: object) -> object:
    """Workbook cell -> JSON value in the form the SQL compares."""
    if column == "log_id" and isinstance(value, str) and value.startswith("L-"):
        return int(value[2:])
    if isinstance(value, dt.datetime):
        if column.endswith("_on"):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def build_sql(tables: list[ParsedTable], workbook: Path) -> str:
    # Compact JSON: {view: [column, ...]} and one object per workbook row.
    headers = {parsed.table.view: parsed.header for parsed in tables}
    rows = []
    for parsed in tables:
        compared = parsed.header[:parsed.table.seeded_columns] if parsed.table.seeded_columns else parsed.header
        for row in parsed.rows:
            rows.append({"v": parsed.table.view, "k": row_key(parsed.table, row[parsed.table.key]),
                         "r": {col: normalise(col, row[col]) for col in compared}})
    compact = {"separators": (",", ":"), "ensure_ascii": False}

    actual = "\n    union all\n".join(
        f"    select '{t.table.view}' as view_name, {t.table.view_key} as row_key, to_jsonb(x) as r\n"
        f"      from public.{t.table.view} x where {t.table.view_filter}"
        for t in tables
    )
    known = ",\n        ".join(
        f"('{view}', '{col}', '{reason}')" for view, col, reason in KNOWN_DIFFERENCES
    )
    try:
        source = workbook.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        source = workbook.name
    return f"""-- Generated by scripts/compare_workbook.py from {source}. Do not edit by hand.
-- Diffs the dashboard views against the sample workbook. Run it as the backend
-- (Supabase SQL editor or connector). One row per difference, then CHECKED totals.
with
headers as (
    select v.key as view_name, c.value #>> '{{}}' as col, c.ordinality::int as pos
      from jsonb_each($headers${json.dumps(headers, **compact)}$headers$::jsonb) v
      cross join jsonb_array_elements(v.value) with ordinality c
),
cells as (
    select x ->> 'v' as view_name, x ->> 'k' as row_key, e.key as col, h.pos, e.value as val
      from jsonb_array_elements($rows${json.dumps(rows, **compact)}$rows$::jsonb) x
      cross join jsonb_each(x -> 'r') e
      join headers h on h.view_name = x ->> 'v' and h.col = e.key
),
known(view_name, col, reason) as (
    values
        {known}
),
actual as (
{actual}
),
expected_rows as (select distinct view_name, row_key from cells),
compared as (
    select c.view_name, c.row_key, c.col, c.pos, n.exp_txt, n.act_txt, a.row_key is not null as row_found
      from cells c
      left join actual a on a.view_name = c.view_name and a.row_key = c.row_key
      cross join lateral (select a.r -> c.col as v) av
      cross join lateral (
          select case when jsonb_typeof(c.val) = 'number' and jsonb_typeof(av.v) = 'number'
                      then least(scale((c.val #>> '{{}}')::numeric), scale((av.v #>> '{{}}')::numeric)) end as places) p
      cross join lateral (
          select case when p.places is not null then round((c.val #>> '{{}}')::numeric, p.places)::text
                      else c.val #>> '{{}}' end as exp_txt,
                 case when p.places is not null then round((av.v #>> '{{}}')::numeric, p.places)::text
                      when jsonb_typeof(av.v) = 'string' and (av.v #>> '{{}}') ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}T'
                      then to_char((av.v #>> '{{}}')::timestamptz at time zone 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS')
                      else av.v #>> '{{}}' end as act_txt) n
),
diffs as (
    select case when k.reason is not null then 'known: ' || k.reason
                when cm.col = 'sla_met' and cm.exp_txt = 'Pending' and cm.act_txt = 'No (overdue)'
                then 'known: exported while the ticket was still inside its SLA'
                else 'MISMATCH' end as kind,
           cm.view_name, cm.row_key, cm.col, cm.exp_txt as expected, cm.act_txt as actual, cm.pos
      from compared cm
      left join known k on k.view_name = cm.view_name and k.col = cm.col
     where cm.row_found and cm.exp_txt is distinct from cm.act_txt
    union all
    select 'MISSING ROW', e.view_name, e.row_key, null, null, null, 0
      from expected_rows e
     where not exists (select 1 from actual a where a.view_name = e.view_name and a.row_key = e.row_key)
    union all
    select 'EXTRA ROW', a.view_name, a.row_key, null, null, null, 0
      from actual a
     where not exists (select 1 from expected_rows e where e.view_name = a.view_name and e.row_key = a.row_key)
    union all
    select 'COLUMN ORDER', h.view_name, null, h.col, h.col, coalesce(ic.column_name, '(no column)'), h.pos
      from headers h
      left join information_schema.columns ic
        on ic.table_schema = 'public' and ic.table_name = h.view_name and ic.ordinal_position = h.pos
     where ic.column_name is distinct from h.col
)
select kind, view_name, row_key, col, expected, actual
  from (
    select d.*, 0 as section from diffs d
    union all
    select 'CHECKED', null, null, null,
           (select count(*) from compared where row_found)::text || ' cells, '
               || (select count(*) from headers)::text || ' column names',
           (select count(*) from diffs where kind not like 'known:%')::text || ' unexpected differences, '
               || (select count(*) from diffs where kind like 'known:%')::text || ' known',
           0, 1
  ) r
 order by section, kind, view_name, length(row_key), row_key, pos;
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workbook", type=Path, default=DEFAULT_WORKBOOK)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    tables = read_workbook(args.workbook)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(build_sql(tables, args.workbook), encoding="utf-8")
    for parsed in tables:
        print(f"{parsed.table.view:30} {len(parsed.rows):3} rows, {len(parsed.header):2} columns")
    print(f"Wrote {args.out}. Run it in the Supabase SQL editor (or through the connector).")


if __name__ == "__main__":
    main()
