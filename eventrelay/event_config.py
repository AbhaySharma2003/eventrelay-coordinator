"""Read and check the EventRelay input file (TOML, standard library only).

Every problem is reported in plain words so the person filling in the file
can fix it without reading code.
"""

from __future__ import annotations

from pathlib import Path
import tomllib

from .store import DEFAULT_CREW_SIZE, DEFAULT_MAX_HEAD_ATTEMPTS, slug

CREW_RESPONSES = ("accept", "decline", "no_response")
POC_OUTCOMES = ("confirm", "reopen_once", "no_reply")


class InputError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


def _blank(value) -> bool:
    return not isinstance(value, str) or not value.strip()


def _whole(value, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= 50


def load_input(path: str | Path) -> dict:
    path = Path(path)
    if not path.exists():
        raise InputError([f"Input file not found: {path}"])
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        raise InputError([f"The input file has a formatting mistake: {exc}"]) from None
    return validate(raw)


def validate(raw: dict) -> dict:
    problems: list[str] = []
    event = raw.get("event") or {}
    timing = raw.get("timing") or {}
    departments_raw = raw.get("department") or []
    crew_raw = raw.get("crew") or []
    issues_raw = raw.get("issue") or []

    # ---- event -----------------------------------------------------------
    for field in ("name", "objective"):
        if _blank(event.get(field)):
            problems.append(f"[event] {field} is empty. Please fill it in.")
    locations = event.get("locations") or []
    if not isinstance(locations, list) or not locations or any(_blank(item) for item in locations):
        problems.append("[event] locations must list at least one place, e.g. [\"Stage\", \"Lobby\"].")
        locations = []
    locations = [item.strip() for item in locations]
    if len({item.casefold() for item in locations}) != len(locations):
        problems.append("[event] locations contains the same place twice.")
    aliases = event.get("location_aliases") or {}
    for alias, target in aliases.items():
        if target not in locations:
            problems.append(f"[event.location_aliases] \"{alias}\" points to \"{target}\", which is not in locations.")
    poc = event.get("poc")
    if poc is not None and (_blank(poc) or not slug(poc)):
        problems.append("[event] poc must be a person's name, or leave it out to let the organizer close tickets.")
        poc = None

    # ---- departments -----------------------------------------------------
    departments = []
    seen = {}
    for index, item in enumerate(departments_raw, start=1):
        if _blank(item.get("name")):
            problems.append(f"Department #{index} has no name.")
            continue
        name = item["name"].strip()
        department_id = slug(name)
        if not department_id:
            problems.append(f"Department \"{name}\" needs letters or numbers in its name.")
            continue
        if department_id in seen:
            problems.append(f"Department \"{name}\" is listed twice.")
            continue
        keywords = item.get("keywords") or []
        if not isinstance(keywords, list) or any(_blank(word) for word in keywords):
            problems.append(f"Department \"{name}\": keywords must be a list of words, e.g. [\"mic\", \"speaker\"].")
            keywords = []
        crew_size = item.get("crew_size", DEFAULT_CREW_SIZE)
        if not _whole(crew_size, 0):
            problems.append(f"Department \"{name}\": crew_size must be a whole number from 0 to 50 "
                            "(crew members who join the crew head).")
            crew_size = DEFAULT_CREW_SIZE
        attempts = item.get("max_head_attempts", DEFAULT_MAX_HEAD_ATTEMPTS)
        if not _whole(attempts, 1):
            problems.append(f"Department \"{name}\": max_head_attempts must be a whole number from 1 to 50.")
            attempts = DEFAULT_MAX_HEAD_ATTEMPTS
        seen[department_id] = name
        departments.append({"department_id": department_id, "name": name,
                            "handles": (item.get("handles") or "").strip(),
                            "keywords": [word.strip() for word in keywords],
                            "crew_size": crew_size, "max_head_attempts": attempts})
    if not departments_raw:
        problems.append("Add at least one [[department]] block.")
    expected = event.get("number_of_departments")
    if expected is not None and expected != len(departments_raw):
        problems.append(f"[event] number_of_departments says {expected}, but {len(departments_raw)} "
                        "[[department]] blocks are filled in. Make them match.")
    by_name = {name.casefold(): department_id for department_id, name in seen.items()}

    # ---- crew ------------------------------------------------------------
    crew = []
    behaviour = {}
    staff_ids = set()
    for index, item in enumerate(crew_raw, start=1):
        if _blank(item.get("name")):
            problems.append(f"Crew member #{index} has no name.")
            continue
        name = item["name"].strip()
        department_id = by_name.get(str(item.get("department", "")).strip().casefold())
        if department_id is None:
            problems.append(f"Crew member \"{name}\": department \"{item.get('department', '')}\" is not one of the "
                            f"departments ({', '.join(seen.values())}).")
            continue
        staff_id = "staff_" + slug(name)
        if staff_id in staff_ids:
            problems.append(f"Crew member \"{name}\" is listed twice. Use a unique name, e.g. \"{name} K\".")
            continue
        response = item.get("response", "accept")
        if response not in CREW_RESPONSES:
            problems.append(f"Crew member \"{name}\": response must be one of {', '.join(CREW_RESPONSES)}.")
            continue
        available = item.get("available", True)
        can_lead = item.get("can_lead", False)
        if type(available) is not bool or type(can_lead) is not bool:
            problems.append(f"Crew member \"{name}\": available and can_lead must be true or false.")
            continue
        staff_ids.add(staff_id)
        behaviour[staff_id] = response
        crew.append({"staff_id": staff_id, "name": name, "department_id": department_id,
                     "available": available, "can_lead": can_lead})
    for department_id, name in seen.items():
        if not any(member["department_id"] == department_id for member in crew):
            problems.append(f"Department \"{name}\" has no crew members. Issues for it will always escalate.")

    # ---- issues ----------------------------------------------------------
    issues = []
    for index, item in enumerate(issues_raw, start=1):
        if _blank(item.get("message")):
            problems.append(f"Issue #{index} has no message.")
            continue
        reporter = (item.get("reported_by") or "Guest").strip() or "Guest"
        if "reporter_outcome" in item:
            problems.append(f"Issue #{index}: reporter_outcome is now poc_outcome, because the POC closes "
                            "tickets. Rename it.")
            continue
        case = {"number": index, "reporter": reporter, "reporter_id": "reporter_" + (slug(reporter) or "guest"),
                "message": item["message"].strip(), "request_id": f"input-issue-{index}",
                "poc_outcome": item.get("poc_outcome", "confirm")}
        if case["poc_outcome"] not in POC_OUTCOMES:
            problems.append(f"Issue #{index}: poc_outcome must be one of {', '.join(POC_OUTCOMES)}.")
            continue
        if item.get("department"):
            department_id = by_name.get(str(item["department"]).strip().casefold())
            if department_id is None:
                problems.append(f"Issue #{index}: department \"{item['department']}\" is not a configured department.")
                continue
            case["department_id"] = department_id
        if item.get("location"):
            if item["location"] not in locations:
                problems.append(f"Issue #{index}: location \"{item['location']}\" is not in [event] locations.")
                continue
            case["location"] = item["location"]
        issues.append(case)
    if not issues_raw:
        problems.append("Add at least one [[issue]] block to run.")

    # ---- timing ----------------------------------------------------------
    offer_minutes = timing.get("crew_response_minutes", 1)
    follow_minutes = timing.get("follow_up_minutes", 5)
    for label, value in (("crew_response_minutes", offer_minutes), ("follow_up_minutes", follow_minutes)):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            problems.append(f"[timing] {label} must be a positive number.")

    if problems:
        raise InputError(problems)
    return {
        "event": {"event_id": slug(event["name"]) or "event", "name": event["name"].strip(),
                  "objective": event["objective"].strip(),
                  "organizer": (event.get("organizer") or "Organizer").strip(),
                  "poc": poc.strip() if poc else None,
                  "poc_id": "poc_" + slug(poc) if poc else None,
                  "locations": locations, "location_aliases": dict(aliases)},
        "departments": departments, "crew": crew, "crew_behaviour": behaviour, "issues": issues,
        "timing": {"offer_timeout_seconds": max(1, int(offer_minutes * 60)),
                   "resolution_timeout_seconds": max(1, int(follow_minutes * 60))},
    }
