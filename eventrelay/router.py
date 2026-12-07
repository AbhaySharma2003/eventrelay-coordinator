"""Conversation actions, clarification, authorization and UI-neutral cards.

Departments, locations and wording come from the configured event (see
EventStore.configure_event). A response "card" is a neutral view model
(form or detail plus actions) that any interface can render.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .settings import demo_mode
from .presets import WEDDING_DEMO
from .store import ORGANIZER, StoreError, normalise_priority

EVENT = WEDDING_DEMO["event_id"]
STATUS_LABELS = {"forming_crew": "Forming crew", "in_progress": "In progress",
                 "awaiting_poc": "Awaiting POC check", "closed": "Closed", "blocked": "Blocked"}
ROLE_LABELS = {"crew_head": "crew head", "crew_member": "crew member"}


def _norm(value: str) -> str:
    return re.sub(r"[\s_-]+", " ", value.strip().casefold())


def _location_terms(profile) -> dict:
    """Normalized spelling -> registered location, from names and aliases."""
    terms = {_norm(name): name for name in profile["locations"]}
    terms.update({key.replace(" ", ""): name for key, name in list(terms.items())})
    for alias, name in profile.get("location_aliases", {}).items():
        if name in profile["locations"]:
            terms[_norm(alias)] = name
    return terms


def _canonical_location(value, profile=WEDDING_DEMO):
    """Normalize known venue aliases without accepting an unregistered place."""
    if not isinstance(value, str):
        return None
    return _location_terms(profile).get(_norm(value), value.strip())


def _join(items, last="and"):
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} {last} {items[1]}"
    return ", ".join(items[:-1]) + f", {last} " + items[-1]


def _valid_category(value, profile) -> bool:
    """One known department id, or a list of two or more distinct ones."""
    known = {department["department_id"] for department in profile["departments"]}
    if isinstance(value, str):
        return value in known
    return (isinstance(value, list) and len(value) >= 2 and len(set(map(str, value))) == len(value)
            and all(isinstance(item, str) and item in known for item in value))


def descriptive_intent(text: str) -> dict | None:
    """Recognize bounded guidance and explicit requests without guessing an issue.

    Capability questions match in full and how-to questions remain read-only.
    A claim that work is fixed never means confirmation.
    """
    if not isinstance(text, str) or len(text) > 8000:
        return None
    references = re.findall(r"(?<![\w-])ER-[A-Za-z0-9_-]*(?![\w-])", text, re.IGNORECASE)
    if any(not re.fullmatch(r"ER-[0-9A-F]{8}", reference, re.IGNORECASE) for reference in references):
        return {"action": "help", "help_topic": "issue_reference"}
    if len(text) > 500:
        return None
    question = " ".join(text.casefold().split()).rstrip("?.!")
    if re.fullmatch(r"(?:(?:show|list) )?my review requests", question):
        return {"action": "my_review_requests"}
    if re.fullmatch(r"(?:(?:show|list) )?organizer review queue", question):
        return {"action": "organizer_review_queue"}
    if re.fullmatch(r"ER-[0-9A-F]{8}", question, re.IGNORECASE):
        return {"action": "status", "issue_id": question.upper()}
    if re.fullmatch(
            r"(?:(?:show|list)(?: me)?(?: the)?(?: current)?(?: status of)?(?: all)? open(?: event)? issues|"
            r"what (?:is|is the|is the current) status of all open(?: event)? issues)", question):
        return {"action": "list_open"}
    if re.search(r"\b(?:how (?:do|can|should) i|how to) (?:confirm|close|mark)\b", question):
        return {"action": "help", "help_topic": "confirmation"}
    if re.search(r"\b(?:how (?:do|can|should) i|how to) escalate\b", question):
        return {"action": "help", "help_topic": "escalation_instructions"}
    if (re.search(r"\bcan (?:you|eventrelay)(?: please)? escalate\b", question)
            or re.match(r"^(?:please )?escalate\b", question)):
        return {"action": "escalate", "issue_id": references[0].upper() if len(references) == 1 else None,
                "note": text.strip()[:1000]}
    patterns = (
        r"(?:help|what is eventrelay|what does eventrelay do|tell me about eventrelay)",
        r"what can (?:you|eventrelay) (?:do|help (?:me )?with)",
        r"how (?:does eventrelay work|do i use eventrelay|can you help(?: me)?)",
        r"(?:what|which) (?:services|capabilities|categories|issue categories|locations|areas) "
        r"(?:do you|does eventrelay) (?:support|cover|have)",
        r"(?:what|which) (?:are (?:your|the supported) (?:services|capabilities|categories|locations|areas)|"
        r"(?:services|categories|locations|areas) are supported)",
        r"(?:what|which) (?:kinds|types) of issues can (?:you|eventrelay) handle",
        r"(?:what|which) issues can (?:you handle|i report)",
        r"(?:where do you operate|where are you available|where can i report an issue)",
        r"(?:list|show) (?:your|the|supported) (?:services|capabilities|categories|locations|areas)",
    )
    clauses = question.split(" and ")
    if 1 <= len(clauses) <= 2 and all(
            any(re.fullmatch(pattern, clause) for pattern in patterns) for clause in clauses):
        return {"action": "help"}
    return None


def _clarification_summary(original, detail, text, profile=WEDDING_DEMO):
    """Preserve the complaint and add distinct clarification within its limit."""
    if not isinstance(original, str):
        return original
    original = original[:1000]
    if not isinstance(detail, str) or not detail.strip():
        return original
    detail = detail.strip()
    normalize = lambda value: " ".join(value.casefold().split()).strip(" .!?")
    places = "|".join(sorted((re.escape(term) for term in _location_terms(profile)), key=len, reverse=True))
    location_only = (
        r"(?:(?:it(?:'s| is)|the location(?: is)?|location(?: is)?|we are)\s+)?"
        r"(?:(?:at|in|near|by)\s+)?(?:the\s+)?"
        r"(?:" + places + r")"
        r"(?:\s+(?:area|please))?"
    )
    if (normalize(detail) in normalize(original)
            or re.fullmatch(location_only, normalize(detail))
            or re.fullmatch(location_only, normalize(text))):
        return original
    separator = " Clarification: "
    remaining = 1000 - len(original) - len(separator)
    if remaining <= 0:
        return original
    return original + separator + detail[:remaining].rstrip()


def local_intent(text: str, profile=WEDDING_DEMO) -> dict:
    """Transparent offline keyword parser; never presented as AI reasoning."""
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except (ValueError, TypeError):
        pass
    description = descriptive_intent(text)
    if description is not None:
        return description
    value = text.strip()
    low = value.casefold()
    issue = re.search(r"ER-[0-9A-F]{8}", value.upper())
    member = re.search(r"\bstaff_[a-z]+\b", low)
    command = re.match(r"^(accept|decline|start|done|complete|confirm|reopen|status|tick|roster|help|link)\b", low)
    if command:
        action = {"complete": "done"}.get(command.group(1), command.group(1))
        result = {"action": action, "issue_id": issue.group(0) if issue else None,
                  "staff_id": member.group(0) if member else None}
        if action in {"done", "reopen"}:
            result["note"] = value.partition(":")[2].strip() or ("Worker reports the task complete." if action == "done" else "The reporter says the issue remains unresolved.")
        if action == "link":
            ids = re.findall(r"ER-[0-9A-F]{8}", value.upper())
            if len(ids) == 2:
                result.update(issue_id=ids[0], child_id=ids[1])
        return result
    # A department matches when one of its keywords appears as a whole word or
    # phrase. More than one matching department is ambiguous: ask, never guess.
    matched = []
    for department in profile["departments"]:
        for keyword in department.get("keywords", []):
            # Whole word or phrase, plural allowed: "speaker" also matches "speakers".
            if re.search(r"(?<![a-z0-9])" + re.escape(keyword.casefold()) + r"(?:s|es)?(?![a-z0-9])", low):
                matched.append(department["department_id"])
                break
    category = matched[0] if len(matched) == 1 else "unknown"
    location = None
    terms = sorted(_location_terms(profile).items(), key=lambda item: len(item[0]), reverse=True)
    spaced = _norm(low)
    for term, name in terms:
        if re.search(r"(?<![a-z0-9])" + re.escape(term) + r"s?(?![a-z0-9])", spaced):
            location = name
            break
    if any(term in low for term in ("sparks", "smoke", "fire", "gas leak")):
        priority = "critical"
    elif any(term in low for term in ("urgent", "ceremony starts", "asap")):
        priority = "high"
    else:
        priority = "medium"
    return {"action": "report", "summary": value, "category": category,
            "location": location, "priority": priority}


class ConversationService:
    def __init__(self, state_path, store, event_id=EVENT):
        self.path = str(state_path)
        self.store = store
        self.event_id = event_id
        Path(state_path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS conversations(actor TEXT PRIMARY KEY,state TEXT NOT NULL)")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _state(self, actor):
        with self._db() as db:
            row = db.execute("SELECT state FROM conversations WHERE actor=?", (actor,)).fetchone()
        return json.loads(row["state"]) if row else {}

    def _save(self, actor, state):
        with self._db() as db:
            db.execute("INSERT INTO conversations VALUES(?,?) ON CONFLICT(actor) DO UPDATE SET state=excluded.state", (actor, json.dumps(state)))

    def profile(self):
        return self.store.event_profile(self.event_id)

    def _label(self, category):
        for department in self.profile()["departments"]:
            if department["department_id"] == category:
                return department["name"]
        return category

    def _demo_line(self):
        return "DEMO: synthetic people; physical work is simulated."

    def context(self, actor):
        state = self._state(actor)
        last = None
        if state.get("last_issue"):
            try:
                issue = self.store.issue(state["last_issue"])
                if self._can_view(actor, issue):
                    last = {key: issue[key] for key in ("issue_id", "status", "category", "location", "summary", "version")}
            except StoreError:
                pass
        profile = self.profile()
        return {"pending_report": state.get("pending"), "last_issue": last,
                "event": profile["name"], "objective": profile["objective"],
                "departments": [{"id": d["department_id"], "name": d["name"], "handles": d["handles"]}
                                for d in profile["departments"]],
                "categories": [d["department_id"] for d in profile["departments"]],
                "locations": profile["locations"], "demo_mode": demo_mode()}

    def _can_view(self, actor, issue):
        """Officials, the reporter, the crew and anyone with an open offer on it."""
        if demo_mode():
            return True
        profile = self.profile()
        people = {ORGANIZER, profile["organizer_id"], profile["poc_id"], issue["reporter_id"]}
        people.update(seat["staff_id"] for seat in issue["crew"])
        people.update(offer["staff_id"] for offer in issue["offers"])
        return actor in people

    @staticmethod
    def _review_items(state, actor):
        items = state.get("review_requests", [])
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, dict) and item.get("actor") == actor
                and isinstance(item.get("review_id"), str) and re.fullmatch(r"RV-[0-9A-F]{8}", item["review_id"])
                and item.get("status") == "queued"]

    def _all_review_items(self):
        with self._db() as db:
            rows = db.execute("SELECT actor,state FROM conversations ORDER BY actor").fetchall()
        return [item for row in rows for item in self._review_items(json.loads(row["state"]), row["actor"])]

    @staticmethod
    def _review_listing(items, title):
        shown = [{key: item[key] for key in ("review_id", "actor", "note", "request_id", "status")}
                 for item in items[:20]]
        lines = [title]
        if not shown:
            lines.append("No queued organizer-review requests are available.")
        else:
            lines.append(f"Showing {len(shown)} of {len(items)} queued requests.")
            lines.extend(f"{item['review_id']} · queued · {item['note']}" for item in shown)
        return {"text": "\n".join(lines), "review_requests": shown, "offers": []}

    def _queue_review(self, actor, state, note, request_id):
        if not isinstance(note, str):
            raise StoreError("invalid_request", "Include a short description for organizer review.")
        note = note.strip()[:1000] or "Organizer review requested without an issue reference."
        if request_id is not None and (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200):
            raise StoreError("invalid_request", "Invalid review request ID.")
        request_id = request_id or "review_" + secrets.token_hex(12)
        items = self._review_items(state, actor)
        existing = next((item for item in items if item.get("request_id") == request_id), None)
        if existing is not None:
            if existing["note"] != note:
                raise StoreError("idempotency_conflict", "This review request ID was already used with a different note.")
            item = existing
        else:
            if len(items) >= 20:
                raise StoreError("review_queue_full", "This conversation already has 20 queued review requests. Use my review requests to refer to an existing request.")
            used = {item["review_id"] for item in self._all_review_items()}
            for _ in range(8):
                review_id = "RV-" + secrets.token_hex(4).upper()
                if review_id not in used:
                    break
            else:
                raise StoreError("review_id_unavailable", "A review reference could not be allocated. Please retry.")
            item = {"review_id": review_id, "actor": actor, "note": note,
                    "request_id": request_id, "status": "queued"}
            state["review_requests"] = [*items, item]
            self._save(actor, state)
        context = " ".join(item["note"].casefold().replace("’", "'").split())
        unresolved = bool(re.search(r"\b(?:unresolved|not resolved)\b", context))
        unresponsive = bool(re.search(r"\b(?:unresponsive|hasn't responded|has not responded|haven't responded|have not responded|not responding|no response)\b", context))
        if unresolved and unresponsive:
            acknowledgement = "You reported that the problem is still unresolved and the crew has not responded."
        elif unresolved:
            acknowledgement = "You reported that the problem is still unresolved."
        elif unresponsive:
            acknowledgement = "You reported that the crew has not responded."
        else:
            acknowledgement = "Your request for organizer follow-up has been recorded."
        lines = [f"Escalation request recorded for organizer review as {item['review_id']} (queued).",
                 acknowledgement,
                 "Send the exact ER-XXXXXXXX issue reference, or describe the problem and location. Include this RV reference with those details.",
                 "No existing incident was changed. This action does not notify a human."]
        if demo_mode():
            lines.append("DEMO: synthetic event and crew.")
        return {"text": "\n".join(lines), "review_request": dict(item), "offers": []}

    def _open_overview(self, actor, notice=""):
        visible = [issue for issue in self.store.list_issues(self.event_id)
                   if issue["status"] != "closed" and self._can_view(actor, issue)]
        issues = [{"issue_id": issue["issue_id"], "category": issue["category"],
                   "location": issue["location"], "status": issue["status"],
                   "crew_head": issue["crew_head_name"] or "No crew head yet"}
                  for issue in visible[:20]]
        lines = [notice] if notice else []
        if demo_mode():
            lines.append(self._demo_line())
        if not issues:
            lines.append("No open issues are visible to this conversation.")
        else:
            lines.append(f"Open issues visible to this conversation: showing {len(issues)} of {len(visible)}.")
            lines.extend(f"{issue['issue_id']} · {self._label(issue['category'])} · {issue['location']} · "
                         f"{STATUS_LABELS.get(issue['status'], issue['status'])} · Crew head: {issue['crew_head']}"
                         for issue in issues)
        return {"text": "\n".join(lines), "issues": issues, "offers": []}

    def _staff_actor(self, actor, issue, action, supplied=None):
        """The crew member acting. In demo mode a reporter may act for them, labelled as simulated."""
        if action == "done":
            expected = issue["crew_head_id"]
        else:
            expected = issue["offers"][0]["staff_id"] if issue["offers"] else None
        if actor.startswith("staff_"):
            if supplied and supplied != actor:
                raise StoreError("wrong_actor", "You cannot act for another crew member.")
            return actor, False
        if demo_mode():
            return supplied or expected, True
        raise StoreError("wrong_actor", "This action requires an authenticated crew member.")

    @staticmethod
    def _offer(issue):
        """One card per open offer: each person answers their own role."""
        return [{"offer_id": f"{issue['issue_id']}:{offer['offer_id']}",
                 "issue_id": issue["issue_id"], "staff_id": offer["staff_id"], "role": offer["role"],
                 "category": issue["category"], "summary": issue["summary"],
                 "location": issue["location"], "accept_by": offer["expires_at"]}
                for offer in issue["offers"]]

    def _render(self, issue, notice="", simulated=False):
        status = issue["status"]
        label = STATUS_LABELS.get(status, status)
        head = issue["crew_head_name"] or "not yet accepted"
        lines = [notice] if notice else []
        if demo_mode():
            lines.append(self._demo_line())
        if simulated:
            lines.append("Simulated staff action recorded; no real worker was contacted by this action.")
        lines.extend([f"{issue['issue_id']} · {self._label(issue['category'])} · {issue['location']}",
                      issue["summary"], f"Status: {label}"])
        if issue["is_parent"]:
            lines.append("One ticket per department: " + ", ".join(
                f"{child['issue_id']} ({self._label(child['category'])}, {STATUS_LABELS.get(child['status'], child['status'])})"
                for child in issue["dependencies"]) + ". This ticket closes when all of them are closed.")
        else:
            lines.append(f"Crew head: {head}")
            members = [seat["name"] for seat in issue["crew"] if seat["role"] == "crew_member"]
            lines.append(f"Crew members: {len(members)} of {issue['crew_size_target']} joined"
                         + (f" ({', '.join(members)})" if members else ""))
            for role in ("crew_head", "crew_member"):
                waiting = [offer["staff_name"] for offer in issue["offers"] if offer["role"] == role]
                if waiting:
                    lines.append(f"Waiting for {_join(waiting)} to answer the {ROLE_LABELS[role]} offer.")
        if issue["escalated"]:
            if issue["escalation_reason"] == "no_crew_head":
                lines.append(f"No {self._label(issue['category'])} crew head has accepted. This ticket is escalated "
                             "to the POC, who needs to arrange a crew head. Work has not started.")
            elif issue["escalation_reason"] == "resolution_follow_up_overdue":
                lines.append("POC attention required: the follow-up deadline has passed. "
                             "The crew head remains responsible; the work is not marked resolved.")
            elif issue["escalation_reason"] == "organizer_review_requested":
                lines.append("Organizer review has been requested for this issue. The crew and deadlines remain unchanged; this record does not notify a human.")
            else:
                lines.append("Attention required: this issue has a recorded escalation.")
        if issue["blocked_by"] and not issue["is_parent"]:
            lines.append("Waiting for linked issue(s): " + ", ".join(issue["blocked_by"]))
        if status == "awaiting_poc":
            lines.append("The crew head has marked it resolved. The POC must check it, then close it or reopen it.")
        if status == "closed":
            lines.append("The POC closed it after checking the work. The full activity history is preserved.")
        ctas = []
        base = {"issue_id": issue["issue_id"], "version": issue["version"]}
        if demo_mode():
            for offer in issue["offers"]:
                for action in ("accept", "decline"):
                    ctas.append({"label": f"Demo: {offer['staff_name']} {'accepts' if action == 'accept' else 'declines'} "
                                          f"({ROLE_LABELS[offer['role']]})",
                                 "selection": {"issue_id": issue["issue_id"], "action": action, "staff_id": offer["staff_id"]},
                                 "primary": action == "accept"})
            if status == "in_progress" and issue["crew_head_id"]:
                ctas.append({"label": "Demo: Crew head marks it resolved",
                             "selection": {**base, "action": "done", "staff_id": issue["crew_head_id"],
                                           "note": "Synthetic crew head reports the work resolved."}, "primary": True})
        if status == "awaiting_poc":
            ctas.extend([{"label": "POC: Close", "selection": {**base, "action": "confirm"}, "primary": True},
                         {"label": "POC: Reopen", "selection": {**base, "action": "reopen", "note": "The POC found the problem is still there."}}])
        if status not in {"closed", "awaiting_poc"}:
            ctas.append({"label": "Request organizer review", "selection": {**base, "action": "escalate",
                         "note": "The reporter requests organizer review of this unresolved issue."}})
        ctas.append({"label": "Refresh status", "selection": {"action": "status", "issue_id": issue["issue_id"]}})
        return {"text": "\n".join(lines), "issue": issue, "offers": self._offer(issue),
                "card": {"kind": "detail", "payload": {"title": "EventRelay · " + issue["issue_id"],
                    "summary_rows": [{"label": "Issue", "value": issue["summary"]}, {"label": "Location", "value": issue["location"]},
                                     {"label": "Status", "value": label}, {"label": "Crew head", "value": head},
                                     {"label": "Event", "value": self.profile()["name"]}], "ctas": ctas}}}

    def _clarify(self, actor, state, pending):
        state["pending"] = pending
        self._save(actor, state)
        fields = []
        questions = []
        profile = self.profile()
        departments = profile["departments"]
        if not _valid_category(pending.get("category"), profile):
            questions.append("What kind of issue is it: " + _join(
                (f"{d['handles']} ({d['name']})" if d["handles"] else d["name"]) for d in departments) + "?")
            fields.append({"name": "category", "kind": "select", "label": "Issue type", "required": True,
                           "options": [{"value": d["department_id"], "label": d["name"]} for d in departments]})
        if pending.get("location") not in profile["locations"]:
            questions.append("Where is it: " + _join(profile["locations"], "or") + "?")
            fields.append({"name": "location", "kind": "select", "label": "Location", "required": True,
                           "options": [{"value": name, "label": name} for name in profile["locations"]]})
        return {"text": " ".join(questions) + " No crew has been dispatched yet.", "offers": [],
                "card": {"kind": "form", "payload": {"title": "Clarify the event issue", "fields": fields,
                    "submit_cta": {"label": "Report issue", "selection": {"action": "report", "clarification_id": pending["request_id"]}}}}}

    def guided_report(self, actor, text, request_id=None):
        """Start a fresh explicit form after AI failure, without dispatching.

        Known fields from an older pending report must not silently select the
        category or location for this new manual report.
        """
        if not isinstance(actor, str) or not actor or len(actor) > 200:
            return {"text": "The caller identity is missing.", "offers": []}
        summary = text.strip()[:1000] if isinstance(text, str) else "Event issue"
        pending = {"summary": summary or "Event issue", "category": "unknown",
                   "location": None, "priority": "medium",
                   "request_id": request_id or "guided_" + secrets.token_hex(12)}
        response = self._clarify(actor, self._state(actor), pending)
        response["text"] = ("AI language service unavailable. Choose the category and location to continue in manual guided mode. "
                            "No AI interpretation was used for this report. " + response["text"])
        response["manual_guided"] = True
        return response

    def handle(self, actor, text, intent=None, request_id=None):
        if not isinstance(actor, str) or not actor or len(actor) > 200:
            return {"text": "The caller identity is missing.", "offers": []}
        if not isinstance(text, str) or len(text) > 8000:
            return {"text": "Please keep the message under 8,000 characters.", "offers": []}
        profile = self.profile()
        intent = local_intent(text, profile) if intent is None else intent
        if not isinstance(intent, dict):
            return {"text": "Please describe the issue or choose an available action.", "offers": []}
        intent = dict(intent)
        if "location" in intent:
            intent["location"] = _canonical_location(intent["location"], profile)
        if intent.get("version") is None and intent.get("expected_version") is not None:
            intent["version"] = intent["expected_version"]
        if not intent.get("note") and intent.get("evidence"):
            intent["note"] = intent["evidence"]
        state = self._state(actor)
        action = intent.get("action", "report")
        try:
            if action == "my_review_requests":
                return self._review_listing(self._review_items(state, actor), "Your organizer-review requests")
            if action == "organizer_review_queue":
                if actor != ORGANIZER:
                    raise StoreError("wrong_actor", "Only the configured organizer can view the organizer review queue.")
                return self._review_listing(self._all_review_items(), "Organizer review queue")
            if action == "escalate":
                target = intent.get("issue_id")
                if target is not None:
                    if not isinstance(target, str) or not re.fullmatch(r"ER-[0-9A-F]{8}", target):
                        raise StoreError("invalid_issue_reference", "Copy the exact ER- reference with eight hexadecimal characters from an issue card.")
                    if not re.search(r"(?<![\w-])" + re.escape(target) + r"(?![\w-])", text, re.IGNORECASE):
                        # Model output cannot select a last/visible issue that
                        # was not actually referenced by the caller.
                        return self._queue_review(actor, state, text, request_id)
                else:
                    return self._queue_review(actor, state, intent.get("note") or text, request_id)
            if action == "list_open":
                return self._open_overview(actor)
            if action == "help" or action == "unsupported":
                if intent.get("help_topic") == "issue_reference":
                    return {"text": "An issue reference must be ER- followed by exactly eight hexadecimal characters (0–9 and A–F). Copy the exact reference from your issue card, then send status followed by that reference. No issue was created or changed.", "offers": []}
                if intent.get("help_topic") == "confirmation":
                    return {"text": "First send status followed by the exact ER-XXXXXXXX reference from your issue card. Wait until the crew head has marked it resolved and the status is Awaiting POC check. Then the POC, or the organizer, checks the work and selects Close or sends confirm followed by the issue reference. If the fix did not work, the POC selects Reopen or sends reopen followed by the reference. This question has not closed an issue.", "offers": []}
                if intent.get("help_topic") in {"escalation", "escalation_instructions"}:
                    return self._open_overview(actor, "To request organizer review for a known issue, send escalate followed by its exact ER-XXXXXXXX reference. Without an issue reference, an explicit escalation request records an unlinked review request. This instructional question has not created a request or changed an incident.")
                return {"text": "EventRelay coordinates event-day issues for " + _join(
                    (f"{d['handles']} ({d['name']})" if d["handles"] else d["name"]) for d in profile["departments"]) +
                    ". Supported locations: " + _join(profile["locations"]) + ". Describe the problem and location to report it. Track it with status. Each ticket gets a crew head and crew members, who answer their offers with accept or decline; work starts when the crew head accepts, and the crew head sends done when it is fixed. Only the POC or organizer can close a ticket after checking it, or reopen it. Demo staff actions are labelled as simulated.", "offers": []}
            if action == "roster":
                if not demo_mode() and actor != ORGANIZER:
                    raise StoreError("wrong_actor", "The full staff roster is available to the organizer only.")
                roster = self.store.roster(self.event_id)
                return {"text": "\n".join(f"{person['name']} · {person['department']} · {person['role']} · {'busy' if person['busy'] else 'available' if person['available'] else 'unavailable'}" for person in roster), "roster": roster, "offers": []}
            if action == "tick":
                if not demo_mode() and actor != ORGANIZER:
                    raise StoreError("wrong_actor", "Only the organizer can request an event-wide follow-up sweep.")
                changed = self.store.tick(self.event_id)
                return {"text": f"Follow-up check completed. {len(changed)} issue(s) changed. No physical work was marked complete.", "issues": changed,
                        "offers": [offer for issue in changed for offer in self._offer(issue)]}
            if action == "report":
                pending = dict(state.get("pending") or {})
                if intent.get("clarification_id") and intent["clarification_id"] != pending.get("request_id"):
                    raise StoreError("stale_clarification", "That clarification form is no longer current. Describe the issue again.")
                if "location" in pending:
                    pending["location"] = _canonical_location(pending["location"], profile)
                several = intent.get("categories")
                if (isinstance(several, list) and len(several) >= 2
                        and all(isinstance(item, str) for item in several)):
                    intent["category"] = list(dict.fromkeys(several))
                for name in ("summary", "category", "location", "priority"):
                    value = intent.get(name)
                    if value is not None and value != "" and value != "unknown":
                        if name == "summary" and pending.get("summary"):
                            pending[name] = _clarification_summary(pending[name], value, text, profile)
                        else:
                            pending[name] = value
                pending.setdefault("summary", text.strip())
                pending.setdefault("priority", "medium")
                pending.setdefault("request_id", request_id or "report_" + secrets.token_hex(12))
                if (not _valid_category(pending.get("category"), profile)
                        or pending.get("location") not in profile["locations"]):
                    return self._clarify(actor, state, pending)
                pending["priority"] = normalise_priority(pending.get("priority"))
                issue = self.store.report(self.event_id, actor, pending["summary"], pending["category"], pending["location"], pending["priority"], pending["request_id"])
                state.pop("pending", None)
                state["last_issue"] = issue["issue_id"]
                self._save(actor, state)
                return self._render(issue, "Issue recorded. Crew offers went out to the department's roster.")
            issue_id = intent.get("issue_id") or state.get("last_issue")
            if not isinstance(issue_id, str) or not re.fullmatch(r"ER-[0-9A-F]{8}", issue_id):
                return {"text": "Which issue? Include its ER-XXXXXXXX reference.", "offers": []}
            issue = self.store.issue(issue_id)
            if not self._can_view(actor, issue):
                raise StoreError("wrong_actor", "That issue is not available to this caller.")
            version = intent.get("version")
            if action == "escalate":
                note = intent.get("note") or "Organizer review requested for this unresolved issue."
                issue = self.store.request_escalation(issue_id, actor, note, expected_version=version,
                                                      idempotency_key=request_id)
                response = self._render(issue, "Organizer review request recorded. No crew was reassigned or marked complete, and no human notification is claimed.")
                response["offers"] = []
                return response
            # A crew member's own open offer guards accept/decline, not the ticket version.
            unversioned = action in {"accept", "decline"} or (action == "confirm" and issue["status"] == "closed")
            if version is not None and not unversioned and (type(version) is not int or issue["version"] != version):
                raise StoreError("stale_version", "The issue changed. Refresh its status before acting.")
            state["last_issue"] = issue_id
            self._save(actor, state)
            simulated = False
            if action == "start":
                raise StoreError("unsupported_action", "Work starts as soon as the crew head accepts; there is no separate start step.")
            if action in {"accept", "decline", "done"}:
                staff, simulated = self._staff_actor(actor, issue, action, intent.get("staff_id"))
                if action in {"accept", "decline"}:
                    issue = self.store.acknowledge(issue_id, staff, action)
                else:
                    issue = self.store.complete(issue_id, staff, intent.get("note") or "Crew reports the work complete.", expected_version=version)
            elif action in {"confirm", "reopen"}:
                issue = self.store.confirm(issue_id, actor, action == "confirm", intent.get("note") or "", expected_version=version)
            elif action == "link":
                if not isinstance(intent.get("child_id"), str):
                    raise StoreError("invalid_request", "Include the prerequisite issue reference.")
                issue = self.store.link_dependency(issue_id, intent["child_id"], actor)
            elif action == "status":
                self.store.tick(self.event_id)
                issue = self.store.issue(issue_id)
            else:
                raise StoreError("unsupported_action", "Choose a supported issue action.")
            return self._render(issue, simulated=simulated)
        except StoreError as exc:
            response = {"text": str(exc), "code": exc.code, "offers": []}
            if action in {"escalate", "my_review_requests", "organizer_review_queue"}:
                return response
            if state.get("last_issue"):
                try:
                    current = self.store.issue(state["last_issue"])
                    if self._can_view(actor, current):
                        response["issue"] = current
                        response["offers"] = self._offer(current)
                except StoreError:
                    pass
            return response

    def staff_response(self, issue_id, staff_id, decision):
        try:
            issue = self.store.acknowledge(issue_id, staff_id, decision)
            return self._render(issue, "Crew decision recorded: " + decision + ".", simulated=demo_mode())
        except StoreError as exc:
            try:
                issue = self.store.issue(issue_id)
                response = self._render(issue, "Crew response could not be applied: " + str(exc))
                response["code"] = exc.code
                return response
            except StoreError:
                return {"text": str(exc), "code": exc.code, "offers": []}

    def pending_offers(self):
        """Coordinator-only transport sweep catches offers created by any timer."""
        return [offer for issue in self.store.list_issues(self.event_id) for offer in self._offer(issue)]
