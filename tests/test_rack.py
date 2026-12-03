"""Acceptance tests for the simulated exhibition page-rack domain.

The narrative under test:

* a valid knob witness only produces an itinerary; moving still requires the
  physical linkage to be free at push time;
* a block retrofitted as "stationary only" can never be issued a move ticket;
* a reader actually holding the shared linkage under a reservation blocks the
  same safe itinerary and leaves a concrete to-do;
* exhibitions may reserve the whole linkage run, urgent reads wait, and safe
  stops can be handed to the reader (with the real page recorded) until the
  reader personally returns it.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handoff_service.core import HandOffError, handle, new_state, seed_demo  # noqa: E402


def seeded_state():
    state = new_state()
    seed_demo(state)
    return state


def issue_and_advance(state, rack="RACK-A", **advance_args):
    ticket = handle(state, {"op": "itinerary_issue", "rack": rack})
    assert ticket["ok"], ticket
    return handle(state, {"op": "rack_advance", "ticket": ticket["ticket_id"], **advance_args})


class RackItineraryTests(unittest.TestCase):
    def setUp(self):
        self.state = seeded_state()

    def test_witnessed_knob_turns_next_page_when_linkage_free(self):
        result = issue_and_advance(self.state)
        self.assertEqual("advanced", result["decision"])
        self.assertEqual(1, result["from_page"])
        self.assertEqual(2, result["page"])
        self.assertIsNone(result["holder"])
        self.assertEqual(2, self.state["racks"]["RACK-A"]["page"])

    def test_stationary_only_block_cannot_get_move_ticket(self):
        handle(self.state, {"op": "component_move_policy", "component": "BLK-DUO-1",
                            "policy": "stationary_only"})
        refused = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        self.assertFalse(refused["ok"])
        self.assertEqual("itinerary_refused", refused["decision"])
        self.assertIn("component_policy_stationary_only_block_must_not_be_moved", refused["reasons"])
        # No ticket exists, so no move command can be fabricated either.
        self.assertEqual({}, self.state["itineraries"])
        self.assertEqual(1, self.state["racks"]["RACK-A"]["page"])

    def test_restoring_movable_policy_reissues_ticket(self):
        handle(self.state, {"op": "component_move_policy", "component": "BLK-DUO-1",
                            "policy": "stationary_only"})
        self.assertFalse(handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})["ok"])
        handle(self.state, {"op": "component_move_policy", "component": "BLK-DUO-1",
                            "policy": "movable"})
        result = issue_and_advance(self.state)
        self.assertEqual("advanced", result["decision"])
        self.assertEqual(2, result["page"])

    def test_reader_physically_holding_linkage_blocks_same_safe_itinerary(self):
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        self.assertTrue(ticket["ok"])
        # The reader is checked in and actually occupies the shared linkage.
        handle(self.state, {"op": "reservation_occupy", "reservation": "RSV-1"})
        blocked = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"]})
        self.assertEqual("blocked", blocked["decision"])
        self.assertEqual("linkage_occupied_by_reservation", blocked["kind"])
        self.assertEqual(1, blocked["page"])
        self.assertEqual(1, self.state["racks"]["RACK-A"]["page"])
        # The blocked push leaves an exact to-do instead of disappearing.
        self.assertEqual("open", self.state["todos"][-1]["status"])
        self.assertEqual("linkage_occupied_by_reservation", self.state["todos"][-1]["kind"])
        self.assertEqual(ticket["ticket_id"], self.state["todos"][-1]["ticket"])

        # Once the reader actually returns the linkage, a fresh itinerary moves.
        handle(self.state, {"op": "reservation_release", "reservation": "RSV-1"})
        moved = issue_and_advance(self.state)
        self.assertEqual("advanced", moved["decision"])
        self.assertEqual(2, moved["page"])
        self.assertEqual("resolved", self.state["todos"][-1]["status"])

    def test_ticket_is_single_use(self):
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"]})
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"]})
        self.assertEqual("ticket_not_issued", ctx.exception.code)

    def test_ticket_goes_stale_when_device_evidence_changes(self):
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        # Freeze the knob circuit after the ticket was issued.
        handle(self.state, {"op": "freeze", "circuit": "C-PAGE", "reason": "post-ticket review"})
        blocked = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"]})
        self.assertEqual("blocked", blocked["decision"])
        self.assertEqual("ticket_evidence_stale", blocked["kind"])
        self.assertEqual(1, blocked["page"])

    def test_reader_head_engaged_blocks_issuance(self):
        handle(self.state, {"op": "reader_engage", "order": "WO-V"})
        refused = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        self.assertEqual("itinerary_refused", refused["decision"])
        self.assertTrue(any("reader_head_engaged" in r for r in refused["reasons"]))
        handle(self.state, {"op": "reader_release"})
        self.assertTrue(handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})["ok"])

    def test_locked_rack_blocks_issuance(self):
        handle(self.state, {"op": "rack_lock", "rack": "RACK-A", "locked": True})
        refused = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        self.assertEqual("itinerary_refused", refused["decision"])
        self.assertIn("rack_locked_in_position", refused["reasons"])

    def test_reservation_requires_present_reader(self):
        handle(self.state, {"op": "reader_attendance", "reader": "reader-9", "present": False})
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "reservation_create", "id": "RSV-X", "reader": "reader-9",
                                "linkage": "LK-MAIN"})
        self.assertEqual("reader_not_on_duty", ctx.exception.code)


class ExhibitionAndHandoffTests(unittest.TestCase):
    def setUp(self):
        self.state = seeded_state()

    def test_exhibition_run_holds_linkage_and_queues_urgent_read(self):
        handle(self.state, {"op": "exhibition_block", "id": "EXH-1", "linkage": "LK-MAIN",
                            "from_page": 1, "to_page": 8, "order": "WO-SHOW"})
        urgent = handle(self.state, {"op": "urgent_read_request", "linkage": "LK-MAIN",
                                     "order": "WO-URGENT"})
        self.assertEqual("waiting", urgent["decision"])
        self.assertEqual("urgent_read_waiting", self.state["todos"][-1]["kind"])

        # The exhibition owner drives the rack; a foreign ticket cannot.
        for expected_page in (2, 3, 4):
            ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A",
                                         "order": "WO-SHOW"})
            moved = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"],
                                        "exhibition": "EXH-1"})
            self.assertEqual(expected_page, moved["page"])
        foreign = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        blocked = handle(self.state, {"op": "rack_advance", "ticket": foreign["ticket_id"]})
        self.assertEqual("linkage_held_by_exhibition_other_owner", blocked["kind"])

        # After the exhibition completes, the urgent order is accepted and its wait to-do resolved.
        handle(self.state, {"op": "exhibition_release", "id": "EXH-1"})
        accepted = handle(self.state, {"op": "urgent_read_request", "linkage": "LK-MAIN",
                                       "order": "WO-URGENT"})
        self.assertEqual("accepted", accepted["decision"])
        self.assertIsNone(self.state["linkages"]["LK-MAIN"]["holder"])
        self.assertTrue(all(t["status"] == "resolved"
                            for t in self.state["todos"] if t["kind"] == "urgent_read_waiting"))

    def test_safe_stop_handoff_records_real_page_and_requires_personal_return(self):
        handle(self.state, {"op": "exhibition_block", "id": "EXH-1", "linkage": "LK-MAIN",
                            "from_page": 1, "to_page": 8})
        for _ in range(3):
            ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
            handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"],
                                "exhibition": "EXH-1"})
        self.assertEqual(4, self.state["racks"]["RACK-A"]["page"])

        handoff = handle(self.state, {"op": "linkage_handoff", "reservation": "RSV-1",
                                      "exhibition": "EXH-1", "request": "early proofread"})
        self.assertEqual(4, handoff["handoff"]["page_at_handoff"])
        self.assertEqual("paused", self.state["exhibitions"]["EXH-1"]["status"])
        self.assertEqual("reservation", self.state["linkages"]["LK-MAIN"]["holder"]["kind"])

        # Motion cannot resume while the reader holds the linkage.
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        blocked = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"],
                                      "exhibition": "EXH-1"})
        self.assertEqual("linkage_occupied_by_reservation", blocked["kind"])

        # The generic release cannot close a safe-stop hand-off; the reader must return in person.
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "reservation_release", "reservation": "RSV-1"})
        self.assertEqual("reader_must_return_in_person", ctx.exception.code)

        returned = handle(self.state, {"op": "linkage_return", "reservation": "RSV-1"})
        self.assertEqual(4, returned["page_at_return"])
        self.assertIsNone(self.state["linkages"]["LK-MAIN"]["holder"])
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        moved = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"],
                                    "exhibition": "EXH-1"})
        self.assertEqual(5, moved["page"])

    def test_late_return_slip_marks_reservation_and_is_lookupable(self):
        handle(self.state, {"op": "reservation_occupy", "reservation": "RSV-1"})
        result = handle(self.state, {"op": "linkage_return", "reservation": "RSV-1",
                                     "late": True, "note": "overran window"})
        self.assertTrue(result["late"])
        lookup = handle(self.state, {"op": "reservation_lookup", "reservation": "RSV-1"})
        self.assertTrue(lookup["reservation"]["late"])
        self.assertEqual("returned", lookup["reservation"]["status"])
        self.assertEqual(1, len(lookup["late_returns"]))
        self.assertEqual(1, lookup["actual_rack_page"])

        # A slip arriving afterwards is still recorded as a device receipt.
        handle(self.state, {"op": "late_return_note", "reservation": "RSV-1",
                            "note": "paper slip delivered next shift"})
        lookup2 = handle(self.state, {"op": "reservation_lookup", "reservation": "RSV-1"})
        self.assertEqual(2, len(lookup2["late_returns"]))

    def test_tour_stop_commitment_freezes_page_until_complete(self):
        commitment = handle(self.state, {"op": "tour_commit", "id": "TOUR-1",
                                         "linkage": "LK-MAIN"})
        self.assertEqual("active", commitment["tour_commitment"]["status"])
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        blocked = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"]})
        self.assertEqual("linkage_held_for_tour_stop", blocked["kind"])
        handle(self.state, {"op": "tour_complete", "id": "TOUR-1"})
        moved = issue_and_advance(self.state)
        self.assertEqual("advanced", moved["decision"])

    def test_last_page_boundary_records_todo(self):
        self.state["racks"]["RACK-A"]["page"] = 8
        ticket = handle(self.state, {"op": "itinerary_issue", "rack": "RACK-A"})
        blocked = handle(self.state, {"op": "rack_advance", "ticket": ticket["ticket_id"]})
        self.assertEqual("rack_at_last_page", blocked["kind"])
        self.assertEqual("open", self.state["todos"][-1]["status"])


class PersistenceTests(unittest.TestCase):
    def test_state_reopens_with_rack_position_todos_and_legacy_orders(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = os.path.join(td, "state.json")
            cli = [sys.executable, str(ROOT / "handoff")]

            def run(*args, allow_blocked=False):
                proc = subprocess.run(cli + ["--state", state_path, "--compact", "call", *args],
                                      capture_output=True, text=True, cwd=ROOT)
                body = json.loads(proc.stdout) if proc.stdout else {}
                if allow_blocked and proc.returncode == 3 and body.get("decision") == "blocked":
                    return body
                self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
                return body

            subprocess.run(cli + ["--state", state_path, "seed"], check=True,
                           capture_output=True, text=True, cwd=ROOT)
            ticket = run("--op", "itinerary_issue", "--rack", "RACK-A")["ticket_id"]
            run("--op", "rack_advance", "--ticket", ticket)
            run("--op", "reservation_occupy", "--reservation", "RSV-1")
            ticket = run("--op", "itinerary_issue", "--rack", "RACK-A")["ticket_id"]
            blocked = run("--op", "rack_advance", "--ticket", ticket, allow_blocked=True)
            self.assertEqual("blocked", blocked["decision"])

            lookup = run("--op", "reservation_lookup", "--reservation", "RSV-1")
            self.assertEqual(2, lookup["actual_rack_page"])
            self.assertTrue(any(t["status"] == "open" for t in lookup["todos"]))

            show = run("--op", "show")
            self.assertEqual(["WO-R", "WO-V"], sorted(show["state"]["orders"].keys()))
            self.assertEqual(2, show["state"]["racks"]["RACK-A"]["page"])

    def test_legacy_state_file_without_rack_keys_is_migrated(self):
        # Simulate a state file persisted before the rack domain existed.
        legacy = new_state()
        seed_demo(legacy)
        for key in ("linkages", "racks", "reservations", "todos", "itineraries"):
            legacy.pop(key, None)
        import tempfile
        from handoff_service.store import save_state, load_state
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "legacy.json")
            save_state(legacy, path)
            state = load_state(path)
            # handle() must lazily add the additive keys without touching old records.
            handle(state, {"op": "linkage_register", "id": "LK-X"})
            self.assertIn("LK-X", state["linkages"])
            self.assertIn("WO-V", state["orders"])
            self.assertIn("BLK-DUO-1", state["components"])


if __name__ == "__main__":
    unittest.main()
