"""Per-ticket crew formation, crew-head resolution and POC closure (store.py)."""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from eventrelay.store import StoreError

from tests.pg import fresh_store, store_again


class Clock:
    def __init__(self):
        self.value = 1_796_000_000.0   # 2026-11-30; dashboards' calendar covers 2024 to 2035

    def __call__(self):
        return self.value


# Maintenance: two leads (Ravi, Sara) and three others; each ticket wants a
# head plus two members, and gives up on a head after two offers.
# Safety: Meena only; nobody is marked can_lead, so she leads.
PLANT = dict(
    event_id="plant", name="Acme plant (synthetic)", objective="Fix plant problems safely",
    departments=[{"name": "Maintenance", "keywords": ["pump"], "crew_size": 2, "max_head_attempts": 2},
                 {"name": "Safety", "keywords": ["gas"], "crew_size": 0}],
    locations=["Reactor bay", "Tank farm"],
    crew=[{"name": "Ravi", "department_id": "maintenance", "can_lead": True},
          {"name": "Sara", "department_id": "maintenance", "can_lead": True},
          {"name": "Deepak", "department_id": "maintenance"},
          {"name": "Anil", "department_id": "maintenance"},
          {"name": "Kiran", "department_id": "maintenance"},
          {"name": "Meena", "department_id": "safety"}],
    poc_id="poc_kavita")
POC = "poc_kavita"
ORGANIZER = "organizer_demo"


def roles(issue):
    return {offer["staff_id"]: offer["role"] for offer in issue["offers"]}


def events(issue):
    return [item["event"] for item in issue["events"]]


class EventStoreTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = fresh_store(self.clock)
        self.store.configure_event(**PLANT)
        self.sequence = 0

    def report(self, category="maintenance", **changes):
        self.sequence += 1
        args = dict(event_id="plant", reporter_id="rep_1", summary="Pump P-101 is tripping",
                    category=category, location="Reactor bay", idempotency_key=f"report-{self.sequence}")
        args.update(changes)
        return self.store.report(**args)

    def started(self, **changes):
        """A ticket whose crew head (Ravi) has accepted."""
        issue = self.report(**changes)
        return self.store.acknowledge(issue["issue_id"], "staff_ravi")

    def resolved(self, **changes):
        issue = self.started(**changes)
        return self.store.complete(issue["issue_id"], "staff_ravi", "Bearing replaced, pump running")

    def assertDenied(self, code, operation):
        with self.assertRaises(StoreError) as caught:
            operation()
        self.assertEqual(code, caught.exception.code)

    # ---- Postgres-only records ------------------------------------------
    def notifications(self):
        with self.store._tx(write=False) as conn:
            return [(row["code"], row["type"]) for row in conn.execute("""SELECT m.code, n.type
                FROM notification n JOIN dim_member m ON m.id = n.member_id ORDER BY n.id""")]

    def test_offers_role_changes_and_escalations_are_recorded_as_notifications(self):
        issue = self.started()
        self.store.complete(issue["issue_id"], "staff_ravi", "Bearing replaced, pump running")
        self.assertEqual([("staff_ravi", "crew_offer"), ("staff_deepak", "crew_offer"),
                          ("staff_anil", "crew_offer"), ("staff_ravi", "role_confirmed"),
                          (POC, "ticket_update")], self.notifications())
        self.report(category="safety", location="Tank farm", summary="Gas smell near tank 4")
        self.report(category="safety", location="Tank farm", summary="Second gas alarm")
        self.assertEqual((POC, "escalation"), self.notifications()[-1])

    def test_open_only_lists_skip_closed_tickets_and_the_roster_shows_who_is_busy(self):
        closed = self.resolved()
        self.store.confirm(closed["issue_id"], POC, True)
        open_issue = self.report(summary="Pump P-102 is leaking")
        self.assertEqual(2, len(self.store.list_issues("plant")))
        self.assertEqual([open_issue["issue_id"]],
                         [issue["issue_id"] for issue in self.store.list_issues("plant", open_only=True)])
        busy = {person["staff_id"]: person["busy_issue_id"] for person in self.store.roster("plant")}
        self.assertEqual(open_issue["issue_id"], busy["staff_ravi"])
        self.assertIsNone(busy["staff_kiran"])

    def test_a_store_on_a_schema_without_the_tables_is_refused(self):
        from eventrelay import db
        from tests.pg import test_database
        url, _ = test_database()
        schema = "er_test_empty_" + str(self.sequence)
        import psycopg
        from psycopg import sql
        with psycopg.connect(url, autocommit=True, prepare_threshold=None) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(db.drop_schema, url, schema)
        from eventrelay.store import EventStore
        self.assertDenied("schema_missing", lambda: EventStore(url, schema=schema))

    # ---- crew formation ------------------------------------------------
    def test_new_ticket_offers_the_head_and_members_in_parallel(self):
        issue = self.report()
        self.assertEqual("forming_crew", issue["status"])
        self.assertIsNone(issue["crew_head_id"])
        self.assertEqual(2, issue["crew_size_target"])
        # Members go to people who cannot lead, so Sara stays free as a backup head.
        self.assertEqual({"staff_ravi": "crew_head", "staff_deepak": "crew_member",
                          "staff_anil": "crew_member"}, roles(issue))
        self.assertEqual(["reported", "offered", "offered", "offered"], events(issue))

    def test_work_starts_when_the_head_accepts_and_members_never_block_it(self):
        issue = self.report()
        issue = self.store.acknowledge(issue["issue_id"], "staff_deepak")
        self.assertEqual("forming_crew", issue["status"])
        self.assertIsNone(issue["started_at"])
        self.assertEqual(1, issue["members_joined"])
        issue = self.store.acknowledge(issue["issue_id"], "staff_ravi")
        self.assertEqual("in_progress", issue["status"])
        self.assertEqual("staff_ravi", issue["crew_head_id"])
        self.assertEqual(self.clock.value, issue["started_at"])
        self.assertIsNone(issue["crew_formed_at"])
        self.clock.value += 5
        full = self.store.acknowledge(issue["issue_id"], "staff_anil")
        self.assertEqual(self.clock.value, full["crew_formed_at"])
        self.assertEqual(issue["version"], full["version"])   # a member joining does not stale open cards
        self.assertEqual(["crew_head", "crew_member", "crew_member"], [seat["role"] for seat in full["crew"]])

    def test_a_rejection_offers_the_same_role_to_the_next_person(self):
        issue = self.report()
        issue = self.store.acknowledge(issue["issue_id"], "staff_ravi", "decline")
        self.assertEqual("crew_head", roles(issue)["staff_sara"])
        issue = self.store.acknowledge(issue["issue_id"], "staff_deepak", "decline")
        self.assertEqual({"staff_sara": "crew_head", "staff_anil": "crew_member",
                          "staff_kiran": "crew_member"}, roles(issue))

    def test_timeouts_roll_roles_forward_then_the_ticket_escalates_to_the_poc(self):
        issue = self.report()
        self.clock.value += 60
        changed = self.store.tick("plant")
        self.assertEqual({"staff_sara": "crew_head", "staff_kiran": "crew_member"}, roles(changed[0]))
        self.clock.value += 60
        escalated = self.store.tick("plant")[0]
        self.assertEqual("forming_crew", escalated["status"])
        self.assertTrue(escalated["escalated"])
        self.assertEqual("no_crew_head", escalated["escalation_reason"])
        self.assertEqual({}, roles(escalated))
        self.assertIn("No crew head accepted after 2 offers", escalated["events"][-1]["details"]["reason"])
        self.assertEqual([], self.store.tick("plant"))
        self.assertNotIn("crew_head_accepted", events(self.store.issue(issue["issue_id"])))

    def test_no_free_lead_escalates_until_one_is_free_and_accepts(self):
        self.store.set_availability("staff_meena", False)
        issue = self.report("safety", summary="Gas smell at the tank farm", location="Tank farm")
        self.assertTrue(issue["escalated"])
        self.assertEqual("no_crew_head", issue["escalation_reason"])
        self.store.set_availability("staff_meena", True)
        offered = self.store.tick("plant")[0]
        self.assertEqual({"staff_meena": "crew_head"}, roles(offered))
        started = self.store.acknowledge(issue["issue_id"], "staff_meena")
        self.assertEqual("in_progress", started["status"])
        self.assertFalse(started["escalated"])
        self.assertIsNotNone(started["crew_formed_at"])   # crew size 0: the head alone is the full crew

    def test_after_max_head_attempts_free_leads_are_still_offered_the_head_role(self):
        self.store.configure_event(
            event_id="mill", name="Mill (synthetic)", objective="Fix mill problems",
            departments=[{"name": "Maintenance", "keywords": ["belt"], "crew_size": 0, "max_head_attempts": 1}],
            locations=["Floor"],
            crew=[{"name": "Asha", "department_id": "maintenance", "can_lead": True},
                  {"name": "Bala", "department_id": "maintenance", "can_lead": True}],
            poc_id="poc_kavita")
        issue = self.store.report(event_id="mill", reporter_id="rep_1", summary="Belt slipping",
                                  category="maintenance", location="Floor", idempotency_key="mill-1")
        issue = self.store.acknowledge(issue["issue_id"], "staff_asha", "decline")
        # One attempt used: the POC hears about it, but Bala is still asked.
        self.assertEqual("no_crew_head", issue["escalation_reason"])
        self.assertEqual({"staff_bala": "crew_head"}, roles(issue))
        self.assertEqual(1, events(issue).count("escalated"))
        started = self.store.acknowledge(issue["issue_id"], "staff_bala")
        self.assertEqual(("in_progress", False), (started["status"], started["escalated"]))

    def test_no_crew_head_replaces_an_earlier_review_request(self):
        issue = self.report()
        issue = self.store.request_escalation(issue["issue_id"], "rep_1", "Is anyone coming?",
                                              expected_version=issue["version"], idempotency_key="review-1")
        self.assertEqual("organizer_review_requested", issue["escalation_reason"])
        first_flag = issue["escalated_at"]
        self.store.acknowledge(issue["issue_id"], "staff_ravi", "decline")
        issue = self.store.acknowledge(issue["issue_id"], "staff_sara", "decline")
        self.assertEqual("no_crew_head", issue["escalation_reason"])
        self.assertEqual(first_flag, issue["escalated_at"])

    def test_the_most_urgent_ticket_gets_the_next_free_lead(self):
        self.store.set_availability("staff_meena", False)
        low = self.report("safety", summary="Faint gas smell", location="Tank farm", priority="low")
        critical = self.report("safety", summary="Gas leak alarm", location="Tank farm", priority="critical")
        self.assertEqual("critical", critical["priority"])
        self.store.set_availability("staff_meena", True)
        self.store.tick("plant")
        self.assertEqual({"staff_meena": "crew_head"}, roles(self.store.issue(critical["issue_id"])))
        self.assertEqual({}, roles(self.store.issue(low["issue_id"])))

    def test_only_the_offered_person_answers_and_only_once(self):
        issue = self.report()
        self.assertDenied("wrong_actor", lambda: self.store.acknowledge(issue["issue_id"], "staff_kiran"))
        self.store.acknowledge(issue["issue_id"], "staff_ravi")
        self.assertDenied("invalid_transition", lambda: self.store.acknowledge(issue["issue_id"], "staff_ravi"))
        self.assertDenied("invalid_decision", lambda: self.store.acknowledge(issue["issue_id"], "staff_deepak", "maybe"))

    def test_an_expired_offer_cannot_be_accepted(self):
        issue = self.report()
        self.clock.value += 61
        self.assertDenied("offer_expired", lambda: self.store.acknowledge(issue["issue_id"], "staff_ravi"))
        self.assertEqual("crew_head", roles(self.store.issue(issue["issue_id"]))["staff_sara"])

    def test_people_are_held_by_one_ticket_at_a_time(self):
        self.report()
        second = self.report()
        self.assertEqual({"staff_sara": "crew_head", "staff_kiran": "crew_member"}, roles(second))
        third = self.report()
        self.assertEqual({}, roles(third))
        self.assertTrue(third["escalated"])

    def test_concurrent_reports_never_offer_one_person_twice(self):
        barrier = threading.Barrier(3)

        def create(index):
            barrier.wait(timeout=5)
            return self.store.report("plant", f"rep-{index}", "Pump fault", "maintenance", "Reactor bay",
                                     idempotency_key=f"concurrent-{index}")

        with ThreadPoolExecutor(max_workers=3) as pool:
            issues = list(pool.map(create, range(3)))
        offered = [offer["staff_id"] for issue in self.store.list_issues("plant") for offer in issue["offers"]]
        self.assertEqual(len(offered), len(set(offered)))
        self.assertEqual(1, sum(issue["escalated"] for issue in issues))

    # ---- resolution and closure ------------------------------------------
    def test_the_crew_head_resolves_and_the_poc_closes_releasing_the_crew(self):
        issue = self.started()
        self.store.acknowledge(issue["issue_id"], "staff_deepak")
        self.assertDenied("wrong_actor", lambda: self.store.complete(issue["issue_id"], "staff_deepak", "Done"))
        resolved = self.store.complete(issue["issue_id"], "staff_ravi", "Bearing replaced")
        self.assertEqual("awaiting_poc", resolved["status"])
        self.assertEqual(self.clock.value, resolved["crew_resolved_at"])
        for actor in ("rep_1", "staff_ravi"):
            self.assertDenied("wrong_actor", lambda actor=actor: self.store.confirm(issue["issue_id"], actor, True))
        self.clock.value += 30
        closed = self.store.confirm(issue["issue_id"], POC, True, "Checked on site")
        self.assertEqual("closed", closed["status"])
        self.assertEqual(self.clock.value, closed["closed_at"])
        self.assertTrue(all(seat["released_at"] == self.clock.value for seat in closed["crew"]))
        self.assertEqual("closed", events(closed)[-1])

    def test_resolving_withdraws_open_member_offers(self):
        issue = self.started()
        resolved = self.store.complete(issue["issue_id"], "staff_ravi", "Fixed by the head alone")
        self.assertEqual([], resolved["offers"])
        self.assertEqual(2, resolved["events"][-2]["details"]["count"])
        self.assertDenied("invalid_transition", lambda: self.store.acknowledge(issue["issue_id"], "staff_deepak"))

    def test_the_crew_is_free_for_new_work_once_the_head_marks_it_resolved(self):
        self.resolved()
        self.assertEqual("crew_head", roles(self.report())["staff_ravi"])

    def test_poc_reopen_keeps_the_same_crew_head(self):
        issue = self.resolved()
        reopened = self.store.confirm(issue["issue_id"], POC, False, "Still tripping")
        self.assertEqual("in_progress", reopened["status"])
        self.assertEqual("staff_ravi", reopened["crew_head_id"])
        self.assertEqual(1, reopened["reopen_count"])
        self.assertIsNone(reopened["crew_resolved_at"])
        self.store.complete(issue["issue_id"], "staff_ravi", "Motor realigned")
        closed = self.store.confirm(issue["issue_id"], ORGANIZER, True)
        self.assertEqual("closed", closed["status"])

    def test_reopen_releases_a_crew_head_now_busy_elsewhere(self):
        first = self.resolved()
        other = self.report()
        self.store.acknowledge(other["issue_id"], "staff_ravi")   # Ravi took new work meanwhile
        reopened = self.store.confirm(first["issue_id"], POC, False, "Still tripping")
        self.assertEqual("forming_crew", reopened["status"])
        self.assertIsNone(reopened["crew_head_id"])
        self.assertIn("crew_released", events(reopened))
        self.assertEqual("crew_head", roles(reopened)["staff_sara"])   # Ravi is never asked twice
        self.assertEqual("in_progress", self.store.issue(other["issue_id"])["status"])

    def test_stale_cards_are_rejected_and_a_closed_replay_is_idempotent(self):
        issue = self.started()
        self.assertDenied("stale_version", lambda: self.store.complete(
            issue["issue_id"], "staff_ravi", "Done", expected_version=issue["version"] - 1))
        resolved = self.store.complete(issue["issue_id"], "staff_ravi", "Done", expected_version=issue["version"])
        self.assertDenied("stale_version", lambda: self.store.confirm(
            issue["issue_id"], POC, True, expected_version=issue["version"]))
        closed = self.store.confirm(issue["issue_id"], POC, True, expected_version=resolved["version"])
        replay = self.store.confirm(issue["issue_id"], POC, True, expected_version=resolved["version"])
        self.assertEqual(closed["version"], replay["version"])
        self.assertEqual(1, events(replay).count("closed"))
        self.assertDenied("invalid_transition", lambda: self.store.confirm(self.report()["issue_id"], POC, True))

    def test_follow_up_escalates_without_removing_the_crew_head(self):
        issue = self.started()
        self.clock.value += 300
        changed = self.store.tick("plant")[0]
        self.assertEqual("resolution_follow_up_overdue", changed["escalation_reason"])
        self.assertEqual("in_progress", changed["status"])
        self.assertEqual("staff_ravi", changed["crew_head_id"])
        self.assertEqual([], [item for item in self.store.tick("plant") if item["issue_id"] == issue["issue_id"]])
        self.assertEqual("awaiting_poc", self.store.complete(issue["issue_id"], "staff_ravi", "Done late")["status"])

    # ---- several departments and prerequisites ---------------------------
    def test_two_departments_make_a_parent_ticket_that_closes_with_its_children(self):
        parent = self.report(["maintenance", "safety"], summary="Pump leak and gas smell")
        self.assertTrue(parent["is_parent"])
        self.assertEqual("blocked", parent["status"])
        self.assertEqual([], parent["offers"])
        children = [child["issue_id"] for child in parent["dependencies"]]
        self.assertEqual(["maintenance", "safety"], sorted(child["category"] for child in parent["dependencies"]))
        for child_id in children:
            child = self.store.issue(child_id)
            head = next(offer["staff_id"] for offer in child["offers"] if offer["role"] == "crew_head")
            self.store.acknowledge(child_id, head)
            self.store.complete(child_id, head, "Fixed")
            self.store.confirm(child_id, POC, True)
            if child_id == children[0]:
                self.assertEqual("blocked", self.store.issue(parent["issue_id"])["status"])
        closed = self.store.issue(parent["issue_id"])
        self.assertEqual("closed", closed["status"])
        self.assertEqual(("closed", "system"), (closed["events"][-1]["event"], closed["events"][-1]["actor_id"]))
        self.assertDenied("unknown_category", lambda: self.report(["maintenance", "maintenance"]))

    def test_a_prerequisite_blocks_resolution_until_it_is_closed(self):
        parent = self.started()
        child = self.report("safety", summary="Isolate the gas line first")
        self.assertDenied("wrong_actor", lambda: self.store.link_dependency(parent["issue_id"], child["issue_id"], "rep_1"))
        blocked = self.store.link_dependency(parent["issue_id"], child["issue_id"], "staff_ravi")
        self.assertEqual("blocked", blocked["status"])
        self.assertDenied("dependency_open", lambda: self.store.complete(parent["issue_id"], "staff_ravi", "Done"))
        self.store.acknowledge(child["issue_id"], "staff_meena")
        self.store.complete(child["issue_id"], "staff_meena", "Line isolated")
        self.store.confirm(child["issue_id"], POC, True)
        resumed = self.store.issue(parent["issue_id"])
        self.assertEqual("in_progress", resumed["status"])
        self.assertEqual("awaiting_poc", self.store.complete(parent["issue_id"], "staff_ravi", "Done")["status"])

    def test_a_head_accepting_while_blocked_waits_and_cycles_are_denied(self):
        parent = self.report()
        child = self.report("safety")
        self.assertDenied("invalid_request", lambda: self.store.link_dependency(parent["issue_id"], child["issue_id"], None))
        self.store.link_dependency(parent["issue_id"], child["issue_id"], ORGANIZER)
        self.assertDenied("dependency_cycle", lambda: self.store.link_dependency(child["issue_id"], parent["issue_id"], POC))
        accepted = self.store.acknowledge(parent["issue_id"], "staff_ravi")
        self.assertEqual("blocked", accepted["status"])
        self.assertEqual("in_progress", accepted["resume_status"])

    # ---- organizer review ------------------------------------------------
    def test_review_request_changes_no_crew_state_and_retries_are_idempotent(self):
        before = self.started()
        issue_id = before["issue_id"]
        self.clock.value += 1
        reviewed = self.store.request_escalation(issue_id, "rep_1", "Nobody is on site yet.",
                                                expected_version=before["version"], idempotency_key="review-1")
        for field in ("status", "version", "crew_head_id", "offers", "resolution_deadline", "started_at"):
            self.assertEqual(before[field], reviewed[field])
        self.assertEqual("organizer_review_requested", reviewed["escalation_reason"])
        replay = self.store.request_escalation(issue_id, "rep_1", "Nobody is on site yet.",
                                              expected_version=before["version"], idempotency_key="review-1")
        self.assertEqual(reviewed, replay)
        self.assertDenied("idempotency_conflict", lambda: self.store.request_escalation(
            issue_id, "rep_1", "Changed note", idempotency_key="review-1"))
        for actor in ("another_reporter", "staff_ravi"):
            self.assertDenied("wrong_actor", lambda actor=actor: self.store.request_escalation(issue_id, actor))
        self.assertTrue(self.store.request_escalation(issue_id, POC, idempotency_key="poc-review")["escalated"])

    def test_review_request_is_refused_once_resolved_or_closed(self):
        issue = self.resolved()
        self.assertDenied("invalid_transition", lambda: self.store.request_escalation(issue["issue_id"], "rep_1"))
        self.store.confirm(issue["issue_id"], POC, True)
        self.assertDenied("invalid_transition", lambda: self.store.request_escalation(issue["issue_id"], "rep_1"))

    def test_concurrent_same_review_request_records_one_audit_event(self):
        issue = self.started()

        def request(_):
            return self.store.request_escalation(issue["issue_id"], "rep_1", "Please review.",
                                                 expected_version=issue["version"], idempotency_key="same-review")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(request, range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(1, events(results[0]).count("organizer_review_requested"))

    # ---- input checks, availability and configuration ----------------------
    def test_idempotent_reports_persist_and_a_changed_payload_conflicts(self):
        first = self.report(idempotency_key="duplicate-key")
        second = self.report(idempotency_key="duplicate-key")
        self.assertEqual(first["issue_id"], second["issue_id"])
        self.assertDenied("idempotency_conflict", lambda: self.report(idempotency_key="duplicate-key", summary="Different"))
        reopened = store_again(self.clock)
        self.assertEqual([first["issue_id"]], [issue["issue_id"] for issue in reopened.list_issues("plant")])

    def test_invalid_reports_and_priorities_are_explicit(self):
        self.assertDenied("unknown_category", lambda: self.report(category="water issue"))
        self.assertDenied("unknown_location", lambda: self.report(location="somewhere"))
        self.assertDenied("invalid_request", lambda: self.report(idempotency_key=None))
        self.assertDenied("invalid_priority", lambda: self.report(priority="extreme"))
        self.assertDenied("invalid_priority", lambda: self.report(priority=["high"]))
        self.assertEqual("high", self.report(priority="urgent")["priority"])     # older two-level inputs
        self.assertEqual("medium", self.report(priority="normal")["priority"])
        self.assertDenied("invalid_request", lambda: self.store.complete(self.report()["issue_id"], "staff_ravi", {"note": 1}))
        self.assertDenied("invalid_request", lambda: self.store.confirm(self.report()["issue_id"], None, True))

    def test_unavailable_people_are_skipped_and_a_withdrawn_offer_moves_on(self):
        self.assertDenied("wrong_actor", lambda: self.store.set_availability("staff_ravi", False, "guest"))
        issue = self.report()
        self.store.set_availability("staff_ravi", False)
        self.assertDenied("staff_unavailable", lambda: self.store.acknowledge(issue["issue_id"], "staff_ravi"))
        current = self.store.issue(issue["issue_id"])
        self.assertEqual("crew_head", roles(current)["staff_sara"])
        self.assertIn("offer_withdrawn", events(current))
        self.assertIsNone(current["crew_head_id"])

    def test_availability_change_after_acceptance_keeps_the_crew_head(self):
        issue = self.started()
        self.store.set_availability("staff_ravi", False)
        self.assertEqual("staff_ravi", self.store.issue(issue["issue_id"])["crew_head_id"])
        self.assertEqual("awaiting_poc", self.store.complete(issue["issue_id"], "staff_ravi", "Done")["status"])

    def test_deadlines_are_configurable_and_not_arrival_promises(self):
        self.assertDenied("wrong_actor", lambda: self.store.configure_timeouts("plant", 2, 5, "guest"))
        self.store.configure_timeouts("plant", 2, 5)
        issue = self.report()
        self.assertEqual({self.clock.value + 2}, {offer["expires_at"] for offer in issue["offers"]})
        started = self.store.acknowledge(issue["issue_id"], "staff_ravi")
        self.assertEqual(self.clock.value + 5, started["follow_up_at"])

    def test_configuration_defaults_the_lead_and_the_poc(self):
        store = store_again(self.clock)
        store.seed_demo()
        leads = {row["name"]: row["can_lead"] for row in store.roster("wedding-demo") if row["department"] == "Audio"}
        self.assertEqual({"Ravi": True, "Sara": False}, leads)
        store.configure_event("expo", "Expo", [{"name": "AV"}], ["Hall"], [{"name": "Asha", "department_id": "av"}])
        profile = store.event_profile("expo")
        self.assertEqual(profile["organizer_id"], profile["poc_id"])
        self.assertEqual(3, profile["departments"][0]["crew_size"])
        self.assertDenied("invalid_request", lambda: store.configure_event(
            "bad", "Bad", [{"name": "AV", "crew_size": -1}], ["Hall"], []))


if __name__ == "__main__":
    unittest.main()
