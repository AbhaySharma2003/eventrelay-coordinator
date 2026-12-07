"""Per-ticket crew formation, crew-head resolution and POC closure.

How a ticket moves (docs/PRODUCT_FLOW.md has the full picture):

1. A report becomes a ticket in ``forming_crew``. At once the crew-head role is
   offered to the best available crew member who can lead, and the crew-member
   role to as many more people as the department's ``crew_size``. The offers go
   out in parallel, and each person gets at most one offer per ticket.
2. Work starts the moment the crew head accepts (``in_progress``). Members join
   as they accept and never hold the ticket up. ``crew_formed_at`` is set when
   the target size is reached; it is a metric only.
3. A rejection or timeout offers the same role to the next available person.
   With no head after ``max_head_attempts`` offers, or nobody left to ask, the
   ticket is escalated to the POC. Escalation is a flag; the status stays
   ``forming_crew``.
4. The crew head marks the ticket resolved (``awaiting_poc``). The POC, or the
   organizer, closes it, which releases the crew, or reopens it: same crew
   head, back to ``in_progress``.
5. A problem for two or more departments becomes a parent ticket in
   ``blocked`` with one child ticket per department. The parent closes itself
   when every child ticket is closed.

All actors passed here must already be authenticated by the controller. This
engine records crew reports; it never diagnoses a hazard or certifies a site
safe. Departments, locations and crew are per-event configuration (see
configure_event); the bundled preset event is synthetic.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Callable

from .presets import WEDDING_DEMO


PRIORITIES = ("low", "medium", "high", "critical")
# Older inputs and chats used two levels.
LEGACY_PRIORITIES = {"normal": "medium", "urgent": "high"}
ORGANIZER = "organizer_demo"
DEFAULT_CREW_SIZE = 3
DEFAULT_MAX_HEAD_ATTEMPTS = 3
OPEN_STATUSES = ("forming_crew", "in_progress", "blocked")
SCHEMA_VERSION = 2
# SQL fragments built from the constants above (module data, never caller input).
_OPEN_STATUSES_SQL = ",".join(f"'{status}'" for status in OPEN_STATUSES)
_PRIORITY_ORDER = ("CASE priority " + " ".join(
    f"WHEN '{name}' THEN {rank}" for rank, name in enumerate(reversed(PRIORITIES))) + " END")


def slug(value: str) -> str:
    """Stable lowercase identifier such as 'drinking_water' or 'staff_arun'."""
    return re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_")


class StoreError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def normalise_priority(value) -> str:
    if not isinstance(value, str):
        raise StoreError("invalid_priority", "Priority must be low, medium, high or critical.")
    value = LEGACY_PRIORITIES.get(value, value)
    if value not in PRIORITIES:
        raise StoreError("invalid_priority", "Priority must be low, medium, high or critical.")
    return value


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _text(value, label: str, limit: int = 1000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise StoreError("invalid_request", f"Invalid {label}.")
    return value.strip()


def _count(value, label: str, minimum: int) -> int:
    if type(value) is not int or not minimum <= value <= 50:
        raise StoreError("invalid_request", f"{label} must be a whole number from {minimum} to 50.")
    return value


class EventStore:
    def __init__(self, path: str | Path, now: Callable[[], float] = time.time,
                 offer_timeout_seconds: int = 60, resolution_timeout_seconds: int = 300):
        self._now = now
        if type(offer_timeout_seconds) is not int or offer_timeout_seconds < 1:
            raise ValueError("Offer timeout must be a positive integer.")
        if type(resolution_timeout_seconds) is not int or resolution_timeout_seconds < 1:
            raise ValueError("Follow-up timeout must be a positive integer.")
        self.offer_timeout_seconds = offer_timeout_seconds
        self.resolution_timeout_seconds = resolution_timeout_seconds
        self._anchor = None
        if str(path) == ":memory:":
            self._path = f"file:eventrelay_{secrets.token_hex(12)}?mode=memory&cache=shared"
            self._uri = True
            self._anchor = self._connect()
        else:
            destination = Path(path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._path = str(destination)
            self._uri = False
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='issues'").fetchone()
            if existing and conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise StoreError("old_database", f"{path} was made by an older EventRelay "
                                 "(one crew member per issue). Delete it and run again.")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    organizer_id TEXT NOT NULL, poc_id TEXT NOT NULL,
                    synthetic INTEGER NOT NULL DEFAULT 1, objective TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS departments (
                    event_id TEXT NOT NULL REFERENCES events(event_id),
                    department_id TEXT NOT NULL, name TEXT NOT NULL,
                    handles TEXT NOT NULL DEFAULT '', keywords TEXT NOT NULL DEFAULT '[]',
                    position INTEGER NOT NULL,
                    crew_size INTEGER NOT NULL CHECK (crew_size >= 0),
                    max_head_attempts INTEGER NOT NULL CHECK (max_head_attempts >= 1),
                    PRIMARY KEY(event_id, department_id)
                );
                CREATE TABLE IF NOT EXISTS locations (
                    event_id TEXT NOT NULL REFERENCES events(event_id),
                    name TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '{}', position INTEGER NOT NULL,
                    PRIMARY KEY(event_id, name)
                );
                CREATE TABLE IF NOT EXISTS staff (
                    staff_id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(event_id),
                    name TEXT NOT NULL, category TEXT NOT NULL, rank INTEGER NOT NULL,
                    available INTEGER NOT NULL DEFAULT 1, can_lead INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS event_settings (
                    event_id TEXT PRIMARY KEY REFERENCES events(event_id),
                    offer_timeout_seconds INTEGER NOT NULL,
                    resolution_timeout_seconds INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS issues (
                    issue_id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(event_id),
                    reporter_id TEXT NOT NULL, summary TEXT NOT NULL, category TEXT NOT NULL,
                    location TEXT NOT NULL, priority TEXT NOT NULL, status TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1, is_parent INTEGER NOT NULL DEFAULT 0,
                    crew_size_target INTEGER NOT NULL DEFAULT 0,
                    crew_head_id TEXT REFERENCES staff(staff_id), resume_status TEXT,
                    started_at REAL, crew_formed_at REAL, crew_resolved_at REAL, closed_at REAL,
                    resolution_deadline REAL, completion_note TEXT,
                    reopen_count INTEGER NOT NULL DEFAULT 0,
                    escalated_at REAL, escalation_reason TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS issues_event ON issues(event_id, status);
                CREATE TABLE IF NOT EXISTS report_keys (
                    event_id TEXT NOT NULL, reporter_id TEXT NOT NULL,
                    key_hash TEXT NOT NULL, request_hash TEXT NOT NULL,
                    issue_id TEXT NOT NULL REFERENCES issues(issue_id),
                    PRIMARY KEY(event_id, reporter_id, key_hash)
                );
                -- One row per role offered to one person. Each person is offered
                -- at most once per ticket.
                CREATE TABLE IF NOT EXISTS offers (
                    offer_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id TEXT NOT NULL REFERENCES issues(issue_id),
                    staff_id TEXT NOT NULL REFERENCES staff(staff_id),
                    role TEXT NOT NULL CHECK (role IN ('crew_head', 'crew_member')),
                    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'expired', 'withdrawn')),
                    offered_at REAL NOT NULL, expires_at REAL NOT NULL, responded_at REAL, reason TEXT,
                    UNIQUE(issue_id, staff_id)
                );
                CREATE INDEX IF NOT EXISTS offers_staff ON offers(staff_id, status);
                CREATE UNIQUE INDEX IF NOT EXISTS offers_one_open_head ON offers(issue_id)
                    WHERE role = 'crew_head' AND status = 'pending';
                -- One seat per person who accepted. Released when the ticket closes.
                CREATE TABLE IF NOT EXISTS crew (
                    issue_id TEXT NOT NULL REFERENCES issues(issue_id),
                    staff_id TEXT NOT NULL REFERENCES staff(staff_id),
                    offer_id INTEGER NOT NULL UNIQUE REFERENCES offers(offer_id),
                    role TEXT NOT NULL CHECK (role IN ('crew_head', 'crew_member')),
                    joined_at REAL NOT NULL, released_at REAL,
                    PRIMARY KEY(issue_id, staff_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS crew_one_active_head ON crew(issue_id)
                    WHERE role = 'crew_head' AND released_at IS NULL;
                CREATE TABLE IF NOT EXISTS issue_history (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id TEXT NOT NULL REFERENCES issues(issue_id),
                    event TEXT NOT NULL, timestamp REAL NOT NULL, actor_id TEXT NOT NULL,
                    version INTEGER NOT NULL, details TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dependencies (
                    parent_id TEXT NOT NULL REFERENCES issues(issue_id),
                    child_id TEXT NOT NULL REFERENCES issues(issue_id),
                    PRIMARY KEY(parent_id, child_id)
                );
            """)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self._path, uri=self._uri, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def _tx(self, write=True):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _event(conn, event_id):
        _text(event_id, "event id", 120)
        row = conn.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            raise StoreError("unknown_event", "The event is not configured.")
        return row

    @staticmethod
    def _row(conn, issue_id):
        _text(issue_id, "issue id", 120)
        row = conn.execute("SELECT * FROM issues WHERE issue_id=?", (issue_id,)).fetchone()
        if row is None:
            raise StoreError("unknown_issue", "The issue does not exist.")
        return row

    @staticmethod
    def _department(conn, event_id, department_id):
        return conn.execute("SELECT * FROM departments WHERE event_id=? AND department_id=?",
                            (event_id, department_id)).fetchone()

    @staticmethod
    def _version(row, expected_version):
        if expected_version is not None and (type(expected_version) is not int or row["version"] != expected_version):
            raise StoreError("stale_version", "This issue changed. Refresh it before acting.")

    @staticmethod
    def _history(conn, issue_id, event, timestamp, actor, details):
        version = EventStore._row(conn, issue_id)["version"]
        conn.execute("""INSERT INTO issue_history(issue_id,event,timestamp,actor_id,version,details)
                        VALUES(?,?,?,?,?,?)""", (issue_id, event, timestamp, actor, version, _json(details)))

    @staticmethod
    def _change(conn, issue_id, timestamp, *, bump=True, **values):
        """Update ticket columns. bump=False is for metrics that must not make
        open cards stale (a member joining, the crew reaching full size)."""
        # Column names originate only from this module, never from callers.
        assignments = "".join(f"{name}=?," for name in values)
        version = "version=version+1," if bump else ""
        conn.execute(f"UPDATE issues SET {assignments}{version}updated_at=? WHERE issue_id=?",
                     (*values.values(), timestamp, issue_id))

    @staticmethod
    def _blocked(conn, issue_id):
        return [row[0] for row in conn.execute("""SELECT d.child_id FROM dependencies d
                JOIN issues c ON c.issue_id=d.child_id WHERE d.parent_id=? AND c.status!='closed'
                ORDER BY d.child_id""", (issue_id,)).fetchall()]

    @staticmethod
    def _busy(conn, staff_id):
        """The ticket holding this person: an open offer or a seat on an open ticket."""
        return conn.execute(f"""SELECT issue_id FROM offers WHERE staff_id=? AND status='pending'
            UNION ALL
            SELECT c.issue_id FROM crew c JOIN issues i ON i.issue_id=c.issue_id
            WHERE c.staff_id=? AND c.released_at IS NULL AND i.status IN ({_OPEN_STATUSES_SQL})
            LIMIT 1""", (staff_id, staff_id)).fetchone()

    def _settings(self, conn, event_id):
        row = conn.execute("SELECT * FROM event_settings WHERE event_id=?", (event_id,)).fetchone()
        return dict(row) if row else {"event_id": event_id,
                                      "offer_timeout_seconds": self.offer_timeout_seconds,
                                      "resolution_timeout_seconds": self.resolution_timeout_seconds}

    @staticmethod
    def _close_offer(conn, offer_id, status, timestamp, reason=None):
        conn.execute("UPDATE offers SET status=?,responded_at=?,reason=? WHERE offer_id=?",
                     (status, timestamp, reason, offer_id))

    def _withdraw_offers(self, conn, issue_id, timestamp, reason):
        withdrawn = conn.execute("""UPDATE offers SET status='withdrawn',responded_at=?,reason=?
            WHERE issue_id=? AND status='pending'""", (timestamp, reason, issue_id)).rowcount
        if withdrawn:
            self._history(conn, issue_id, "offers_withdrawn", timestamp, "system",
                          {"count": withdrawn, "reason": reason})

    # ------------------------------------------------------------------
    # Crew formation
    # ------------------------------------------------------------------

    def _candidate(self, conn, row, lead):
        """Next free person for a role, in offer order; None if nobody is left.

        Member offers go to people who cannot lead first, so the leads stay
        free in case the crew head declines.
        """
        roster = conn.execute(f"""SELECT * FROM staff s WHERE event_id=? AND category=? AND available=1
            {"AND can_lead=1" if lead else ""}
            AND NOT EXISTS (SELECT 1 FROM offers o WHERE o.issue_id=? AND o.staff_id=s.staff_id)
            ORDER BY {"" if lead else "can_lead,"}rank,staff_id""",
            (row["event_id"], row["category"], row["issue_id"])).fetchall()
        return next((member for member in roster if self._busy(conn, member["staff_id"]) is None), None)

    def _make_offer(self, conn, row, member, role, timestamp, actor):
        accept_by = timestamp + self._settings(conn, row["event_id"])["offer_timeout_seconds"]
        conn.execute("""INSERT INTO offers(issue_id,staff_id,role,status,offered_at,expires_at)
            VALUES(?,?,?,'pending',?,?)""", (row["issue_id"], member["staff_id"], role, timestamp, accept_by))
        self._history(conn, row["issue_id"], "offered", timestamp, actor,
                      {"staff_id": member["staff_id"], "staff_name": member["name"], "role": role,
                       "accept_by": accept_by})

    def _form_crew(self, conn, issue_id, timestamp, actor="system"):
        """Offer every empty role on an open ticket. Returns True if anything changed.

        Offers never change the ticket's version: they do not touch what an
        open card shows the reporter, crew head or POC.
        """
        row = self._row(conn, issue_id)
        if row["is_parent"] or row["status"] not in OPEN_STATUSES:
            return False
        department = self._department(conn, row["event_id"], row["category"])
        changed = False
        head_offer_open = conn.execute("""SELECT 1 FROM offers WHERE issue_id=? AND role='crew_head'
            AND status='pending'""", (issue_id,)).fetchone()
        if row["crew_head_id"] is None and not head_offer_open:
            tried = conn.execute("""SELECT COUNT(*) FROM offers WHERE issue_id=? AND role='crew_head'""",
                                 (issue_id,)).fetchone()[0]
            # Running out of attempts only escalates: the head role keeps going
            # to anyone free who can lead, so the ticket is never stuck.
            candidate = self._candidate(conn, row, lead=True)
            if candidate is not None:
                self._make_offer(conn, row, candidate, "crew_head", timestamp, actor)
                changed = True
            too_many = tried >= department["max_head_attempts"]
            if (candidate is None or too_many) and row["escalation_reason"] != "no_crew_head":
                reason = (f"No crew head accepted after {tried} offers." if too_many
                          else "Nobody who can lead this department's crew is free.")
                self._change(conn, issue_id, timestamp, escalated_at=row["escalated_at"] or timestamp,
                             escalation_reason="no_crew_head")
                self._history(conn, issue_id, "escalated", timestamp, actor,
                              {"reason": reason + " The POC must arrange a crew head.",
                               "poc_id": self._event(conn, row["event_id"])["poc_id"],
                               "head_offers_made": tried})
                changed = True
        filled = conn.execute("""SELECT
            (SELECT COUNT(*) FROM crew WHERE issue_id=? AND role='crew_member' AND released_at IS NULL) +
            (SELECT COUNT(*) FROM offers WHERE issue_id=? AND role='crew_member' AND status='pending')""",
            (issue_id, issue_id)).fetchone()[0]
        for _ in range(row["crew_size_target"] - filled):
            candidate = self._candidate(conn, row, lead=False)
            if candidate is None:
                break
            self._make_offer(conn, row, candidate, "crew_member", timestamp, actor)
            changed = True
        return changed

    def _join(self, conn, row, offer, timestamp):
        """Seat the person who accepted. A crew head's acceptance starts the work."""
        issue_id = row["issue_id"]
        self._close_offer(conn, offer["offer_id"], "accepted", timestamp)
        conn.execute("INSERT INTO crew(issue_id,staff_id,offer_id,role,joined_at) VALUES(?,?,?,?,?)",
                     (issue_id, offer["staff_id"], offer["offer_id"], offer["role"], timestamp))
        if offer["role"] == "crew_head":
            follow_up_at = timestamp + self._settings(conn, row["event_id"])["resolution_timeout_seconds"]
            values = {"crew_head_id": offer["staff_id"], "resolution_deadline": follow_up_at}
            if row["started_at"] is None:
                values["started_at"] = timestamp
            if row["status"] == "blocked":
                values["resume_status"] = "in_progress"
            else:
                values["status"] = "in_progress"
            if row["escalation_reason"] == "no_crew_head":
                values.update(escalated_at=None, escalation_reason=None)
            self._change(conn, issue_id, timestamp, **values)
            self._history(conn, issue_id, "crew_head_accepted", timestamp, offer["staff_id"],
                          {"follow_up_at": follow_up_at,
                           "note": "Work starts now. The follow-up deadline is not an arrival promise."})
        else:
            self._history(conn, issue_id, "crew_member_joined", timestamp, offer["staff_id"], {})
        row = self._row(conn, issue_id)
        if row["crew_formed_at"] is None and row["crew_head_id"] is not None:
            members = conn.execute("""SELECT COUNT(*) FROM crew WHERE issue_id=? AND role='crew_member'
                AND released_at IS NULL""", (issue_id,)).fetchone()[0]
            if members >= row["crew_size_target"]:
                self._change(conn, issue_id, timestamp, bump=False, crew_formed_at=timestamp)
                self._history(conn, issue_id, "crew_formed", timestamp, "system",
                              {"crew_head_id": row["crew_head_id"], "members": members})

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def _snapshot(self, conn, issue_id):
        row = self._row(conn, issue_id)
        result = dict(row)
        result["is_parent"] = bool(row["is_parent"])
        head = (conn.execute("SELECT name FROM staff WHERE staff_id=?", (row["crew_head_id"],)).fetchone()
                if row["crew_head_id"] else None)
        result["crew_head_name"] = head["name"] if head else None
        result["offers"] = [dict(item) for item in conn.execute("""SELECT o.offer_id,o.staff_id,s.name AS staff_name,
            o.role,o.offered_at,o.expires_at FROM offers o JOIN staff s ON s.staff_id=o.staff_id
            WHERE o.issue_id=? AND o.status='pending' ORDER BY o.offer_id""", (issue_id,)).fetchall()]
        result["crew"] = [dict(item) for item in conn.execute("""SELECT c.staff_id,s.name,c.role,c.joined_at,c.released_at
            FROM crew c JOIN staff s ON s.staff_id=c.staff_id WHERE c.issue_id=?
            ORDER BY c.role,c.joined_at,c.staff_id""", (issue_id,)).fetchall()]
        result["members_joined"] = sum(seat["role"] == "crew_member" for seat in result["crew"])
        history = conn.execute("SELECT * FROM issue_history WHERE issue_id=? ORDER BY event_id", (issue_id,)).fetchall()
        result["events"] = [{"event_id": item["event_id"], "event": item["event"],
                             "timestamp": item["timestamp"], "actor_id": item["actor_id"],
                             "version": item["version"], "details": json.loads(item["details"])} for item in history]
        result["history"] = result["events"]
        result["blocked_by"] = self._blocked(conn, issue_id)
        result["dependencies"] = [dict(item) for item in conn.execute("""SELECT c.issue_id,c.status,c.summary,c.category
            FROM dependencies d JOIN issues c ON c.issue_id=d.child_id
            WHERE d.parent_id=? ORDER BY c.issue_id""", (issue_id,)).fetchall()]
        result["escalated"] = row["escalated_at"] is not None
        result["follow_up_at"] = row["resolution_deadline"]
        result["synthetic"] = True
        return result

    def issue(self, issue_id):
        with self._tx(False) as conn:
            return self._snapshot(conn, issue_id)

    def list_issues(self, event_id):
        with self._tx(False) as conn:
            self._event(conn, event_id)
            rows = conn.execute("SELECT issue_id FROM issues WHERE event_id=? ORDER BY created_at,issue_id", (event_id,)).fetchall()
            return [self._snapshot(conn, row["issue_id"]) for row in rows]

    def event_profile(self, event_id):
        """Departments, locations and objective that drive routing and wording."""
        with self._tx(False) as conn:
            event = self._event(conn, event_id)
            departments = [{"department_id": row["department_id"], "name": row["name"],
                            "handles": row["handles"], "keywords": json.loads(row["keywords"]),
                            "crew_size": row["crew_size"], "max_head_attempts": row["max_head_attempts"]}
                           for row in conn.execute("SELECT * FROM departments WHERE event_id=? ORDER BY position",
                                                   (event_id,))]
            rows = conn.execute("SELECT * FROM locations WHERE event_id=? ORDER BY position", (event_id,)).fetchall()
            aliases = {}
            for row in rows:
                aliases.update(json.loads(row["aliases"]))
            return {"event_id": event_id, "name": event["name"], "objective": event["objective"],
                    "organizer_id": event["organizer_id"], "poc_id": event["poc_id"],
                    "synthetic": bool(event["synthetic"]),
                    "departments": departments, "locations": [row["name"] for row in rows],
                    "location_aliases": aliases}

    def roster(self, event_id):
        with self._tx(False) as conn:
            self._event(conn, event_id)
            rows = conn.execute("""SELECT s.*,d.name AS department FROM staff s
                JOIN departments d ON d.event_id=s.event_id AND d.department_id=s.category
                WHERE s.event_id=? ORDER BY d.position,s.rank""", (event_id,)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["available"] = bool(row["available"])
                item["can_lead"] = bool(row["can_lead"])
                busy = self._busy(conn, row["staff_id"])
                item["busy"] = busy is not None
                item["busy_issue_id"] = busy["issue_id"] if busy else None
                item["role"] = "crew head or member" if row["can_lead"] else "crew member"
                item["synthetic"] = True
                result.append(item)
            return result

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def configure_event(self, event_id, name, departments, locations, crew, objective="",
                        organizer_id=ORGANIZER, poc_id=None, offer_timeout_seconds=None,
                        resolution_timeout_seconds=None, synthetic=True, location_aliases=None):
        """Create an event with its departments, locations, crew and POC.

        Idempotent: re-running with the same data keeps existing rows. Crew
        order inside a department is the offer order (first = asked first).
        Only members with ``can_lead`` are offered the crew-head role; if nobody
        in a department has it, the department's first member leads.
        Per department: ``crew_size`` (default 3) members join the head, and
        ``max_head_attempts`` (default 3) head offers are made before the
        ticket is escalated. The POC closes or reopens resolved tickets; it
        defaults to the organizer.
        """
        event_id = _text(event_id, "event id", 120)
        name = _text(name, "event name", 300)
        poc_id = _text(poc_id or organizer_id, "POC id", 200)
        if not departments:
            raise StoreError("invalid_request", "Configure at least one department.")
        if not locations:
            raise StoreError("invalid_request", "Configure at least one location.")
        offer = self.offer_timeout_seconds if offer_timeout_seconds is None else offer_timeout_seconds
        follow_up = self.resolution_timeout_seconds if resolution_timeout_seconds is None else resolution_timeout_seconds
        aliases = location_aliases or {}
        names = {}
        for department in departments:
            names[department.get("department_id") or slug(department["name"])] = department["name"]
        led = {member.get("department_id") for member in crew if member.get("can_lead")}
        with self._tx() as conn:
            conn.execute("""INSERT OR IGNORE INTO events(event_id,name,organizer_id,poc_id,synthetic,objective)
                VALUES(?,?,?,?,?,?)""", (event_id, name, organizer_id, poc_id, int(bool(synthetic)), objective or ""))
            conn.execute("INSERT OR IGNORE INTO event_settings VALUES(?,?,?)", (event_id, offer, follow_up))
            for position, (department_id, department) in enumerate(zip(names, departments)):
                conn.execute("""INSERT OR IGNORE INTO departments
                    (event_id,department_id,name,handles,keywords,position,crew_size,max_head_attempts)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (event_id, department_id, _text(department["name"], "department name", 120),
                     department.get("handles", "") or "", _json(list(department.get("keywords", []))), position,
                     _count(department.get("crew_size", DEFAULT_CREW_SIZE), "crew_size", 0),
                     _count(department.get("max_head_attempts", DEFAULT_MAX_HEAD_ATTEMPTS), "max_head_attempts", 1)))
            for position, location in enumerate(locations):
                own = {key: value for key, value in aliases.items() if value == location}
                conn.execute("INSERT OR IGNORE INTO locations(event_id,name,aliases,position) VALUES(?,?,?,?)",
                             (event_id, _text(location, "location", 120), _json(own), position))
            ranks = {}
            for member in crew:
                department_id = member["department_id"]
                if department_id not in names:
                    raise StoreError("unknown_category", f"Crew member {member['name']} belongs to an unknown department.")
                rank = ranks.get(department_id, 0)
                ranks[department_id] = rank + 1
                can_lead = bool(member.get("can_lead")) or (department_id not in led and rank == 0)
                conn.execute("""INSERT OR IGNORE INTO staff
                    (staff_id,event_id,name,category,rank,available,can_lead) VALUES(?,?,?,?,?,?,?)""",
                    (member.get("staff_id") or "staff_" + slug(member["name"]), event_id, member["name"],
                     department_id, rank, int(member.get("available", True)), int(can_lead)))
        return {"event_id": event_id, "synthetic": bool(synthetic)}

    def seed_demo(self):
        preset = WEDDING_DEMO
        return self.configure_event(preset["event_id"], preset["name"], preset["departments"],
                                    preset["locations"], preset["crew"], objective=preset["objective"],
                                    organizer_id=preset["organizer_id"], poc_id=preset["poc_id"],
                                    location_aliases=preset["location_aliases"])

    def set_availability(self, staff_id, available: bool, actor_id=ORGANIZER):
        """Trusted demo/organizer operation; it never cancels accepted work."""
        staff_id = _text(staff_id, "staff id", 200)
        actor_id = _text(actor_id, "actor id", 200)
        if type(available) is not bool:
            raise StoreError("invalid_request", "Availability must be true or false.")
        with self._tx() as conn:
            member = conn.execute("SELECT * FROM staff WHERE staff_id=?", (staff_id,)).fetchone()
            if member is None:
                raise StoreError("unknown_staff", "The crew member is not on the configured roster.")
            event = self._event(conn, member["event_id"])
            if actor_id != event["organizer_id"]:
                raise StoreError("wrong_actor", "Only the event organizer can configure roster availability.")
            conn.execute("UPDATE staff SET available=? WHERE staff_id=?", (int(available), staff_id))
            return {"staff_id": staff_id, "available": available}

    def configure_timeouts(self, event_id, offer_timeout_seconds, resolution_timeout_seconds,
                           actor_id=ORGANIZER):
        """Organizer configuration for future offers; existing deadlines persist."""
        actor_id = _text(actor_id, "actor id", 200)
        if (type(offer_timeout_seconds) is not int or not 1 <= offer_timeout_seconds <= 86400
                or type(resolution_timeout_seconds) is not int or not 1 <= resolution_timeout_seconds <= 604800):
            raise StoreError("invalid_request", "Use positive configured deadlines of at most one day and one week.")
        with self._tx() as conn:
            event = self._event(conn, event_id)
            if actor_id != event["organizer_id"]:
                raise StoreError("wrong_actor", "Only the organizer can configure event deadlines.")
            conn.execute("""INSERT INTO event_settings VALUES(?,?,?)
                ON CONFLICT(event_id) DO UPDATE SET offer_timeout_seconds=excluded.offer_timeout_seconds,
                resolution_timeout_seconds=excluded.resolution_timeout_seconds""",
                (event_id, offer_timeout_seconds, resolution_timeout_seconds))
            return self._settings(conn, event_id)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _new_issue(self, conn, event_id, reporter_id, summary, department_id, location, priority,
                   timestamp, parent=False):
        issue_id = "ER-" + secrets.token_hex(4).upper()
        crew_size = 0 if parent else self._department(conn, event_id, department_id)["crew_size"]
        conn.execute("""INSERT INTO issues(issue_id,event_id,reporter_id,summary,category,location,priority,
            status,is_parent,crew_size_target,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (issue_id, event_id, reporter_id, summary, department_id, location, priority,
             "blocked" if parent else "forming_crew", int(parent), crew_size, timestamp, timestamp))
        return issue_id

    def report(self, event_id, reporter_id, summary, category, location, priority="medium", idempotency_key=None):
        """Record a problem and start forming its crew.

        ``category`` is one department id, or a list of two or more for a
        problem several departments must fix: a parent ticket in ``blocked``
        plus one child ticket per department.
        """
        event_id = _text(event_id, "event id", 120)
        reporter_id = _text(reporter_id, "reporter id", 200)
        summary = _text(summary, "summary")
        priority = normalise_priority(priority)
        departments = category if isinstance(category, list) else [category]
        key = _text(idempotency_key, "idempotency key", 300)
        request_hash = hashlib.sha256(_json([summary, category, location, priority]).encode()).hexdigest()
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        timestamp = float(self._now())
        with self._tx() as conn:
            self._event(conn, event_id)
            known = {row[0] for row in conn.execute("SELECT department_id FROM departments WHERE event_id=?", (event_id,))}
            if (not departments or len(set(map(str, departments))) != len(departments)
                    or any(not isinstance(item, str) or item not in known for item in departments)):
                raise StoreError("unknown_category", "Clarify the issue category before dispatch.")
            places = [row[0] for row in conn.execute(
                "SELECT name FROM locations WHERE event_id=? ORDER BY position", (event_id,))]
            if location not in places:
                raise StoreError("unknown_location", "Choose " + ", ".join(places[:-1]) +
                                 (" or " if len(places) > 1 else "") + places[-1] + ".")
            previous = conn.execute("""SELECT * FROM report_keys
                WHERE event_id=? AND reporter_id=? AND key_hash=?""", (event_id, reporter_id, key_hash)).fetchone()
            if previous:
                if previous["request_hash"] != request_hash:
                    raise StoreError("idempotency_conflict", "This request key belongs to a different report.")
                return self._snapshot(conn, previous["issue_id"])
            self._tick_conn(conn, event_id, timestamp)
            split = len(departments) > 1
            issue_id = self._new_issue(conn, event_id, reporter_id, summary, departments[0], location,
                                       priority, timestamp, parent=split)
            conn.execute("INSERT INTO report_keys VALUES(?,?,?,?,?)", (event_id, reporter_id, key_hash, request_hash, issue_id))
            if not split:
                self._history(conn, issue_id, "reported", timestamp, reporter_id,
                              {"category": category, "location": location})
                self._form_crew(conn, issue_id, timestamp)
                return self._snapshot(conn, issue_id)
            self._history(conn, issue_id, "reported", timestamp, reporter_id,
                          {"departments": departments, "location": location})
            children = []
            for department_id in departments:
                child_id = self._new_issue(conn, event_id, reporter_id, summary, department_id, location,
                                           priority, timestamp)
                conn.execute("INSERT INTO dependencies VALUES(?,?)", (issue_id, child_id))
                self._history(conn, child_id, "reported", timestamp, reporter_id,
                              {"category": department_id, "location": location, "parent_id": issue_id})
                self._form_crew(conn, child_id, timestamp)
                children.append(child_id)
            self._history(conn, issue_id, "split", timestamp, "system",
                          {"child_ids": children,
                           "note": "One ticket per department. This ticket closes when all of them are closed."})
            return self._snapshot(conn, issue_id)

    def acknowledge(self, issue_id, staff_id, decision="accept"):
        """A crew member accepts or rejects their open offer on a ticket.

        The offer itself is the guard. Other people answering their own offers
        change the ticket, so the ticket's version is not checked here.
        """
        staff_id = _text(staff_id, "staff id", 200)
        if decision not in ("accept", "decline"):
            raise StoreError("invalid_decision", "Choose accept or decline.")
        timestamp = float(self._now())
        with self._tx() as conn:
            row = self._row(conn, issue_id)
            offer = conn.execute("SELECT * FROM offers WHERE issue_id=? AND staff_id=?", (issue_id, staff_id)).fetchone()
            if offer is None:
                raise StoreError("wrong_actor", "Only a crew member with an offer on this ticket can respond.")
            if offer["status"] != "pending":
                raise StoreError("invalid_transition", "This offer was already answered or has closed.")
            if timestamp >= offer["expires_at"]:
                self._tick_conn(conn, row["event_id"], timestamp)
                conn.commit()
                raise StoreError("offer_expired", "The reply deadline passed and the role was offered to someone else.")
            member = conn.execute("SELECT available FROM staff WHERE staff_id=?", (staff_id,)).fetchone()
            if not member["available"]:
                self._close_offer(conn, offer["offer_id"], "withdrawn", timestamp, "unavailable")
                self._history(conn, issue_id, "offer_withdrawn", timestamp, "system",
                              {"staff_id": staff_id, "role": offer["role"],
                               "reason": "Availability was withdrawn before acceptance."})
                self._form_crew(conn, issue_id, timestamp)
                conn.commit()
                raise StoreError("staff_unavailable", "This crew member became unavailable; the role was offered to someone else.")
            if decision == "decline":
                self._close_offer(conn, offer["offer_id"], "rejected", timestamp)
                self._history(conn, issue_id, "declined", timestamp, staff_id, {"role": offer["role"]})
                self._form_crew(conn, issue_id, timestamp)
            else:
                self._join(conn, row, offer, timestamp)
            return self._snapshot(conn, issue_id)

    def complete(self, issue_id, staff_id, note, expected_version=None):
        """The crew head marks the ticket resolved. The POC still has to check it."""
        staff_id = _text(staff_id, "staff id", 200)
        note = _text(note, "completion note")
        timestamp = float(self._now())
        with self._tx() as conn:
            row = self._row(conn, issue_id)
            self._version(row, expected_version)
            if row["crew_head_id"] != staff_id:
                raise StoreError("wrong_actor", "Only the crew head can mark this ticket resolved.")
            if self._blocked(conn, issue_id):
                raise StoreError("dependency_open", "A linked prerequisite is still open; it cannot be marked resolved yet.")
            if row["status"] == "awaiting_poc":
                return self._snapshot(conn, issue_id)
            if row["status"] != "in_progress":
                raise StoreError("invalid_transition", "Only work in progress can be marked resolved.")
            self._change(conn, issue_id, timestamp, status="awaiting_poc", crew_resolved_at=timestamp,
                         completion_note=note, resolution_deadline=None, escalated_at=None, escalation_reason=None)
            self._withdraw_offers(conn, issue_id, timestamp, "The crew head marked the ticket resolved.")
            self._history(conn, issue_id, "crew_resolved", timestamp, staff_id,
                          {"note": note, "poc_check_required": True})
            return self._snapshot(conn, issue_id)

    def confirm(self, issue_id, actor_id, resolved: bool, note="", expected_version=None):
        """The POC, or the organizer, closes a resolved ticket or reopens it."""
        actor_id = _text(actor_id, "actor id", 200)
        if type(resolved) is not bool:
            raise StoreError("invalid_request", "resolved must be true or false.")
        if not isinstance(note, str) or len(note) > 1000:
            raise StoreError("invalid_request", "Invalid confirmation note.")
        timestamp = float(self._now())
        with self._tx() as conn:
            row = self._row(conn, issue_id)
            event = self._event(conn, row["event_id"])
            if actor_id not in (event["poc_id"], event["organizer_id"]):
                raise StoreError("wrong_actor", "Only the POC or the organizer can close or reopen this ticket.")
            if row["status"] == "closed" and resolved:
                return self._snapshot(conn, issue_id)
            self._version(row, expected_version)
            if row["status"] != "awaiting_poc":
                raise StoreError("invalid_transition", "Wait until the crew head marks the ticket resolved.")
            if resolved:
                self._close(conn, issue_id, timestamp, actor_id, {"note": note})
            else:
                # While the ticket waited for the POC its crew was free, so some
                # may now be working elsewhere. Release them; empty roles refill.
                seated = conn.execute("""SELECT staff_id, role FROM crew WHERE issue_id=?
                    AND released_at IS NULL""", (issue_id,)).fetchall()
                taken = [seat for seat in seated if self._busy(conn, seat["staff_id"]) is not None]
                for seat in taken:
                    conn.execute("UPDATE crew SET released_at=? WHERE issue_id=? AND staff_id=? AND released_at IS NULL",
                                 (timestamp, issue_id, seat["staff_id"]))
                    self._history(conn, issue_id, "crew_released", timestamp, "system",
                                  {"staff_id": seat["staff_id"], "role": seat["role"],
                                   "reason": "Busy on another ticket when this one was reopened."})
                head_kept = not any(seat["role"] == "crew_head" for seat in taken)
                follow_up_at = timestamp + self._settings(conn, row["event_id"])["resolution_timeout_seconds"]
                self._change(conn, issue_id, timestamp, status="in_progress" if head_kept else "forming_crew",
                             crew_head_id=row["crew_head_id"] if head_kept else None, crew_resolved_at=None,
                             completion_note=None, reopen_count=row["reopen_count"] + 1,
                             resolution_deadline=follow_up_at if head_kept else None,
                             escalated_at=None, escalation_reason=None)
                self._history(conn, issue_id, "reopened", timestamp, actor_id,
                              {"note": note, "crew_head_id": row["crew_head_id"] if head_kept else None})
                self._form_crew(conn, issue_id, timestamp)
            return self._snapshot(conn, issue_id)

    def _close(self, conn, issue_id, timestamp, actor, details):
        self._change(conn, issue_id, timestamp, status="closed", closed_at=timestamp,
                     resolution_deadline=None, resume_status=None)
        conn.execute("UPDATE crew SET released_at=? WHERE issue_id=? AND released_at IS NULL", (timestamp, issue_id))
        self._withdraw_offers(conn, issue_id, timestamp, "The ticket closed.")
        self._history(conn, issue_id, "closed", timestamp, actor, details)
        self._unblock_dependents(conn, issue_id, timestamp)

    def _unblock_dependents(self, conn, child_id, timestamp):
        parents = conn.execute("SELECT parent_id FROM dependencies WHERE child_id=?", (child_id,)).fetchall()
        for parent in parents:
            row = self._row(conn, parent["parent_id"])
            if row["status"] != "blocked" or self._blocked(conn, row["issue_id"]):
                continue
            if row["is_parent"]:
                self._close(conn, row["issue_id"], timestamp, "system",
                            {"note": "Every department ticket is closed.", "last_closed_child": child_id})
            else:
                status = row["resume_status"] or "forming_crew"
                self._change(conn, row["issue_id"], timestamp, status=status, resume_status=None)
                self._history(conn, row["issue_id"], "dependencies_cleared", timestamp, "system",
                              {"resumed_status": status, "last_closed_child": child_id})

    def request_escalation(self, issue_id, actor_id, note="", expected_version=None, idempotency_key=None):
        """Record organizer review without replacing crew or notifying a human."""
        actor_id = _text(actor_id, "actor id", 200)
        if not isinstance(note, str) or len(note) > 1000:
            raise StoreError("invalid_request", "Invalid organizer-review note.")
        note = note.strip() or "Organizer review requested."
        key = _text(idempotency_key, "request id", 200) if idempotency_key is not None else None
        key_hash = hashlib.sha256(key.encode()).hexdigest() if key else None
        request_hash = hashlib.sha256(_json({"note": note}).encode()).hexdigest()
        timestamp = float(self._now())
        with self._tx() as conn:
            row = self._row(conn, issue_id)
            event = self._event(conn, row["event_id"])
            if actor_id not in (row["reporter_id"], event["organizer_id"], event["poc_id"]):
                raise StoreError("wrong_actor", "Only the original reporter, the POC or the organizer can request escalation for this issue.")
            if row["status"] == "closed":
                raise StoreError("invalid_transition", "A closed issue cannot be escalated. Report a new unresolved problem.")
            if row["status"] == "awaiting_poc":
                raise StoreError("invalid_transition", "The crew head has marked it resolved. The POC must now close it or reopen it.")
            previous = conn.execute("""SELECT timestamp,details FROM issue_history
                WHERE issue_id=? AND event='organizer_review_requested' AND actor_id=?
                ORDER BY event_id DESC""", (issue_id, actor_id)).fetchall()
            for entry in previous:
                details = json.loads(entry["details"])
                same_key = key_hash is not None and details.get("request_key_hash") == key_hash
                same_active_request = (key_hash is None and row["escalated_at"] is not None
                                       and entry["timestamp"] >= row["escalated_at"]
                                       and details.get("request_hash") == request_hash)
                if same_key or same_active_request:
                    if details.get("request_hash") != request_hash:
                        raise StoreError("idempotency_conflict", "This review request ID was already used with a different note.")
                    return self._snapshot(conn, issue_id)
            self._version(row, expected_version)
            # Review metadata must not make the crew's open cards stale.
            # No operational fields or deadlines are changed.
            self._change(conn, issue_id, timestamp, bump=False,
                         escalated_at=row["escalated_at"] if row["escalated_at"] is not None else timestamp,
                         escalation_reason=row["escalation_reason"] or "organizer_review_requested")
            self._history(conn, issue_id, "organizer_review_requested", timestamp, actor_id,
                          {"note": note, "request_key_hash": key_hash, "request_hash": request_hash,
                           "organizer_notification_sent": False, "crew_responsibility_unchanged": True})
            return self._snapshot(conn, issue_id)

    def link_dependency(self, parent_id, child_id, actor_id):
        actor_id = _text(actor_id, "actor id", 200)
        timestamp = float(self._now())
        with self._tx() as conn:
            parent = self._row(conn, parent_id)
            child = self._row(conn, child_id)
            event = self._event(conn, parent["event_id"])
            if actor_id not in (parent["crew_head_id"], event["organizer_id"], event["poc_id"]):
                raise StoreError("wrong_actor", "Only the crew head, the POC or the organizer can link prerequisites.")
            if parent["event_id"] != child["event_id"]:
                raise StoreError("cross_event_dependency", "Dependencies must belong to the same event.")
            if parent_id == child_id:
                raise StoreError("dependency_cycle", "An issue cannot depend on itself.")
            if parent["status"] in ("closed", "awaiting_poc"):
                raise StoreError("invalid_transition", "Do not add prerequisites after the ticket is marked resolved.")
            cycle = conn.execute("""WITH RECURSIVE descendants(issue_id) AS (
                SELECT child_id FROM dependencies WHERE parent_id=?
                UNION SELECT d.child_id FROM dependencies d JOIN descendants x ON d.parent_id=x.issue_id
                ) SELECT 1 FROM descendants WHERE issue_id=? LIMIT 1""", (child_id, parent_id)).fetchone()
            if cycle:
                raise StoreError("dependency_cycle", "This dependency would create a cycle.")
            exists = conn.execute("SELECT 1 FROM dependencies WHERE parent_id=? AND child_id=?", (parent_id, child_id)).fetchone()
            if exists:
                return self._snapshot(conn, parent_id)
            conn.execute("INSERT INTO dependencies VALUES(?,?)", (parent_id, child_id))
            if child["status"] != "closed":
                resume = parent["resume_status"] if parent["status"] == "blocked" else parent["status"]
                self._change(conn, parent_id, timestamp, status="blocked", resume_status=resume)
            else:
                self._change(conn, parent_id, timestamp)
            self._history(conn, parent_id, "dependency_linked", timestamp, actor_id,
                          {"child_id": child_id, "child_status": child["status"],
                           "note": "A crew/reporting workflow dependency; not a diagnosis or safety certification."})
            return self._snapshot(conn, parent_id)

    # ------------------------------------------------------------------
    # Timers
    # ------------------------------------------------------------------

    def _tick_conn(self, conn, event_id, timestamp):
        changed = set()
        expired = conn.execute(f"""SELECT o.* FROM offers o JOIN issues i ON i.issue_id=o.issue_id
            WHERE i.event_id=? AND o.status='pending' AND o.expires_at<=?
            ORDER BY {_PRIORITY_ORDER},i.created_at,o.offer_id""", (event_id, timestamp)).fetchall()
        # Close every expired offer before offering again, so an expired
        # reservation cannot keep someone from a ticket that needs them.
        for offer in expired:
            self._close_offer(conn, offer["offer_id"], "expired", timestamp)
            self._history(conn, offer["issue_id"], "offer_timed_out", timestamp, "system",
                          {"staff_id": offer["staff_id"], "role": offer["role"]})
            changed.add(offer["issue_id"])
        # Any open ticket may fill an empty role now, most urgent first.
        open_tickets = conn.execute(f"""SELECT issue_id FROM issues WHERE event_id=? AND is_parent=0
            AND status IN ({_OPEN_STATUSES_SQL})
            ORDER BY {_PRIORITY_ORDER},created_at,issue_id""", (event_id,)).fetchall()
        for row in open_tickets:
            if self._form_crew(conn, row["issue_id"], timestamp):
                changed.add(row["issue_id"])
        overdue = conn.execute("""SELECT * FROM issues WHERE event_id=? AND crew_head_id IS NOT NULL
            AND status IN ('in_progress','blocked') AND resolution_deadline<=?
            AND escalated_at IS NULL""", (event_id, timestamp)).fetchall()
        for row in overdue:
            self._change(conn, row["issue_id"], timestamp, escalated_at=timestamp,
                         escalation_reason="resolution_follow_up_overdue", resolution_deadline=None)
            self._history(conn, row["issue_id"], "follow_up_escalated", timestamp, "system",
                          {"poc_id": self._event(conn, event_id)["poc_id"],
                           "crew_head_retains_responsibility": True,
                           "note": "Follow-up required; no automatic completion or arrival claim."})
            changed.add(row["issue_id"])
        return sorted(changed)

    def tick(self, event_id):
        with self._tx() as conn:
            self._event(conn, event_id)
            changed = self._tick_conn(conn, event_id, float(self._now()))
            return [self._snapshot(conn, issue_id) for issue_id in changed]
