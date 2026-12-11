"""Regression tests for shift handover reconciliation and tile recovery orders.

These tests mirror the operational story: renumbered handover sheets must not
look like physical movement, an off-rack tile is a one-piece shortage, and the
recovery order plans carbon-aware adaptive stub queries with side deadlines,
idempotent concurrent replies, evidence review and receipt-bound tasks.
"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import threading
import time
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import recovery
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


TILE = "T-42"


def canonical_fixture():
    """The school + three stations + joint stub example from the operations brief."""
    parties = [
        {"id": "school", "side": "school", "name": "槐湾学校", "receipt_id": "R-school"},
        {"id": "east", "side": "other", "name": "东站", "receipt_id": "R-east"},
        {"id": "west", "side": "other", "name": "西站", "receipt_id": "R-west"},
        {"id": "south", "side": "other", "name": "南站", "receipt_id": "R-south"},
    ]
    receipts = [{"receipt_id": f"R-{p['id']}", "tile": TILE, "parties": [p["id"]]}
                for p in parties]
    receipts.append({"receipt_id": "R-joint", "tile": TILE, "parties": ["school", "east"]})
    stubs = [{"stub_id": f"ST-{p['id']}", "receipt_id": f"R-{p['id']}",
              "parties": [p["id"]]} for p in parties]
    stubs.append({"stub_id": "ST-joint", "receipt_id": "R-joint",
                  "parties": ["school", "east"]})
    return parties, receipts, stubs


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "recovery.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def expect_error(self, action, data, code, status=409):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def seed_renumbered_handover(self, second_present=True, second_no="PIECE-2",
                                 second_order="HO-PM", second_sheet="DAN-002",
                                 rename=("DAN-001", "DAN-002")):
        self.call("record-handover-order", {
            "order_id": "HO-AM", "shift": "morning", "sheet_no": "DAN-001",
            "at": 1796846400, "operator": "morning-crew",
            "lines": [{"line_id": "L1", "tile": TILE, "line_no": "PIECE-1",
                       "present": True, "location": "rack-A"}]})
        self.call("record-handover-order", {
            "order_id": second_order, "shift": "evening", "sheet_no": second_sheet,
            "copied_from": "HO-AM", "at": 1796846460, "operator": "evening-crew",
            "renames": [{"old": rename[0], "new": rename[1]}],
            "lines": [{"line_id": "L2", "tile": TILE, "line_no": second_no,
                       "present": second_present,
                       "location": "rack-A" if second_present else ""}]})


class HandoverComparisonTests(ServiceCase):
    def test_renumbered_copy_shows_document_add_remove_but_zero_physical_change(self):
        self.seed_renumbered_handover()
        report = self.call("compare-handover-orders",
                           {"morning_order": "HO-AM", "evening_order": "HO-PM"})
        # The raw document comparison still explains the observed 添一条/撤一条.
        self.assertEqual((report["added_count"], report["removed_count"]), (1, 1))
        self.assertEqual(report["renumbered_count"], 1)
        # But the same physical tile never moved.
        self.assertEqual(report["physical_change"], 0)
        self.assertEqual(report["physical_delta"], 0)
        self.assertEqual(report["shortage_count"], 0)
        self.assertFalse(report["recovery_required"])
        match = report["matched"][0]
        self.assertEqual(match["tile"], TILE)
        self.assertTrue(match["number_renamed"])
        self.assertEqual(match["relation"], "kept")

    def test_changed_number_still_finds_the_two_original_orders(self):
        self.seed_renumbered_handover()
        self.call("record-handover-order", {
            "order_id": "HO-PM2", "shift": "evening", "sheet_no": "DAN-003",
            "copied_from": "HO-PM", "at": 1796846500,
            "renames": [{"old": "DAN-002", "new": "DAN-003"}],
            "lines": [{"line_id": "L3", "tile": TILE, "line_no": "PIECE-3",
                       "present": False}]})
        lookup = self.call("lookup-handover-number", {"number": "DAN-003"})
        self.assertIn("DAN-001", lookup["chain"])
        self.assertIn("DAN-003", lookup["chain"])
        order_ids = {order["order_id"] for order in lookup["orders"]}
        # Both shift sheets (morning original and the evening copy) are reachable.
        self.assertIn("HO-AM", order_ids)
        self.assertIn("HO-PM", order_ids)
        self.assertGreaterEqual(lookup["original_order_count"], 2)

    def test_tile_on_rack_in_morning_off_rack_at_handover_is_one_shortage(self):
        self.seed_renumbered_handover(second_present=False)
        report = self.call("compare-handover-orders",
                           {"morning_order": "HO-AM", "evening_order": "HO-PM"})
        self.assertEqual(report["shortage_count"], 1)
        self.assertEqual(report["missing_count"], 1)
        self.assertEqual(report["shortage_tiles"], [TILE])
        self.assertEqual(report["physical_change"], -1)
        self.assertTrue(report["recovery_required"])
        self.assertEqual(report["shortages"][0]["relation"], "shortage")
        verify = self.call("verify-handover-tile",
                           {"tile": TILE, "morning_order": "HO-AM", "evening_order": "HO-PM"})
        self.assertEqual(verify["shortage_count"], 1)
        self.assertEqual([o["order_id"] for o in verify["original_orders"]],
                         ["HO-AM", "HO-PM"])

    def test_inline_sheets_reconcile_without_registering_orders(self):
        report = self.call("compare-handover-orders", {
            "sheet_a": {"lines": [{"line_id": "a1", "tile": "T-9", "line_no": "N-1",
                                   "present": True}]},
            "sheet_b": {"lines": [{"line_id": "b1", "tile": "T-9", "line_no": "N-2",
                                   "present": True}],
                        "renames": [{"old": "N-1", "new": "N-2"}]}})
        self.assertEqual(report["added_count"], 1)
        self.assertEqual(report["removed_count"], 1)
        self.assertEqual(report["physical_change"], 0)
        self.assertEqual(report["renumbered_count"], 1)

    def test_concurrent_rechecks_meet_the_100_millisecond_budget(self):
        self.seed_renumbered_handover(second_present=False, second_order="HO-PM2",
                                      second_sheet="DAN-003",
                                      rename=("DAN-001", "DAN-003"))
        latencies = []
        lock = threading.Lock()

        def shift_rechecks():
            for _ in range(10):
                started = time.perf_counter()
                self.call("verify-handover-tile",
                          {"tile": TILE, "morning_order": "HO-AM", "evening_order": "HO-PM2"})
                elapsed_ms = (time.perf_counter() - started) * 1000
                with lock:
                    latencies.append(elapsed_ms)

        threads = [threading.Thread(target=shift_rechecks) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(latencies), 20)
        fast = sum(latency < 100 for latency in latencies)
        self.assertGreaterEqual(fast, 19, f"latencies={sorted(latencies)}")


class PlannerTests(unittest.TestCase):
    def test_canonical_five_stub_example_trades_school_against_other_sites(self):
        parties, receipts, stubs = canonical_fixture()
        result = recovery.plan_recovery(parties, stubs, {"school": 1, "other": 2})
        self.assertTrue(result["feasible"])
        self.assertTrue(result["conflict"])  # (1,2) is not achievable together
        # School-first priority protects the pre-class deadline.
        self.assertEqual(result["first_stub_id"], "ST-school")
        self.assertEqual(result["promises"], {"school": 1, "other": 3})
        vectors = {tuple(sorted(o["promises"].items())) for o in result["pareto_options"]}
        self.assertIn((("other", 2), ("school", 2)), vectors)
        self.assertIn((("other", 3), ("school", 1)), vectors)
        balanced = recovery.plan_stubs(parties, stubs, 1, 2, policy="balanced")
        self.assertEqual(balanced["first_stub_id"], "ST-joint")
        self.assertEqual(balanced["promises"], {"school": 2, "other": 2})

    def test_deadlines_met_when_strategy_exists(self):
        parties = [{"id": "school", "side": "school"},
                   {"id": "east", "side": "other"},
                   {"id": "west", "side": "other"}]
        stubs = [{"stub_id": "ST-school", "parties": ["school"]},
                 {"stub_id": "ST-east", "parties": ["east"]},
                 {"stub_id": "ST-west", "parties": ["west"]}]
        result = recovery.plan_recovery(parties, stubs, {"school": 1, "other": 2})
        self.assertFalse(result["conflict"])
        self.assertEqual(result["promises"], {"school": 1, "other": 2})
        self.assertEqual(result["first_stub_id"], "ST-school")

    def test_shared_carbon_sheet_can_make_identification_impossible(self):
        parties, _, stubs = canonical_fixture()
        coupled = [dict(stub, carbon_group="BACKING-1") for stub in stubs]
        result = recovery.plan_recovery(parties, coupled, {"school": 4, "other": 4})
        self.assertFalse(result["feasible"])
        self.assertEqual(result["options"], [])

    def test_carbon_constraint_is_respected_inside_every_tree_path(self):
        parties = [{"id": "school", "side": "school"},
                   {"id": "east", "side": "other"},
                   {"id": "west", "side": "other"}]
        stubs = [{"stub_id": "ST-school", "parties": ["school"]},
                 {"stub_id": "ST-east", "parties": ["east"], "carbon_group": "CG1"},
                 {"stub_id": "ST-west", "parties": ["west"], "carbon_group": "CG1"}]
        result = recovery.plan_recovery(parties, stubs, {"school": 1, "other": 2})
        self.assertTrue(result["feasible"])

        def walk(node, used_groups):
            if "leaf" in node:
                return
            stub = next(s for s in stubs if s["stub_id"] == node["stub"])
            group = stub.get("carbon_group")
            if group:
                self.assertNotIn(group, used_groups)
                used_groups = used_groups | {group}
            walk(node["yes"], used_groups)
            walk(node["no"], used_groups)

        for option in result["options"]:
            walk(option["tree"], set())

    def test_every_pareto_option_tree_resolves_all_parties_with_promised_depth(self):
        parties, _, stubs = canonical_fixture()
        result = recovery.plan_recovery(parties, stubs, {"school": 2, "other": 3})
        for option in result["options"]:
            depths = option["depth"]
            for party in parties:
                self.assertIn(party["id"], depths)
            self.assertEqual(option["promises"]["school"],
                             max(depths[p["id"]] for p in parties if p["side"] == "school"))
            self.assertEqual(option["promises"]["other"],
                             max(depths[p["id"]] for p in parties if p["side"] == "other"))

    def test_planner_rejects_unknown_party_and_duplicate_stub(self):
        with self.assertRaises(ValueError):
            recovery.plan_recovery([{"id": "s"}], [{"stub_id": "a", "parties": ["ghost"]}])
        with self.assertRaises(ValueError):
            recovery.plan_recovery([{"id": "s"}], [
                {"stub_id": "a", "parties": ["s"]}, {"stub_id": "a", "parties": ["s"]}])


class RecoveryOrderWorkflowTests(ServiceCase):
    def open_canonical(self, order_id="RO-1", **changes):
        parties, receipts, stubs = canonical_fixture()
        data = {"order_id": order_id, "tile": TILE, "operator": "keeper-lin",
                "parties": parties, "receipts": receipts, "stubs": stubs,
                "school_deadline": 1, "other_deadline": 2}
        data.update(changes)
        return self.call("open-tile-recovery-order", data)

    def test_open_order_reports_deliverable_shifts_and_first_stub_on_readback(self):
        order = self.open_canonical()
        self.assertEqual(order["status"], "open")
        self.assertTrue(order["feasible"])
        self.assertTrue(order["conflict"])
        self.assertEqual(order["first_stub_id"], "ST-school")
        self.assertEqual(order["school_max_shifts"], 1)
        self.assertEqual(order["other_max_shifts"], 3)
        self.assertEqual(order["deadlines"], {"school": 1, "other": 2})
        readback = self.call("read-recovery-order", {"order_id": "RO-1"})
        self.assertEqual(readback["first_stub_id"], "ST-school")
        self.assertEqual(readback["school_latest_shift"], 1)
        self.assertEqual(readback["other_latest_shift"], 3)
        self.assertEqual(len(readback["pareto_options"]), 2)

    def test_school_branch_resolves_in_one_shift_and_binds_task_to_school_receipt(self):
        self.open_canonical()
        reply = self.call("reveal-recovery-stub",
                          {"order_id": "RO-1", "stub_id": "ST-school", "answer": True,
                           "reporter": "archivist-a"})
        self.assertEqual(reply["status"], "task_assigned")
        self.assertEqual(reply["identified_party"], "school")
        self.assertEqual(reply["shifts_used"], 1)
        self.assertIsNone(reply["next_stub_id"])
        task = reply["retrieval_task"]
        self.assertEqual(task["receipt_id"], "R-school")
        self.assertEqual(task["party"], "school")
        # The target receipt carries the retrieval task; the other receipts still
        # show the signed tile number but have no task under their names.
        school_receipt = self.call("inspect-pickup-receipt", {"receipt_id": "R-school"})
        self.assertIsNotNone(school_receipt["recovery_task"])
        self.assertEqual(school_receipt["signed_tile_no"], TILE)
        for receipt_id in ("R-east", "R-west", "R-south", "R-joint"):
            receipt = self.call("inspect-pickup-receipt", {"receipt_id": receipt_id})
            self.assertEqual(receipt["signed_tile_no"], TILE)
            self.assertIsNone(receipt["recovery_task"], receipt_id)
            self.assertFalse(receipt["has_retrieval_task"])

    def test_other_station_branch_honors_three_shift_promise(self):
        self.open_canonical()
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-1", "stub_id": "ST-school", "answer": False})
        self.assertEqual(self.call("inspect-recovery-order", {"order_id": "RO-1"})["next_stub_id"],
                         "ST-west")
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-1", "stub_id": "ST-west", "answer": False})
        final = self.call("reveal-recovery-stub",
                           {"order_id": "RO-1", "stub_id": "ST-south", "answer": False})
        self.assertEqual(final["identified_party"], "east")
        self.assertEqual(final["shifts_used"], 3)
        self.assertEqual(final["retrieval_task"]["receipt_id"], "R-east")
        # The opening promises remain the reported worst-case shifts.
        self.assertEqual(final["school_max_shifts"], 1)
        self.assertEqual(final["other_max_shifts"], 3)

    def test_balanced_plan_uses_joint_stub_and_resolves_school_at_shift_two(self):
        order = self.open_canonical("RO-B", policy="balanced")
        self.assertEqual(order["first_stub_id"], "ST-joint")
        self.assertEqual(order["promises"], {"school": 2, "other": 2})
        joint = self.call("reveal-recovery-stub",
                           {"order_id": "RO-B", "stub_id": "ST-joint", "answer": True})
        self.assertEqual(joint["consistent_parties"], ["school", "east"])
        self.assertEqual(joint["next_stub_id"], "ST-school")
        final = self.call("reveal-recovery-stub",
                          {"order_id": "RO-B", "stub_id": "ST-school", "answer": True})
        self.assertEqual(final["identified_party"], "school")
        self.assertEqual(final["shifts_used"], 2)
        self.assertEqual(final["retrieval_task"]["receipt_id"], "R-school")

    def test_carbon_sibling_is_rejected_after_one_leaf_is_peeled(self):
        parties = [{"id": "school", "side": "school"},
                   {"id": "east", "side": "other"},
                   {"id": "west", "side": "other"}]
        receipts = [{"receipt_id": f"R-{p['id']}", "tile": TILE, "parties": [p["id"]]}
                    for p in parties]
        stubs = [{"stub_id": "ST-school", "receipt_id": "R-school", "parties": ["school"]},
                 {"stub_id": "ST-east", "receipt_id": "R-east", "parties": ["east"],
                  "carbon_group": "CG1"},
                 {"stub_id": "ST-west", "receipt_id": "R-west", "parties": ["west"],
                  "carbon_group": "CG1"}]
        self.call("open-tile-recovery-order",
                  {"order_id": "RO-CG", "tile": TILE, "parties": parties,
                   "receipts": receipts, "stubs": stubs,
                   "school_deadline": 1, "other_deadline": 2})
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-CG", "stub_id": "ST-school", "answer": False})
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-CG", "stub_id": "ST-east", "answer": False})
        view = self.call("inspect-recovery-order", {"order_id": "RO-CG"})
        self.assertIn("ST-west", view["burned_stubs"])
        self.expect_error("reveal-recovery-stub",
                          {"order_id": "RO-CG", "stub_id": "ST-west", "answer": True},
                          "carbon_copy_burned")

    def test_infeasible_order_is_pending_evidence_and_supplement_replans(self):
        parties, receipts, _ = canonical_fixture()
        coupled = [{"stub_id": f"S{i}", "parties": [p["id"]], "carbon_group": "ONE"}
                   for i, p in enumerate(parties)]
        order = self.call("open-tile-recovery-order",
                          {"order_id": "RO-PEND", "tile": TILE, "parties": parties,
                           "receipts": receipts, "stubs": coupled})
        self.assertEqual(order["status"], "pending_evidence")
        self.assertTrue(order["pending_evidence"])
        self.assertFalse(order["dispatch_allowed"])
        self.assertTrue(order["warehouse_hold"])
        self.expect_error("reveal-recovery-stub",
                          {"order_id": "RO-PEND", "stub_id": "S0", "answer": True},
                          "recovery_pending_evidence")
        _, _, stubs = canonical_fixture()
        supplemented = self.call("add-recovery-stubs",
                                 {"order_id": "RO-PEND", "stubs": stubs})
        self.assertEqual(supplemented["status"], "open")
        self.assertEqual(supplemented["first_stub_id"], "ST-school")
        reply = self.call("reveal-recovery-stub",
                          {"order_id": "RO-PEND", "stub_id": "ST-school", "answer": True})
        self.assertEqual(reply["status"], "task_assigned")

    def test_sequential_retry_is_idempotent_and_conflicting_reply_rejected(self):
        self.open_canonical()
        first = self.call("reveal-recovery-stub",
                          {"order_id": "RO-1", "stub_id": "ST-school", "answer": True})
        retry = self.call("reveal-recovery-stub",
                          {"order_id": "RO-1", "stub_id": "ST-school", "answer": True})
        self.assertTrue(retry["reply_replayed"])
        self.assertEqual(retry["shifts_used"], 1)
        self.assertEqual(retry["identified_party"], first["identified_party"])
        self.expect_error("reveal-recovery-stub",
                          {"order_id": "RO-1", "stub_id": "ST-school", "answer": False},
                          "stub_reply_conflict")

    def test_concurrent_reports_of_same_copy_charge_one_shift(self):
        self.open_canonical("RO-CONC")
        barrier = threading.Barrier(2)

        def report(index):
            barrier.wait()
            result, replayed = self.app.dispatch(
                "reveal-recovery-stub",
                {"order_id": "RO-CONC", "stub_id": "ST-school", "answer": True,
                 "reporter": f"shift-{index}"})
            return result, replayed

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(report, (0, 1)))
        views = [result for result, _ in outcomes]
        self.assertTrue(all(view["shifts_used"] == 1 for view in views))
        self.assertTrue(any(view.get("reply_replayed") for view in views))
        with self.app.storage.connection() as db:
            count = db.execute(
                "SELECT COUNT(*) AS n FROM recovery_stub_replies WHERE order_id='RO-CONC' "
                "AND stub_id='ST-school'").fetchone()["n"]
        self.assertEqual(count, 1)

    def test_late_record_contradicting_replies_marks_order_for_review(self):
        self.open_canonical("RO-LATE")
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-LATE", "stub_id": "ST-school", "answer": True})
        view = self.call("register-late-handover-record", {
            "order_id": "RO-LATE", "record_id": "LR-7",
            "source": "late-handover-record", "excludes": ["school"]})
        self.assertEqual(view["status"], "needs_review")
        self.assertTrue(view["needs_review"])
        self.assertTrue(view["review_reasons"])

    def test_consistent_late_exclusion_continues_schedule_and_can_resolve_early(self):
        self.open_canonical("RO-EXT")
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-EXT", "stub_id": "ST-school", "answer": False})
        record = self.call("register-late-handover-record",
                           {"order_id": "RO-EXT", "record_id": "LR-EXT",
                            "excludes": ["south"]})
        self.assertEqual(record["status"], "open")
        self.assertEqual(record["consistent_parties"], ["east", "west"])
        # The opening tree still names ST-west for the next shift.
        self.assertEqual(record["next_stub_id"], "ST-west")
        final = self.call("reveal-recovery-stub",
                          {"order_id": "RO-EXT", "stub_id": "ST-west", "answer": False})
        self.assertEqual(final["identified_party"], "east")
        self.assertEqual(final["shifts_used"], 2)  # late exclusion deducted a candidate

    def test_contradictory_stub_replies_mark_review(self):
        self.open_canonical("RO-CONTRA")
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-CONTRA", "stub_id": "ST-school", "answer": True})
        view = self.call("reveal-recovery-stub",
                         {"order_id": "RO-CONTRA", "stub_id": "ST-east", "answer": True})
        self.assertEqual(view["status"], "needs_review")
        self.assertEqual(view["consistent_parties"], [])

    def test_replan_switches_to_pareto_balanced_arrangement(self):
        self.open_canonical("RO-PLAN")
        replanned = self.call("replan-recovery-order",
                              {"order_id": "RO-PLAN", "policy": "balanced"})
        self.assertEqual(replanned["first_stub_id"], "ST-joint")
        self.assertEqual(replanned["promises"], {"school": 2, "other": 2})
        self.assertEqual(replanned["plan_revision"], 2)
        self.assertTrue(replanned["plan_revised"])

    def test_task_assignment_requires_resolution_and_validates_receipt(self):
        self.open_canonical("RO-TASK")
        self.expect_error("assign-recovery-task", {"order_id": "RO-TASK"},
                          "recovery_not_resolved")
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-TASK", "stub_id": "ST-school", "answer": True})
        self.expect_error("assign-recovery-task",
                          {"order_id": "RO-TASK", "receipt_id": "R-east"},
                          "receipt_party_mismatch")
        assigned = self.call("assign-recovery-task",
                             {"order_id": "RO-TASK", "receipt_id": "R-school",
                              "operator": "school-desk"})
        self.assertEqual(assigned["task"]["receipt_id"], "R-school")
        again = self.call("assign-recovery-task", {"order_id": "RO-TASK"})
        self.assertEqual(again["task"]["task_id"], assigned["task"]["task_id"])
        accepted = self.call("accept-retrieval-task", {"order_id": "RO-TASK",
                                                        "operator": "school-desk"})
        self.assertEqual(accepted["task"]["status"], "accepted")

    def test_state_survives_application_restart(self):
        self.open_canonical("RO-RESTART")
        self.call("reveal-recovery-stub",
                  {"order_id": "RO-RESTART", "stub_id": "ST-school", "answer": True})
        restarted = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        view = restarted.dispatch("read-recovery-order", {"order_id": "RO-RESTART"})[0]
        self.assertEqual(view["status"], "task_assigned")
        self.assertEqual(view["identified_party"], "school")
        self.assertEqual(view["retrieval_task"]["receipt_id"], "R-school")
        receipt = restarted.dispatch("inspect-pickup-receipt",
                                     {"receipt_id": "R-joint"})[0]
        self.assertIsNone(receipt["recovery_task"])

    def test_http_endpoint_serves_recovery_actions(self):
        api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(api.server_close)
        thread = threading.Thread(target=api.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(api.shutdown)
        conn = HTTPConnection(*api.server_address, timeout=5)
        self.addCleanup(conn.close)
        body = json.dumps({
            "order_id": "RO-HTTP", "tile": TILE,
            "parties": canonical_fixture()[0],
            "receipts": canonical_fixture()[1], "stubs": canonical_fixture()[2],
            "school_deadline": 1, "other_deadline": 2})
        conn.request("POST", "/v1/actions/open-tile-recovery-order", body,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        self.assertEqual(payload["result"]["first_stub_id"], "ST-school")
        conn.request("POST", "/v1/actions/reveal-recovery-stub",
                     json.dumps({"order_id": "RO-HTTP", "stub_id": "ST-school",
                                 "answer": True}),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        revealed = json.loads(response.read())["result"]
        self.assertEqual(revealed["identified_party"], "school")


class HandoverRecoveryFixtureTests(unittest.TestCase):
    def test_documented_fixture_scenario_plays_end_to_end(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "fixture.sqlite3", configure, ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / "handover-recovery.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertGreaterEqual(len(steps), 10)


if __name__ == "__main__":
    unittest.main()
