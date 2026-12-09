"""Per-ticket crew formation, crew-head resolution and POC closure, on Postgres.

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
   ``forming_crew`` and free leads keep being asked.
4. The crew head marks the ticket resolved (``awaiting_poc``). The POC, or the
   organizer, closes it, which releases the crew, or reopens it: same crew
   head, back to ``in_progress``.
5. A problem for two or more departments becomes a parent ticket in
   ``blocked`` with one child ticket per department. The parent closes itself
   when every child ticket is closed.

Storage is the Supabase star schema (supabase/migrations). The app's words map
onto it like this: an *event* is a ``dim_client`` with one ``dim_site`` (code
``main``); departments, locations and people are ``dim_department``,
``dim_location`` and ``dim_member`` (crew are workers; the organizer, POC and
reporters are members too); an *issue* is a ``fact_ticket`` whose ``ref`` is
the issue id; offers, crew seats and history are ``fact_crew_offer``,
``fact_crew_assignment`` and ``fact_ticket_event``. Callers keep using the
text ids (``plant``, ``staff_ravi``, ``ER-1A2B3C4D``) and epoch-second floats.

Writes take a per-client advisory lock, so two requests for one client never
interleave (the same guarantee SQLite's single writer gave). All actors passed
here must already be authenticated by the controller. This engine records crew
reports; it never diagnoses a hazard or certifies a site safe.
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import hashlib
import json
import re
import secrets
import time
from typing import Callable

from psycopg import sql
from psycopg.types.json import Jsonb

from . import db
from .presets import WEDDING_DEMO


PRIORITIES = ("low", "medium", "high", "critical")
# Older inputs and chats used two levels.
LEGACY_PRIORITIES = {"normal": "medium", "urgent": "high"}
ORGANIZER = "organizer_demo"
DEFAULT_CREW_SIZE = 3
DEFAULT_MAX_HEAD_ATTEMPTS = 3
OPEN_STATUSES = ("forming_crew", "in_progress", "blocked")
SITE_CODE = "main"
_LOCK_NAMESPACE = 7311
# SQL fragments built from the constants above (module data, never caller input).
_OPEN_STATUSES_SQL = ",".join(f"'{status}'" for status in OPEN_STATUSES)
_PRIORITY_ORDER = ("CASE t.priority " + " ".join(
    f"WHEN '{name}' THEN {rank}" for rank, name in enumerate(reversed(PRIORITIES))) + " END")
# App field name -> fact_ticket column, for the few that differ.
_COLUMNS = {"resolution_deadline": "follow_up_due_at"}
_TIME_COLUMNS = {"started_at", "crew_formed_at", "crew_resolved_at", "closed_at", "follow_up_due_at",
                 "escalated_at"}
_TICKET = f"""SELECT t.*, t.ref AS issue_id, c.code AS event_id, d.code AS category, l.name AS location,
    r.code AS reporter_id, t.title AS summary, h.code AS crew_head_id, t.follow_up_due_at AS resolution_deadline,
    (SELECT s.is_synthetic FROM dim_site s WHERE s.client_id = t.client_id AND s.code = '{SITE_CODE}') AS event_synthetic
    FROM fact_ticket t
    JOIN dim_client c ON c.id = t.client_id
    JOIN dim_department d ON d.id = t.department_id
    JOIN dim_location l ON l.id = t.location_id
    JOIN dim_member r ON r.id = t.raised_by_member_id
    LEFT JOIN dim_member h ON h.id = t.crew_head_member_id"""
# The ticket holding person ``m``: an open offer, or a seat on an open ticket.
_BUSY_REF = f"""SELECT t.ref FROM fact_crew_offer o JOIN fact_ticket t ON t.id = o.ticket_id
        WHERE o.member_id = m.id AND o.status = 'offered'
    UNION ALL
    SELECT t.ref FROM fact_crew_assignment a JOIN fact_ticket t ON t.id = a.ticket_id
        WHERE a.member_id = m.id AND a.released_at IS NULL AND t.status IN ({_OPEN_STATUSES_SQL})
    LIMIT 1"""
# What an issue snapshot shows; internal keys (numeric ids, date keys, metrics) stay inside.
_SNAPSHOT_FIELDS = ("issue_id", "event_id", "reporter_id", "summary", "category", "location", "priority",
                    "status", "version", "is_parent", "crew_size_target", "crew_head_id", "resume_status",
                    "started_at", "crew_formed_at", "crew_resolved_at", "closed_at", "resolution_deadline",
                    "completion_note", "reopen_count", "escalated_at", "escalation_reason", "sla_due_at",
                    "created_at", "updated_at")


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


def _at(seconds):
    """Epoch seconds -> timestamptz value."""
    return None if seconds is None else datetime.fromtimestamp(seconds, tz=timezone.utc)


def _plain(row):
    """A database row with timestamps as epoch seconds, as callers expect."""
    return {key: value.timestamp() if isinstance(value, datetime) else value for key, value in row.items()}


class EventStore:
    def __init__(self, database_url: str | None = None, now: Callable[[], float] = time.time,
                 offer_timeout_seconds: int = 60, resolution_timeout_seconds: int = 300,
                 schema: str = "public"):
        self._now = now
        if type(offer_timeout_seconds) is not int or offer_timeout_seconds < 1:
            raise ValueError("Offer timeout must be a positive integer.")
        if type(resolution_timeout_seconds) is not int or resolution_timeout_seconds < 1:
            raise ValueError("Follow-up timeout must be a positive integer.")
        self.offer_timeout_seconds = offer_timeout_seconds
        self.resolution_timeout_seconds = resolution_timeout_seconds
        self.database_url = database_url or db.database_url()
        self.schema = schema
        self._profiles = {}
        self._pool = db.pool(self.database_url, schema)
        with self._tx(write=False) as conn:
            ready = conn.execute("""SELECT 1 FROM information_schema.columns WHERE table_schema = %s
                AND table_name = 'fact_ticket' AND column_name = 'is_parent'""", (schema,)).fetchone()
        if ready is None:
            raise StoreError("schema_missing", f"Schema {schema} is missing the EventRelay tables. "
                             "Apply every file in supabase/migrations first.")

    @contextmanager
    def _tx(self, write=True):
        """One transaction. Commits when the block ends normally, rolls back on error."""
        with self._pool.connection() as conn:
            if not write:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield conn

    @staticmethod
    def _lock(conn, client_id):
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (_LOCK_NAMESPACE, int(client_id)))

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _event_where(conn, where, value):
        row = conn.execute(f"""SELECT c.id AS client_id, c.code AS event_id, c.name, s.id AS site_id,
                s.objective, s.is_synthetic AS synthetic, s.organizer_member_id, s.poc_member_id,
                o.code AS organizer_id, p.code AS poc_id
            FROM dim_client c JOIN dim_site s ON s.client_id = c.id AND s.code = '{SITE_CODE}'
            LEFT JOIN dim_member o ON o.id = s.organizer_member_id
            LEFT JOIN dim_member p ON p.id = s.poc_member_id
            WHERE {where}""", (value,)).fetchone()
        if row is None:
            raise StoreError("unknown_event", "The event is not configured.")
        return row

    def _event(self, conn, event_id, lock=False):
        _text(event_id, "event id", 120)
        event = self._event_where(conn, "c.code = %s", event_id)
        if lock:
            self._lock(conn, event["client_id"])
        return event

    def _event_of(self, conn, row):
        return self._event_where(conn, "c.id = %s", row["client_id"])

    @staticmethod
    def _ticket(conn, where, value):
        row = conn.execute(f"{_TICKET} WHERE {where}", (value,)).fetchone()
        if row is None:
            raise StoreError("unknown_issue", "The issue does not exist.")
        row = _plain(row)
        if row["crew_head_id"] is None and row["status"] == "closed":
            # A closed ticket has released its crew; it still names its last crew head.
            last = conn.execute("""SELECT m.code FROM fact_crew_assignment a JOIN dim_member m ON m.id = a.member_id
                WHERE a.ticket_id = %s AND a.role = 'crew_head' ORDER BY a.joined_at DESC, a.id DESC LIMIT 1""",
                (row["id"],)).fetchone()
            row["crew_head_id"] = last["code"] if last else None
        return row

    def _row(self, conn, issue_id, lock=False):
        _text(issue_id, "issue id", 120)
        if lock:
            found = conn.execute("SELECT client_id FROM fact_ticket WHERE ref = %s", (issue_id,)).fetchone()
            if found is None:
                raise StoreError("unknown_issue", "The issue does not exist.")
            self._lock(conn, found["client_id"])
        return self._ticket(conn, "t.ref = %s", issue_id)

    def _row_by_id(self, conn, ticket_id):
        return self._ticket(conn, "t.id = %s", ticket_id)

    @staticmethod
    def _department(conn, department_id):
        return conn.execute("SELECT * FROM dim_department WHERE id = %s", (department_id,)).fetchone()

    @staticmethod
    def _member(conn, client_id, code):
        return conn.execute("SELECT * FROM dim_member WHERE client_id = %s AND code = %s",
                            (client_id, code)).fetchone()

    def _person(self, conn, client_id, code, role, name=None):
        """The member with this code, created (e.g. a first-time reporter) if missing."""
        conn.execute("""INSERT INTO dim_member(client_id, code, full_name, role, availability)
            VALUES (%s, %s, %s, %s, 'off') ON CONFLICT DO NOTHING""",
            (client_id, code, name or code, role))
        return self._member(conn, client_id, code)

    @staticmethod
    def _version(row, expected_version):
        if expected_version is not None and (type(expected_version) is not int or row["version"] != expected_version):
            raise StoreError("stale_version", "This issue changed. Refresh it before acting.")

    @staticmethod
    def _history(conn, ticket_id, event, timestamp, actor, details):
        # One statement: the ticket's current version and the actor's member id are looked up in place.
        conn.execute("""INSERT INTO fact_ticket_event(ticket_id, client_id, actor_member_id, actor_label,
                event_type, version, details, created_at)
            SELECT t.id, t.client_id, m.id, %s, %s, t.version, %s, %s FROM fact_ticket t
            LEFT JOIN dim_member m ON m.client_id = t.client_id AND m.code = %s AND %s <> 'system'
            WHERE t.id = %s""",
            (actor, event, Jsonb(details), _at(timestamp), actor, actor, ticket_id))

    @staticmethod
    def _notify(conn, row, member_id, kind, message, timestamp):
        """Record a notification. Delivering it (web app, SMS) is a later step."""
        if member_id is not None:
            conn.execute("""INSERT INTO notification(client_id, member_id, ticket_id, type, message, sent_at)
                VALUES (%s, %s, %s, %s, %s, %s)""",
                (row["client_id"], member_id, row["id"], kind, message, _at(timestamp)))

    @staticmethod
    def _change(conn, ticket_id, timestamp, bump=True, **values):
        """Update ticket fields. ``bump=False`` leaves the version alone (metrics, reviews)."""
        assignments = []
        params = []
        for name, value in values.items():
            column = _COLUMNS.get(name, name)
            assignments.append(sql.SQL("{} = %s").format(sql.Identifier(column)))
            params.append(_at(value) if column in _TIME_COLUMNS else value)
        if bump:
            assignments.append(sql.SQL("version = version + 1"))
        if not assignments:
            assignments.append(sql.SQL("version = version"))   # still touches updated_at
        conn.execute(sql.SQL("UPDATE fact_ticket SET {} WHERE id = %s").format(sql.SQL(", ").join(assignments)),
                     (*params, ticket_id))

    @staticmethod
    def _blocked(conn, ticket_id):
        return [row["ref"] for row in conn.execute("""SELECT c.ref FROM ticket_dependency d
                JOIN fact_ticket c ON c.id = d.child_ticket_id WHERE d.parent_ticket_id = %s AND c.status <> 'closed'
                ORDER BY c.ref""", (ticket_id,)).fetchall()]

    @staticmethod
    def _busy(conn, member_id):
        """The ticket holding this person: an open offer or a seat on an open ticket."""
        return conn.execute(f"SELECT ({_BUSY_REF}) AS issue_id FROM dim_member m WHERE m.id = %s",
                            (member_id,)).fetchone()["issue_id"]

    @staticmethod
    def _close_offer(conn, offer_id, status, timestamp, note=None):
        # Only real answers (accepted, rejected) carry a response time.
        answered = status in ("accepted", "rejected")
        conn.execute("UPDATE fact_crew_offer SET status = %s, responded_at = %s, note = %s WHERE id = %s",
                     (status, _at(timestamp) if answered else None, note, offer_id))

    def _withdraw_offers(self, conn, ticket_id, timestamp, reason):
        withdrawn = conn.execute("""UPDATE fact_crew_offer SET status = 'withdrawn', note = %s
            WHERE ticket_id = %s AND status = 'offered'""", (reason, ticket_id)).rowcount
        if withdrawn:
            self._history(conn, ticket_id, "offers_withdrawn", timestamp, "system",
                          {"count": withdrawn, "reason": reason})

    # ------------------------------------------------------------------
    # Crew formation
    # ------------------------------------------------------------------

    def _candidate(self, conn, row, lead):
        """Next free person for a role, in offer order; None if nobody is left.

        Member offers go to people who cannot lead first, so the leads stay
        free in case the crew head declines.
        """
        return conn.execute(f"""SELECT m.* FROM dim_member m
            WHERE m.client_id = %s AND m.department_id = %s AND m.role = 'worker' AND m.is_active
            AND m.availability = 'on_shift' {"AND m.can_lead" if lead else ""}
            AND NOT EXISTS (SELECT 1 FROM fact_crew_offer o WHERE o.ticket_id = %s AND o.member_id = m.id)
            AND NOT EXISTS ({_BUSY_REF})
            ORDER BY {"" if lead else "m.can_lead,"} m.rank, m.code LIMIT 1""",
            (row["client_id"], row["department_id"], row["id"])).fetchone()

    def _make_offer(self, conn, row, department, member, role, timestamp, actor):
        accept_by = timestamp + department["offer_timeout_seconds"]
        conn.execute("""INSERT INTO fact_crew_offer(ticket_id, client_id, department_id, member_id, offered_role,
                status, offered_at, expires_at) VALUES (%s, %s, %s, %s, %s, 'offered', %s, %s)""",
            (row["id"], row["client_id"], row["department_id"], member["id"], role, _at(timestamp), _at(accept_by)))
        self._history(conn, row["id"], "offered", timestamp, actor,
                      {"staff_id": member["code"], "staff_name": member["full_name"], "role": role,
                       "accept_by": accept_by})
        label = "crew head" if role == "crew_head" else "crew member"
        self._notify(conn, row, member["id"], "crew_offer",
                     f"{row['issue_id']}: join as {label} for {row['summary'][:200]}", timestamp)

    def _form_crew(self, conn, ticket_id, timestamp, actor="system"):
        """Offer every empty role on an open ticket. Returns True if anything changed.

        Offers never change the ticket's version: they do not touch what an
        open card shows the reporter, crew head or POC.
        """
        row = self._row_by_id(conn, ticket_id)
        if row["is_parent"] or row["status"] not in OPEN_STATUSES:
            return False
        department = self._department(conn, row["department_id"])
        changed = False
        head_offer_open = conn.execute("""SELECT 1 FROM fact_crew_offer WHERE ticket_id = %s
            AND offered_role = 'crew_head' AND status = 'offered'""", (ticket_id,)).fetchone()
        if row["crew_head_member_id"] is None and not head_offer_open:
            tried = conn.execute("""SELECT COUNT(*) AS n FROM fact_crew_offer WHERE ticket_id = %s
                AND offered_role = 'crew_head'""", (ticket_id,)).fetchone()["n"]
            # Running out of attempts only escalates: the head role keeps going
            # to anyone free who can lead, so the ticket is never stuck.
            candidate = self._candidate(conn, row, lead=True)
            if candidate is not None:
                self._make_offer(conn, row, department, candidate, "crew_head", timestamp, actor)
                changed = True
            too_many = tried >= department["max_head_attempts"]
            if (candidate is None or too_many) and row["escalation_reason"] != "no_crew_head":
                reason = (f"No crew head accepted after {tried} offers." if too_many
                          else "Nobody who can lead this department's crew is free.")
                event = self._event_of(conn, row)
                self._change(conn, ticket_id, timestamp, escalated_at=row["escalated_at"] or timestamp,
                             escalation_reason="no_crew_head")
                self._history(conn, ticket_id, "escalated", timestamp, actor,
                              {"reason": reason + " The POC must arrange a crew head.",
                               "poc_id": event["poc_id"], "head_offers_made": tried})
                self._notify(conn, row, event["poc_member_id"], "escalation",
                             f"{row['issue_id']}: {reason} Please arrange a crew head.", timestamp)
                changed = True
        filled = conn.execute("""SELECT
            (SELECT COUNT(*) FROM fact_crew_assignment WHERE ticket_id = %s AND role = 'crew_member'
                AND released_at IS NULL) +
            (SELECT COUNT(*) FROM fact_crew_offer WHERE ticket_id = %s AND offered_role = 'crew_member'
                AND status = 'offered') AS n""", (ticket_id, ticket_id)).fetchone()["n"]
        for _ in range(row["crew_size_target"] - filled):
            candidate = self._candidate(conn, row, lead=False)
            if candidate is None:
                break
            self._make_offer(conn, row, department, candidate, "crew_member", timestamp, actor)
            changed = True
        return changed

    def _join(self, conn, row, offer, member, timestamp):
        """Seat the person who accepted. A crew head's acceptance starts the work."""
        ticket_id = row["id"]
        self._close_offer(conn, offer["id"], "accepted", timestamp)
        # Seating the crew head also sets fact_ticket.crew_head_member_id (database trigger).
        conn.execute("""INSERT INTO fact_crew_assignment(ticket_id, client_id, department_id, member_id, offer_id,
                role, joined_at) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (ticket_id, row["client_id"], row["department_id"], member["id"], offer["id"],
             offer["offered_role"], _at(timestamp)))
        if offer["offered_role"] == "crew_head":
            follow_up_at = timestamp + self._department(conn, row["department_id"])["resolution_timeout_seconds"]
            values = {"resolution_deadline": follow_up_at}
            if row["started_at"] is None:
                values["started_at"] = timestamp
            if row["status"] == "blocked":
                values["resume_status"] = "in_progress"
            else:
                values["status"] = "in_progress"
            if row["escalation_reason"] == "no_crew_head":
                values.update(escalated_at=None, escalation_reason=None)
            self._change(conn, ticket_id, timestamp, **values)
            self._history(conn, ticket_id, "crew_head_accepted", timestamp, member["code"],
                          {"follow_up_at": follow_up_at,
                           "note": "Work starts now. The follow-up deadline is not an arrival promise."})
            self._notify(conn, row, member["id"], "role_confirmed",
                         f"{row['issue_id']}: you are the crew head. Work starts now.", timestamp)
        else:
            self._history(conn, ticket_id, "crew_member_joined", timestamp, member["code"], {})
        row = self._row_by_id(conn, ticket_id)
        if row["crew_formed_at"] is None and row["crew_head_member_id"] is not None:
            members = conn.execute("""SELECT COUNT(*) AS n FROM fact_crew_assignment WHERE ticket_id = %s
                AND role = 'crew_member' AND released_at IS NULL""", (ticket_id,)).fetchone()["n"]
            if members >= row["crew_size_target"]:
                self._change(conn, ticket_id, timestamp, bump=False, crew_formed_at=timestamp)
                self._history(conn, ticket_id, "crew_formed", timestamp, "system",
                              {"crew_head_id": row["crew_head_id"], "members": members})

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def _snapshot(self, conn, issue_id):
        row = self._row(conn, issue_id)
        ticket_id = row["id"]
        result = {field: row[field] for field in _SNAPSHOT_FIELDS}
        # Independent reads, sent together: one round trip instead of five.
        with conn.pipeline():
            offers = conn.execute("""SELECT o.id AS offer_id, m.code AS staff_id,
                    m.full_name AS staff_name, o.offered_role AS role, o.offered_at, o.expires_at
                FROM fact_crew_offer o JOIN dim_member m ON m.id = o.member_id
                WHERE o.ticket_id = %s AND o.status = 'offered' ORDER BY o.id""", (ticket_id,))
            crew = conn.execute("""SELECT m.code AS staff_id, m.full_name AS name,
                    a.role, a.joined_at, a.released_at
                FROM fact_crew_assignment a JOIN dim_member m ON m.id = a.member_id WHERE a.ticket_id = %s
                ORDER BY a.role, a.joined_at, m.code""", (ticket_id,))
            events = conn.execute("""SELECT id, event_type, created_at, actor_label, version, details
                FROM fact_ticket_event WHERE ticket_id = %s ORDER BY id""", (ticket_id,))
            blocked = conn.execute("""SELECT c.ref FROM ticket_dependency d
                    JOIN fact_ticket c ON c.id = d.child_ticket_id WHERE d.parent_ticket_id = %s
                    AND c.status <> 'closed' ORDER BY c.ref""", (ticket_id,))
            dependencies = conn.execute("""SELECT c.ref AS issue_id, c.status,
                    c.title AS summary, d.code AS category
                FROM ticket_dependency x JOIN fact_ticket c ON c.id = x.child_ticket_id
                JOIN dim_department d ON d.id = c.department_id
                WHERE x.parent_ticket_id = %s ORDER BY c.ref""", (ticket_id,))
            result["offers"] = [_plain(item) for item in offers.fetchall()]
            result["crew"] = [_plain(item) for item in crew.fetchall()]
            history = events.fetchall()
            result["blocked_by"] = [item["ref"] for item in blocked.fetchall()]
            result["dependencies"] = [dict(item) for item in dependencies.fetchall()]
        head_names = [seat["name"] for seat in result["crew"]
                      if seat["role"] == "crew_head" and seat["staff_id"] == row["crew_head_id"]]
        result["crew_head_name"] = head_names[-1] if head_names else None
        result["members_joined"] = sum(seat["role"] == "crew_member" for seat in result["crew"])
        result["events"] = [{"event_id": item["id"], "event": item["event_type"],
                             "timestamp": item["created_at"].timestamp(), "actor_id": item["actor_label"],
                             "version": item["version"], "details": item["details"]} for item in history]
        result["history"] = result["events"]
        result["escalated"] = row["escalated_at"] is not None
        result["follow_up_at"] = row["resolution_deadline"]
        result["synthetic"] = bool(row["event_synthetic"])
        return result

    def issue(self, issue_id):
        with self._tx(False) as conn:
            return self._snapshot(conn, issue_id)

    def list_issues(self, event_id, open_only=False):
        """Every ticket of the event, oldest first; ``open_only`` skips closed ones."""
        with self._tx(False) as conn:
            event = self._event(conn, event_id)
            rows = conn.execute(f"""SELECT ref FROM fact_ticket WHERE client_id = %s
                {"AND status <> 'closed'" if open_only else ""} ORDER BY created_at, ref""",
                (event["client_id"],)).fetchall()
            return [self._snapshot(conn, row["ref"]) for row in rows]

    def event_profile(self, event_id):
        """Departments, locations and objective that drive routing and wording.

        Read on almost every message, and only ``configure_event`` changes it,
        so it is cached per store.
        """
        if event_id not in self._profiles:
            self._profiles[event_id] = self._load_profile(event_id)
        return copy.deepcopy(self._profiles[event_id])

    def _load_profile(self, event_id):
        with self._tx(False) as conn:
            event = self._event(conn, event_id)
            departments = [{"department_id": row["code"], "name": row["name"], "handles": row["handles"],
                            "keywords": list(row["keywords"]), "crew_size": row["default_crew_size"],
                            "max_head_attempts": row["max_head_attempts"]}
                           for row in conn.execute("SELECT * FROM dim_department WHERE client_id = %s ORDER BY id",
                                                   (event["client_id"],))]
            rows = conn.execute("SELECT name, aliases FROM dim_location WHERE site_id = %s ORDER BY position, id",
                                (event["site_id"],)).fetchall()
            aliases = {alias: row["name"] for row in rows for alias in row["aliases"]}
            return {"event_id": event_id, "name": event["name"], "objective": event["objective"],
                    "organizer_id": event["organizer_id"], "poc_id": event["poc_id"],
                    "synthetic": bool(event["synthetic"]),
                    "departments": departments, "locations": [row["name"] for row in rows],
                    "location_aliases": aliases}

    def roster(self, event_id):
        with self._tx(False) as conn:
            event = self._event(conn, event_id)
            rows = conn.execute(f"""SELECT m.id, m.code, m.full_name, m.rank, m.availability, m.can_lead,
                    d.code AS category, d.name AS department, busy.ref AS busy_issue_id
                FROM dim_member m JOIN dim_department d ON d.id = m.department_id
                LEFT JOIN LATERAL ({_BUSY_REF}) busy ON TRUE
                WHERE m.client_id = %s AND m.role = 'worker' AND m.is_active ORDER BY d.id, m.rank, m.code""",
                (event["client_id"],)).fetchall()
            result = []
            for row in rows:
                result.append({"staff_id": row["code"], "event_id": event_id, "name": row["full_name"],
                               "category": row["category"], "rank": row["rank"],
                               "available": row["availability"] == "on_shift", "can_lead": row["can_lead"],
                               "department": row["department"], "busy": row["busy_issue_id"] is not None,
                               "busy_issue_id": row["busy_issue_id"],
                               "role": "crew head or member" if row["can_lead"] else "crew member",
                               "synthetic": bool(event["synthetic"])})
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
        self._profiles.pop(event_id, None)
        name = _text(name, "event name", 300)
        organizer_id = _text(organizer_id, "organizer id", 200)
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
            conn.execute("""INSERT INTO dim_client(code, name, status) VALUES (%s, %s, 'active')
                ON CONFLICT (code) DO NOTHING""", (event_id, name))
            client_id = conn.execute("SELECT id FROM dim_client WHERE code = %s", (event_id,)).fetchone()["id"]
            self._lock(conn, client_id)
            conn.execute("""INSERT INTO dim_site(client_id, code, name, site_type, objective, is_synthetic)
                VALUES (%s, %s, %s, 'event', %s, %s) ON CONFLICT DO NOTHING""",
                (client_id, SITE_CODE, name, objective or "", bool(synthetic)))
            site_id = conn.execute("SELECT id FROM dim_site WHERE client_id = %s AND code = %s",
                                   (client_id, SITE_CODE)).fetchone()["id"]
            department_ids = {}
            for department_id, department in zip(names, departments):
                conn.execute("""INSERT INTO dim_department(client_id, code, name, handles, keywords,
                        default_crew_size, max_head_attempts, offer_timeout_seconds, resolution_timeout_seconds)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (client_id, department_id, _text(department["name"], "department name", 120),
                     department.get("handles", "") or "", Jsonb(list(department.get("keywords", []))),
                     _count(department.get("crew_size", DEFAULT_CREW_SIZE), "crew_size", 0),
                     _count(department.get("max_head_attempts", DEFAULT_MAX_HEAD_ATTEMPTS), "max_head_attempts", 1),
                     offer, follow_up))
                department_ids[department_id] = conn.execute(
                    "SELECT id FROM dim_department WHERE client_id = %s AND code = %s",
                    (client_id, department_id)).fetchone()["id"]
            for position, location in enumerate(locations):
                own = sorted(key for key, value in aliases.items() if value == location)
                conn.execute("""INSERT INTO dim_location(client_id, site_id, name, aliases, position)
                    VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (client_id, site_id, _text(location, "location", 120), Jsonb(own), position))
            ranks = {}
            for member in crew:
                department_id = member["department_id"]
                if department_id not in names:
                    raise StoreError("unknown_category", f"Crew member {member['name']} belongs to an unknown department.")
                rank = ranks.get(department_id, 0)
                ranks[department_id] = rank + 1
                can_lead = bool(member.get("can_lead")) or (department_id not in led and rank == 0)
                conn.execute("""INSERT INTO dim_member(client_id, department_id, code, full_name, role, can_lead,
                        rank, availability) VALUES (%s, %s, %s, %s, 'worker', %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (client_id, department_ids[department_id], member.get("staff_id") or "staff_" + slug(member["name"]),
                     member["name"], can_lead, rank, "on_shift" if member.get("available", True) else "off"))
            organizer = self._person(conn, client_id, organizer_id, "client_admin", "Organizer")
            poc = organizer if poc_id == organizer_id else self._person(conn, client_id, poc_id, "poc", "POC")
            conn.execute("""UPDATE dim_site SET organizer_member_id = COALESCE(organizer_member_id, %s),
                poc_member_id = COALESCE(poc_member_id, %s) WHERE id = %s""", (organizer["id"], poc["id"], site_id))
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
            matches = conn.execute("""SELECT m.id, m.client_id, o.code AS organizer_id FROM dim_member m
                JOIN dim_site s ON s.client_id = m.client_id AND s.code = %s
                LEFT JOIN dim_member o ON o.id = s.organizer_member_id
                WHERE m.code = %s AND m.role = 'worker'""", (SITE_CODE, staff_id)).fetchall()
            if not matches:
                raise StoreError("unknown_staff", "The crew member is not on the configured roster.")
            # The same staff id can exist at two clients; the organizer's own client decides.
            mine = [row for row in matches if row["organizer_id"] == actor_id]
            if not mine:
                raise StoreError("wrong_actor", "Only the event organizer can configure roster availability.")
            if len(mine) > 1:
                raise StoreError("ambiguous_staff", "This staff id exists at more than one of your events.")
            self._lock(conn, mine[0]["client_id"])
            conn.execute("UPDATE dim_member SET availability = %s WHERE id = %s",
                         ("on_shift" if available else "off", mine[0]["id"]))
            return {"staff_id": staff_id, "available": available}

    def configure_timeouts(self, event_id, offer_timeout_seconds, resolution_timeout_seconds,
                           actor_id=ORGANIZER):
        """Organizer configuration for future offers; existing deadlines persist."""
        actor_id = _text(actor_id, "actor id", 200)
        if (type(offer_timeout_seconds) is not int or not 1 <= offer_timeout_seconds <= 86400
                or type(resolution_timeout_seconds) is not int or not 1 <= resolution_timeout_seconds <= 604800):
            raise StoreError("invalid_request", "Use positive configured deadlines of at most one day and one week.")
        with self._tx() as conn:
            event = self._event(conn, event_id, lock=True)
            if actor_id != event["organizer_id"]:
                raise StoreError("wrong_actor", "Only the organizer can configure event deadlines.")
            conn.execute("""UPDATE dim_department SET offer_timeout_seconds = %s, resolution_timeout_seconds = %s
                WHERE client_id = %s""", (offer_timeout_seconds, resolution_timeout_seconds, event["client_id"]))
            return {"event_id": event_id, "offer_timeout_seconds": offer_timeout_seconds,
                    "resolution_timeout_seconds": resolution_timeout_seconds}

    # ------------------------------------------------------------------
    # Chat state (one row per person per event)
    # ------------------------------------------------------------------

    def conversation_state(self, event_id, actor):
        with self._tx(False) as conn:
            event = self._event(conn, event_id)
            row = conn.execute("SELECT state FROM conversation_state WHERE client_id = %s AND actor = %s",
                               (event["client_id"], actor)).fetchone()
            return dict(row["state"]) if row else {}

    def conversation_states(self, event_id):
        """Every person's chat state for an event, ordered by actor."""
        with self._tx(False) as conn:
            event = self._event(conn, event_id)
            rows = conn.execute("SELECT actor, state FROM conversation_state WHERE client_id = %s ORDER BY actor",
                                (event["client_id"],)).fetchall()
            return [(row["actor"], dict(row["state"])) for row in rows]

    def save_conversation_state(self, event_id, actor, state):
        with self._tx() as conn:
            event = self._event(conn, event_id)
            conn.execute("""INSERT INTO conversation_state(client_id, actor, state) VALUES (%s, %s, %s)
                ON CONFLICT (client_id, actor) DO UPDATE SET state = excluded.state, updated_at = now()""",
                (event["client_id"], actor, Jsonb(state)))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _new_issue(self, conn, event, reporter, summary, department, location_id, priority, timestamp,
                   parent=False):
        issue_id = "ER-" + secrets.token_hex(4).upper()
        sla = conn.execute("SELECT target_minutes FROM department_sla WHERE department_id = %s AND priority = %s",
                           (department["id"], priority)).fetchone()
        minutes = sla["target_minutes"] if sla else department["sla_minutes"]
        return conn.execute("""INSERT INTO fact_ticket(ref, client_id, site_id, location_id, department_id,
                raised_by_member_id, poc_member_id, title, priority, status, is_parent, crew_size_target,
                created_at, sla_due_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (issue_id, event["client_id"], event["site_id"], location_id, department["id"], reporter["id"],
             event["poc_member_id"], summary, priority, "blocked" if parent else "forming_crew", parent,
             0 if parent else department["default_crew_size"], _at(timestamp),
             _at(timestamp + minutes * 60))).fetchone()["id"]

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
            event = self._event(conn, event_id, lock=True)
            known = {row["code"]: row for row in conn.execute(
                "SELECT * FROM dim_department WHERE client_id = %s", (event["client_id"],))}
            if (not departments or len(set(map(str, departments))) != len(departments)
                    or any(not isinstance(item, str) or item not in known for item in departments)):
                raise StoreError("unknown_category", "Clarify the issue category before dispatch.")
            places = {row["name"]: row["id"] for row in conn.execute(
                "SELECT id, name FROM dim_location WHERE site_id = %s ORDER BY position, id", (event["site_id"],))}
            if location not in places:
                names = list(places)
                raise StoreError("unknown_location", "Choose " + ", ".join(names[:-1]) +
                                 (" or " if len(names) > 1 else "") + names[-1] + ".")
            previous = conn.execute("""SELECT k.request_hash, t.ref FROM report_key k JOIN fact_ticket t ON t.id = k.ticket_id
                WHERE k.client_id = %s AND k.reporter_key = %s AND k.key_hash = %s""",
                (event["client_id"], reporter_id, key_hash)).fetchone()
            if previous:
                if previous["request_hash"] != request_hash:
                    raise StoreError("idempotency_conflict", "This request key belongs to a different report.")
                return self._snapshot(conn, previous["ref"])
            self._tick_conn(conn, event, timestamp)
            reporter = self._person(conn, event["client_id"], reporter_id, "reporter")
            split = len(departments) > 1
            ticket_id = self._new_issue(conn, event, reporter, summary, known[departments[0]], places[location],
                                        priority, timestamp, parent=split)
            conn.execute("""INSERT INTO report_key(client_id, reporter_key, key_hash, request_hash, ticket_id)
                VALUES (%s, %s, %s, %s, %s)""", (event["client_id"], reporter_id, key_hash, request_hash, ticket_id))
            issue_id = self._row_by_id(conn, ticket_id)["issue_id"]
            if not split:
                self._history(conn, ticket_id, "reported", timestamp, reporter_id,
                              {"category": category, "location": location})
                self._form_crew(conn, ticket_id, timestamp)
                return self._snapshot(conn, issue_id)
            self._history(conn, ticket_id, "reported", timestamp, reporter_id,
                          {"departments": departments, "location": location})
            children = []
            for department_id in departments:
                child_id = self._new_issue(conn, event, reporter, summary, known[department_id], places[location],
                                           priority, timestamp)
                child_ref = self._row_by_id(conn, child_id)["issue_id"]
                conn.execute("""INSERT INTO ticket_dependency(parent_ticket_id, child_ticket_id, client_id)
                    VALUES (%s, %s, %s)""", (ticket_id, child_id, event["client_id"]))
                self._history(conn, child_id, "reported", timestamp, reporter_id,
                              {"category": department_id, "location": location, "parent_id": issue_id})
                self._form_crew(conn, child_id, timestamp)
                children.append(child_ref)
            self._history(conn, ticket_id, "split", timestamp, "system",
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
            row = self._row(conn, issue_id, lock=True)
            member = self._member(conn, row["client_id"], staff_id)
            offer = (conn.execute("SELECT * FROM fact_crew_offer WHERE ticket_id = %s AND member_id = %s",
                                  (row["id"], member["id"])).fetchone() if member else None)
            if offer is None:
                raise StoreError("wrong_actor", "Only a crew member with an offer on this ticket can respond.")
            if offer["status"] != "offered":
                raise StoreError("invalid_transition", "This offer was already answered or has closed.")
            # Some outcomes must be saved before the error is raised: they leave
            # the transaction (which commits) and are raised afterwards.
            if timestamp >= offer["expires_at"].timestamp():
                self._tick_conn(conn, self._event_of(conn, row), timestamp)
                error = StoreError("offer_expired", "The reply deadline passed and the role was offered to someone else.")
            elif member["availability"] != "on_shift":
                self._close_offer(conn, offer["id"], "withdrawn", timestamp, "unavailable")
                self._history(conn, row["id"], "offer_withdrawn", timestamp, "system",
                              {"staff_id": staff_id, "role": offer["offered_role"],
                               "reason": "Availability was withdrawn before acceptance."})
                self._form_crew(conn, row["id"], timestamp)
                error = StoreError("staff_unavailable",
                                   "This crew member became unavailable; the role was offered to someone else.")
            else:
                if decision == "decline":
                    self._close_offer(conn, offer["id"], "rejected", timestamp)
                    self._history(conn, row["id"], "declined", timestamp, staff_id, {"role": offer["offered_role"]})
                    self._form_crew(conn, row["id"], timestamp)
                else:
                    self._join(conn, row, offer, member, timestamp)
                return self._snapshot(conn, issue_id)
        raise error

    def complete(self, issue_id, staff_id, note, expected_version=None):
        """The crew head marks the ticket resolved. The POC still has to check it."""
        staff_id = _text(staff_id, "staff id", 200)
        note = _text(note, "completion note")
        timestamp = float(self._now())
        with self._tx() as conn:
            row = self._row(conn, issue_id, lock=True)
            self._version(row, expected_version)
            if row["crew_head_id"] != staff_id:
                raise StoreError("wrong_actor", "Only the crew head can mark this ticket resolved.")
            if self._blocked(conn, row["id"]):
                raise StoreError("dependency_open", "A linked prerequisite is still open; it cannot be marked resolved yet.")
            if row["status"] == "awaiting_poc":
                return self._snapshot(conn, issue_id)
            if row["status"] != "in_progress":
                raise StoreError("invalid_transition", "Only work in progress can be marked resolved.")
            self._change(conn, row["id"], timestamp, status="awaiting_poc", crew_resolved_at=timestamp,
                         completion_note=note, resolution_deadline=None, escalated_at=None, escalation_reason=None)
            self._withdraw_offers(conn, row["id"], timestamp, "The crew head marked the ticket resolved.")
            self._history(conn, row["id"], "crew_resolved", timestamp, staff_id,
                          {"note": note, "poc_check_required": True})
            self._notify(conn, row, self._event_of(conn, row)["poc_member_id"], "ticket_update",
                         f"{issue_id}: the crew head marked it resolved. Please check and close or reopen it.",
                         timestamp)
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
            row = self._row(conn, issue_id, lock=True)
            event = self._event_of(conn, row)
            if actor_id not in (event["poc_id"], event["organizer_id"]):
                raise StoreError("wrong_actor", "Only the POC or the organizer can close or reopen this ticket.")
            if row["status"] == "closed" and resolved:
                return self._snapshot(conn, issue_id)
            self._version(row, expected_version)
            if row["status"] != "awaiting_poc":
                raise StoreError("invalid_transition", "Wait until the crew head marks the ticket resolved.")
            if resolved:
                self._close(conn, row["id"], timestamp, actor_id, {"note": note})
            else:
                # While the ticket waited for the POC its crew was free, so some
                # may now be working elsewhere. Release them; empty roles refill.
                seated = conn.execute("""SELECT a.id, a.member_id, a.role, m.code FROM fact_crew_assignment a
                    JOIN dim_member m ON m.id = a.member_id WHERE a.ticket_id = %s AND a.released_at IS NULL""",
                    (row["id"],)).fetchall()
                taken = [seat for seat in seated if self._busy(conn, seat["member_id"]) is not None]
                for seat in taken:
                    conn.execute("UPDATE fact_crew_assignment SET released_at = %s WHERE id = %s",
                                 (_at(timestamp), seat["id"]))
                    self._history(conn, row["id"], "crew_released", timestamp, "system",
                                  {"staff_id": seat["code"], "role": seat["role"],
                                   "reason": "Busy on another ticket when this one was reopened."})
                head_kept = not any(seat["role"] == "crew_head" for seat in taken)
                follow_up_at = timestamp + self._department(conn, row["department_id"])["resolution_timeout_seconds"]
                self._change(conn, row["id"], timestamp, status="in_progress" if head_kept else "forming_crew",
                             crew_resolved_at=None, completion_note=None, reopen_count=row["reopen_count"] + 1,
                             resolution_deadline=follow_up_at if head_kept else None,
                             escalated_at=None, escalation_reason=None)
                self._history(conn, row["id"], "reopened", timestamp, actor_id,
                              {"note": note, "crew_head_id": row["crew_head_id"] if head_kept else None})
                self._form_crew(conn, row["id"], timestamp)
            return self._snapshot(conn, issue_id)

    def _close(self, conn, ticket_id, timestamp, actor, details):
        self._change(conn, ticket_id, timestamp, status="closed", closed_at=timestamp,
                     resolution_deadline=None, resume_status=None)
        conn.execute("UPDATE fact_crew_assignment SET released_at = %s WHERE ticket_id = %s AND released_at IS NULL",
                     (_at(timestamp), ticket_id))
        self._withdraw_offers(conn, ticket_id, timestamp, "The ticket closed.")
        self._history(conn, ticket_id, "closed", timestamp, actor, details)
        self._unblock_dependents(conn, ticket_id, timestamp)

    def _unblock_dependents(self, conn, child_id, timestamp):
        child_ref = conn.execute("SELECT ref FROM fact_ticket WHERE id = %s", (child_id,)).fetchone()["ref"]
        parents = conn.execute("SELECT parent_ticket_id FROM ticket_dependency WHERE child_ticket_id = %s",
                               (child_id,)).fetchall()
        for parent in parents:
            row = self._row_by_id(conn, parent["parent_ticket_id"])
            if row["status"] != "blocked" or self._blocked(conn, row["id"]):
                continue
            if row["is_parent"]:
                self._close(conn, row["id"], timestamp, "system",
                            {"note": "Every department ticket is closed.", "last_closed_child": child_ref})
            else:
                status = row["resume_status"] or "forming_crew"
                self._change(conn, row["id"], timestamp, status=status, resume_status=None)
                self._history(conn, row["id"], "dependencies_cleared", timestamp, "system",
                              {"resumed_status": status, "last_closed_child": child_ref})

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
            row = self._row(conn, issue_id, lock=True)
            event = self._event_of(conn, row)
            if actor_id not in (row["reporter_id"], event["organizer_id"], event["poc_id"]):
                raise StoreError("wrong_actor", "Only the original reporter, the POC or the organizer can request escalation for this issue.")
            if row["status"] == "closed":
                raise StoreError("invalid_transition", "A closed issue cannot be escalated. Report a new unresolved problem.")
            if row["status"] == "awaiting_poc":
                raise StoreError("invalid_transition", "The crew head has marked it resolved. The POC must now close it or reopen it.")
            previous = conn.execute("""SELECT created_at, details FROM fact_ticket_event
                WHERE ticket_id = %s AND event_type = 'organizer_review_requested' AND actor_label = %s
                ORDER BY id DESC""", (row["id"], actor_id)).fetchall()
            for entry in previous:
                details = entry["details"]
                same_key = key_hash is not None and details.get("request_key_hash") == key_hash
                same_active_request = (key_hash is None and row["escalated_at"] is not None
                                       and entry["created_at"].timestamp() >= row["escalated_at"]
                                       and details.get("request_hash") == request_hash)
                if same_key or same_active_request:
                    if details.get("request_hash") != request_hash:
                        raise StoreError("idempotency_conflict", "This review request ID was already used with a different note.")
                    return self._snapshot(conn, issue_id)
            self._version(row, expected_version)
            # Review metadata must not make the crew's open cards stale.
            # No operational fields or deadlines are changed.
            self._change(conn, row["id"], timestamp, bump=False,
                         escalated_at=row["escalated_at"] if row["escalated_at"] is not None else timestamp,
                         escalation_reason=row["escalation_reason"] or "organizer_review_requested")
            self._history(conn, row["id"], "organizer_review_requested", timestamp, actor_id,
                          {"note": note, "request_key_hash": key_hash, "request_hash": request_hash,
                           "organizer_notification_sent": False, "crew_responsibility_unchanged": True})
            return self._snapshot(conn, issue_id)

    def link_dependency(self, parent_id, child_id, actor_id):
        actor_id = _text(actor_id, "actor id", 200)
        timestamp = float(self._now())
        with self._tx() as conn:
            parent = self._row(conn, parent_id, lock=True)
            child = self._row(conn, child_id)
            event = self._event_of(conn, parent)
            if actor_id not in (parent["crew_head_id"], event["organizer_id"], event["poc_id"]):
                raise StoreError("wrong_actor", "Only the crew head, the POC or the organizer can link prerequisites.")
            if parent["client_id"] != child["client_id"]:
                raise StoreError("cross_event_dependency", "Dependencies must belong to the same event.")
            if parent_id == child_id:
                raise StoreError("dependency_cycle", "An issue cannot depend on itself.")
            if parent["status"] in ("closed", "awaiting_poc"):
                raise StoreError("invalid_transition", "Do not add prerequisites after the ticket is marked resolved.")
            cycle = conn.execute("""WITH RECURSIVE descendants(ticket_id) AS (
                SELECT child_ticket_id FROM ticket_dependency WHERE parent_ticket_id = %s
                UNION SELECT d.child_ticket_id FROM ticket_dependency d JOIN descendants x ON d.parent_ticket_id = x.ticket_id
                ) SELECT 1 FROM descendants WHERE ticket_id = %s LIMIT 1""", (child["id"], parent["id"])).fetchone()
            if cycle:
                raise StoreError("dependency_cycle", "This dependency would create a cycle.")
            exists = conn.execute("""SELECT 1 FROM ticket_dependency WHERE parent_ticket_id = %s
                AND child_ticket_id = %s""", (parent["id"], child["id"])).fetchone()
            if exists:
                return self._snapshot(conn, parent_id)
            conn.execute("""INSERT INTO ticket_dependency(parent_ticket_id, child_ticket_id, client_id)
                VALUES (%s, %s, %s)""", (parent["id"], child["id"], parent["client_id"]))
            if child["status"] != "closed":
                resume = parent["resume_status"] if parent["status"] == "blocked" else parent["status"]
                self._change(conn, parent["id"], timestamp, status="blocked", resume_status=resume)
            else:
                self._change(conn, parent["id"], timestamp)
            self._history(conn, parent["id"], "dependency_linked", timestamp, actor_id,
                          {"child_id": child_id, "child_status": child["status"],
                           "note": "A crew/reporting workflow dependency; not a diagnosis or safety certification."})
            return self._snapshot(conn, parent_id)

    # ------------------------------------------------------------------
    # Timers
    # ------------------------------------------------------------------

    def _tick_conn(self, conn, event, timestamp):
        changed = set()
        expired = conn.execute(f"""SELECT o.id, o.ticket_id, o.offered_role, m.code FROM fact_crew_offer o
            JOIN fact_ticket t ON t.id = o.ticket_id JOIN dim_member m ON m.id = o.member_id
            WHERE t.client_id = %s AND o.status = 'offered' AND o.expires_at <= %s
            ORDER BY {_PRIORITY_ORDER}, t.created_at, o.id""", (event["client_id"], _at(timestamp))).fetchall()
        # Close every expired offer before offering again, so an expired
        # reservation cannot keep someone from a ticket that needs them.
        for offer in expired:
            self._close_offer(conn, offer["id"], "expired", timestamp)
            self._history(conn, offer["ticket_id"], "offer_timed_out", timestamp, "system",
                          {"staff_id": offer["code"], "role": offer["offered_role"]})
            changed.add(offer["ticket_id"])
        # Any open ticket may fill an empty role now, most urgent first.
        # Only tickets with an empty role: no crew head and no head offer out, or
        # fewer members seated or asked than the crew size. Others have nothing to offer.
        open_tickets = conn.execute(f"""SELECT t.id FROM fact_ticket t WHERE t.client_id = %s AND NOT t.is_parent
            AND t.status IN ({_OPEN_STATUSES_SQL})
            AND ((t.crew_head_member_id IS NULL AND NOT EXISTS (SELECT 1 FROM fact_crew_offer o
                    WHERE o.ticket_id = t.id AND o.offered_role = 'crew_head' AND o.status = 'offered'))
                OR (SELECT COUNT(*) FROM fact_crew_assignment a WHERE a.ticket_id = t.id
                        AND a.role = 'crew_member' AND a.released_at IS NULL)
                   + (SELECT COUNT(*) FROM fact_crew_offer o WHERE o.ticket_id = t.id
                        AND o.offered_role = 'crew_member' AND o.status = 'offered') < t.crew_size_target)
            ORDER BY {_PRIORITY_ORDER}, t.created_at, t.ref""", (event["client_id"],)).fetchall()
        for row in open_tickets:
            if self._form_crew(conn, row["id"], timestamp):
                changed.add(row["id"])
        overdue = conn.execute("""SELECT t.id FROM fact_ticket t WHERE t.client_id = %s
            AND t.crew_head_member_id IS NOT NULL AND t.status IN ('in_progress', 'blocked')
            AND t.follow_up_due_at <= %s AND t.escalated_at IS NULL""",
            (event["client_id"], _at(timestamp))).fetchall()
        for item in overdue:
            row = self._row_by_id(conn, item["id"])
            self._change(conn, row["id"], timestamp, escalated_at=timestamp,
                         escalation_reason="resolution_follow_up_overdue", resolution_deadline=None)
            self._history(conn, row["id"], "follow_up_escalated", timestamp, "system",
                          {"poc_id": event["poc_id"], "crew_head_retains_responsibility": True,
                           "note": "Follow-up required; no automatic completion or arrival claim."})
            self._notify(conn, row, event["poc_member_id"], "escalation",
                         f"{row['issue_id']}: the follow-up deadline passed. Please check with the crew head.",
                         timestamp)
            changed.add(row["id"])
        if not changed:
            return []
        refs = conn.execute("SELECT ref FROM fact_ticket WHERE id = ANY(%s) ORDER BY ref", (list(changed),)).fetchall()
        return [row["ref"] for row in refs]

    def tick(self, event_id):
        with self._tx() as conn:
            event = self._event(conn, event_id, lock=True)
            changed = self._tick_conn(conn, event, float(self._now()))
            return [self._snapshot(conn, issue_id) for issue_id in changed]
