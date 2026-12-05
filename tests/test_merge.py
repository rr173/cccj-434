"""In-process tests for the parallel-editing merge workspace."""
from __future__ import annotations

import tempfile
import threading
import unittest

from radio_rights.errors import (
    MergeComplianceError,
    MergeConflictError,
    MergeDeliveryBlockedError,
    MergeSignoffError,
    MergeStaleDraftError,
    ValidationError,
)
from radio_rights.merge import MergeService
from radio_rights.seed import seed_database

DEADLINE = "2027-12-04T12:00:00Z"
SHOW = "show-night-corridor"
BASE = "ver-nc-original"


def make_db() -> str:
    handle = tempfile.mkdtemp(prefix="merge-test-")
    db = f"{handle}/radio.db"
    seed_database(db, reset=True)
    return db


def replace(start, end, clip, s, e, attribution="署名：灯匣广播剧团"):
    return {"start_ms": start, "end_ms": end, "action": "replace",
            "attribution": attribution,
            "pieces": [{"clip_id": clip, "source_start_ms": s, "source_end_ms": e}]}


def delete(start, end):
    return {"start_ms": start, "end_ms": end, "action": "delete"}


class MergeWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.m = MergeService(self.db)

    def ws(self, wid="ws1", base=BASE, show=SHOW):
        return self.m.create_workspace({"id": wid, "show_id": show, "base_version_id": base})

    def sub(self, pid, ranges, base=1, wid="ws1", title=None):
        return self.m.submit_proposal(wid, {
            "id": pid, "base_draft": base, "title": title or pid, "ranges": ranges})

    def approve(self, pid, reviewer="rev-a", wid="ws1"):
        self.m.approve_proposal(wid, pid, {"reviewer": reviewer})

    def withdraw(self, pid, reviewer="rev-a", wid="ws1"):
        self.m.withdraw_proposal(wid, pid, {"reviewer": reviewer})

    def current(self, wid="ws1"):
        return self.m.get_draft(wid, "current")

    def plan(self, wid="ws1", draft=None, deadline=DEADLINE, territory="CN"):
        workspace = self.m.get_workspace(wid)
        if draft is None:
            draft = workspace["current_version_no"]
        return self.m.plan_delivery(wid, {"expected_draft": draft,
                                          "territory": territory, "rights_deadline": deadline})

    # ---- workspace / drafts ----

    def test_workspace_starts_from_version_on_zero_based_continuous_timeline(self):
        self.ws()
        draft = self.current()
        self.assertEqual(draft["version_no"], 1)
        self.assertEqual(draft["duration_ms"], 280000)
        cursor = 0
        for segment in draft["segments"]:
            self.assertEqual(segment["timeline_start_ms"], cursor)
            cursor = segment["timeline_end_ms"]
        self.assertEqual(cursor, 280000)
        self.assertEqual(len(draft["segments"]), 4)

    def test_drafts_queryable_by_version_number(self):
        self.ws()
        self.sub("P1", [delete(120000, 190000)])
        self.approve("P1")
        self.m.merge_proposal("ws1", "P1")
        drafts = self.m.list_drafts("ws1")
        self.assertEqual([d["version_no"] for d in drafts], [1, 2])
        v1 = self.m.get_draft("ws1", 1)
        self.assertEqual(v1["duration_ms"], 280000)
        v2 = self.m.get_draft("ws1", 2)
        self.assertEqual(v2["duration_ms"], 210000)
        # Base draft is immutable after a merge.
        self.assertEqual(v1["segments"][2]["timeline_end_ms"], 190000)
        self.assertNotEqual(v2["draft_id"], v1["draft_id"])

    # ---- proposal submission ----

    def test_proposal_ranges_must_be_disjoint_but_may_touch(self):
        self.ws()
        with self.assertRaises(ValidationError):
            self.sub("bad", [delete(0, 45000), delete(30000, 60000)])
        proposal = self.sub("touch", [delete(0, 45000), delete(45000, 90000)])
        self.assertEqual(len(proposal["ranges"]), 2)

    def test_proposal_range_inside_segment_splits_with_trimmed_source(self):
        self.ws()
        proposal = self.sub("P1", [replace(60000, 90000, "clip-nc-star-wind", 0, 10000,
                                           attribution="插入；署名：星声团队")])
        self.approve("P1")
        draft = self.m.merge_proposal("ws1", "P1")["draft"]
        pieces = [(s["timeline_start_ms"], s["timeline_end_ms"], s["pieces"][0]["clip_id"],
                   s["pieces"][0]["source_start_ms"], s["pieces"][0]["source_end_ms"])
                  for s in draft["segments"]]
        # Original segment [45000,120000) split at 60000 and 90000; each retained
        # portion keeps its absolute source coordinates (talk-r1 spans 45000..120000).
        self.assertEqual(pieces[1], (45000, 60000, "clip-nc-talk-r1", 45000, 60000))
        self.assertEqual(pieces[2], (60000, 70000, "clip-nc-star-wind", 0, 10000))
        self.assertEqual(pieces[3], (70000, 100000, "clip-nc-talk-r1", 90000, 120000))
        self.assertEqual(draft["duration_ms"], 260000)

    def test_replace_with_different_length_shifts_following_timeline(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="第二轮替录；署名：回声实验室")])
        self.approve("P1")
        draft = self.m.merge_proposal("ws1", "P1")["draft"]
        self.assertEqual(draft["segments"][2]["timeline_start_ms"], 120000)
        self.assertEqual(draft["segments"][3]["timeline_start_ms"], 190000)
        self.assertEqual(draft["duration_ms"], 280000)

    def test_pieces_outside_clip_rejected(self):
        self.ws()
        with self.assertRaises(ValidationError):
            self.sub("bad", [replace(0, 45000, "clip-nc-star-wind", 0, 31000)])
        with self.assertRaises(ValidationError):
            self.sub("bad2", [replace(0, 45000, "nope", 0, 1000)])

    def test_layers_must_share_length(self):
        self.ws()
        with self.assertRaises(ValidationError):
            self.sub("bad", [{"start_ms": 0, "end_ms": 45000, "action": "replace",
                              "attribution": "署名：星声团队",
                              "pieces": [
                                  {"clip_id": "clip-nc-star-wind", "source_start_ms": 0, "source_end_ms": 10000},
                                  {"clip_id": "clip-nc-open", "source_start_ms": 0, "source_end_ms": 20000}]}])
        multi = self.sub("ok", [{"start_ms": 0, "end_ms": 20000, "action": "replace",
                                 "attribution": "署名：星声团队",
                                 "pieces": [
                                     {"clip_id": "clip-nc-star-wind", "source_start_ms": 0, "source_end_ms": 20000},
                                     {"clip_id": "clip-nc-open", "source_start_ms": 10000, "source_end_ms": 30000}]}])
        self.assertEqual(len(multi["ranges"][0]["pieces"]), 2)

    def test_proposal_content_is_fixed_after_submission(self):
        self.ws()
        self.sub("P1", [delete(0, 1000)])
        with self.assertRaises(ValidationError):
            self.sub("P1", [delete(0, 2000)])
        self.sub("P1", [delete(0, 1000)])  # identical resend idempotent

    # ---- signoff ----

    def test_only_approved_proposal_can_be_merged_once(self):
        self.ws()
        self.sub("P1", [delete(0, 45000)])
        with self.assertRaises(MergeSignoffError):
            self.m.merge_proposal("ws1", "P1")
        self.approve("P1")
        self.m.merge_proposal("ws1", "P1")
        with self.assertRaises(ValidationError):
            self.m.merge_proposal("ws1", "P1")
        self.assertEqual(self.m.get_workspace("ws1")["current_version_no"], 2)

    def test_withdraw_then_reapprove(self):
        self.ws()
        self.sub("P1", [delete(0, 45000)])
        self.approve("P1", "rev-a")
        self.withdraw("P1", "rev-a")
        self.assertFalse(self.m.get_proposal("ws1", "P1")["signed_off"])
        with self.assertRaises(MergeSignoffError):
            self.m.merge_proposal("ws1", "P1")
        self.approve("P1", "rev-b")
        self.assertTrue(self.m.get_proposal("ws1", "P1")["signed_off"])
        self.m.merge_proposal("ws1", "P1")
        # Withdrawal after merge does not roll back the merged edit.
        self.withdraw("P1", "rev-b")
        self.assertEqual(self.current()["duration_ms"], 235000)
        self.assertEqual(self.current()["version_no"], 2)

    # ---- conflict semantics ----

    def test_old_proposal_conflicts_when_targeted_content_was_replaced(self):
        self.ws()
        self.sub("old", [delete(120000, 190000)])
        self.sub("new", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                 attribution="替录；署名：回声实验室")])
        self.approve("old")
        self.approve("new")
        self.m.merge_proposal("ws1", "new")
        with self.assertRaises(MergeConflictError) as ctx:
            self.m.merge_proposal("ws1", "old")
        self.assertEqual(ctx.exception.details["conflicting_proposal_ids"], ["new"])
        proposal = self.m.get_proposal("ws1", "old")
        self.assertEqual(proposal["status"], "conflicted")
        self.assertTrue(proposal["conflict"]["conflicts"])
        self.assertEqual(self.m.get_workspace("ws1")["current_version_no"], 2)

    def test_conflict_even_if_same_audio_was_re_added(self):
        self.ws()
        self.sub("deleter", [delete(120000, 190000)])
        self.sub("readder", [replace(120000, 190000, "clip-nc-talk-r2", 120000, 190000,
                                     attribution="原样；署名：灯匣广播剧团")])
        self.approve("deleter")
        self.approve("readder")
        self.m.merge_proposal("ws1", "deleter")
        with self.assertRaises(MergeConflictError) as ctx:
            self.m.merge_proposal("ws1", "readder")
        self.assertEqual(ctx.exception.details["conflicting_proposal_ids"], ["deleter"])

    def test_adjacent_ranges_do_not_conflict(self):
        self.ws()
        self.sub("P1", [delete(45000, 120000)])
        self.sub("P2", [delete(120000, 190000)])
        self.approve("P1")
        self.approve("P2")
        self.m.merge_proposal("ws1", "P1")
        # Touching at 120000 is not a conflict.
        self.m.merge_proposal("ws1", "P2")
        draft = self.current()
        self.assertEqual(draft["duration_ms"], 135000)
        self.assertEqual([s["pieces"][0]["clip_id"] for s in draft["segments"]],
                         ["clip-nc-open", "clip-nc-finale"])

    def test_moved_content_is_edited_at_current_position(self):
        self.ws()
        # P1 shortens the opener, shifting segment 3 left by 35000.
        self.sub("P1", [replace(0, 45000, "clip-nc-star-wind", 0, 10000,
                                attribution="短开场；署名：星声团队")])
        # P2, authored on draft 1, targets the original talk-r2 coordinates.
        self.sub("P2", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="第二轮替录；署名：回声实验室")])
        self.approve("P1")
        self.approve("P2")
        draft1 = self.m.merge_proposal("ws1", "P1")["draft"]
        r2 = [s for s in draft1["segments"] if "talk-r2" in s["pieces"][0]["clip_id"]][0]
        self.assertEqual(r2["timeline_start_ms"], 85000)
        result = self.m.merge_proposal("ws1", "P2")["draft"]
        repl = [s for s in result["segments"] if "P2" in s["origin_proposal_ids"]]
        self.assertEqual(repl[0]["timeline_start_ms"], 85000)
        self.assertEqual(repl[0]["timeline_end_ms"], 155000)

    def test_no_op_when_nothing_removed_after_base(self):
        self.ws()
        # P2 inserts, which does not remove original content, so P1 on the same
        # region remains merge-safe (it removes what it targets).
        self.sub("insert", [replace(120000, 190000, "clip-nc-star-wind", 0, 30000,
                                    attribution="插入；署名：星声团队")])
        self.sub("delete-target", [delete(120000, 125000)])
        self.approve("insert")
        self.approve("delete-target")
        self.m.merge_proposal("ws1", "insert")
        with self.assertRaises(MergeConflictError):
            self.m.merge_proposal("ws1", "delete-target")

    def test_cannot_delete_every_segment(self):
        self.ws()
        self.sub("P1", [delete(0, 280000)])
        self.approve("P1")
        with self.assertRaises(ValidationError):
            self.m.merge_proposal("ws1", "P1")
        self.assertEqual(self.m.get_proposal("ws1", "P1")["status"], "submitted")

    # ---- concurrency ----

    def test_concurrent_conflicting_merges_only_one_succeeds(self):
        self.ws()
        self.sub("A", [delete(45000, 120000)])
        self.sub("B", [delete(45000, 120000)])
        self.approve("A")
        self.approve("B")
        results = []

        def worker(pid):
            try:
                self.m.merge_proposal("ws1", pid)
                results.append((pid, "ok"))
            except MergeConflictError:
                results.append((pid, "conflict"))

        threads = [threading.Thread(target=worker, args=(pid,)) for pid in ("A", "B")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(status for _, status in results), ["conflict", "ok"])
        self.assertEqual(self.m.get_workspace("ws1")["current_version_no"], 2)

    def test_concurrent_non_conflicting_merges_both_land(self):
        self.ws()
        self.sub("A", [delete(0, 45000)])
        self.sub("B", [delete(190000, 280000)])
        self.approve("A")
        self.approve("B")
        results = []

        def worker(pid):
            try:
                self.m.merge_proposal("ws1", pid)
                results.append(pid)
            except Exception as exc:  # pragma: no cover - debug aid
                results.append(type(exc).__name__)

        threads = [threading.Thread(target=worker, args=(pid,)) for pid in ("A", "B")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["A", "B"])
        draft = self.current()
        self.assertEqual(draft["version_no"], 3)
        self.assertEqual(draft["duration_ms"], 145000)

    # ---- delivery ----

    def test_delivery_creates_version_orderable_by_existing_api(self):
        from radio_rights.service import RadioService
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="第二轮替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室；出演：何听。")])
        self.approve("P1")
        self.m.merge_proposal("ws1", "P1")
        self.assertTrue(self.plan()["deliverable"])
        result = self.m.deliver("ws1", {"expected_draft": 2, "territory": "CN",
                                        "rights_deadline": DEADLINE})
        version_id = result["delivery"]["version_id"]
        self.assertTrue(version_id.startswith("ver-"))
        service = RadioService(self.db)
        order = service.create_order({
            "id": "ORD-MERGE-001", "show_id": SHOW, "version_id": version_id,
            "territory": "CN", "buyer_name": "合稿试单",
            "committed_expires_at": DEADLINE, "price_cents": 8800})
        self.assertEqual(order["version_id"], version_id)

    def test_stale_expected_draft_rejected(self):
        self.ws()
        self.sub("P1", [delete(0, 45000)])
        self.approve("P1")
        self.m.merge_proposal("ws1", "P1")
        with self.assertRaises(MergeStaleDraftError) as ctx:
            self.plan(draft=1)
        self.assertEqual(ctx.exception.details["current_version_no"], 2)

    def test_delivery_blocked_when_material_signoff_missing(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室")])
        self.approve("P1", "rev-a")
        self.m.merge_proposal("ws1", "P1")
        self.assertTrue(self.plan()["deliverable"])
        self.withdraw("P1", "rev-a")
        status = self.m.get_delivery_status("ws1")
        self.assertFalse(status["deliverable"])
        self.assertEqual([m["proposal_id"] for m in status["missing_signoffs"]], ["P1"])
        with self.assertRaises(MergeDeliveryBlockedError):
            self.plan()

    def test_signoff_held_by_another_reviewer_after_withdrawal(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室")])
        self.approve("P1", "rev-a")
        self.approve("P1", "rev-b")
        self.m.merge_proposal("ws1", "P1")
        self.withdraw("P1", "rev-a")
        # rev-b still signs off, so delivery stays possible.
        self.assertTrue(self.plan()["deliverable"])

    def test_superseded_material_needs_no_signoff(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-star-wind", 0, 30000,
                                attribution="星声素材；署名：星声团队")])
        self.approve("P1", "rev-a")
        self.m.merge_proposal("ws1", "P1")
        self.withdraw("P1", "rev-a")
        self.assertFalse(self.m.get_delivery_status("ws1")["deliverable"])
        # P2, based on draft 2, replaces exactly the material P1 introduced.
        self.sub("P2", [replace(120000, 150000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室")], base=2)
        self.approve("P2", "rev-b")
        self.m.merge_proposal("ws1", "P2")
        status = self.m.get_delivery_status("ws1")
        self.assertTrue(status["deliverable"])
        self.assertEqual([s["proposal_id"] for s in status["signoffs"]], ["P2"])
        self.assertFalse([p for p in status["provenance"] if "P1" in p["origin_proposal_ids"]])

    def test_delivery_provenance_and_moved_material_uses_original_signoff(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室")])
        self.approve("P1", "rev-a")
        self.m.merge_proposal("ws1", "P1")
        # P2 deletes the opener: P1's material moves but is still present.
        self.sub("P2", [delete(0, 45000)], base=2)
        self.approve("P2", "rev-b")
        self.m.merge_proposal("ws1", "P2")
        status = self.m.get_delivery_status("ws1")
        self.assertTrue(status["deliverable"])
        self.assertEqual([s["proposal_id"] for s in status["signoffs"]], ["P1"])
        moved = [p for p in status["provenance"] if "P1" in p["origin_proposal_ids"]][0]
        self.assertEqual(moved["timeline_start_ms"], 75000)
        self.withdraw("P1", "rev-a")
        self.assertFalse(self.m.get_delivery_status("ws1")["deliverable"])

    def test_delivery_checks_existing_compliance_rules(self):
        self.ws()
        # Replacing talk-r2 with a non-registered star clip removes the required
        # second round, so the existing compliance engine must reject delivery.
        self.sub("P1", [replace(120000, 190000, "clip-nc-star-wind", 0, 30000,
                                attribution="星声素材；署名：星声团队")])
        self.approve("P1", "rev-a")
        self.m.merge_proposal("ws1", "P1")
        with self.assertRaises(MergeComplianceError) as ctx:
            self.plan(deadline=DEADLINE, territory="CN")
        codes = {v["code"] for v in ctx.exception.report["violations"]}
        self.assertIn("REQUIRED_SCENE_INTERVAL_NOT_COVERED", codes)
        self.assertFalse(ctx.exception.report["ok"])

    def test_territory_in_compliance(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室")])
        self.approve("P1", "rev-a")
        self.m.merge_proposal("ws1", "P1")
        # JP has its own original license and cannot use the CN replacement.
        with self.assertRaises(MergeComplianceError):
            self.plan(territory="JP")

    def test_repeated_delivery_keeps_frozen_versions(self):
        self.ws()
        self.sub("P1", [replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
                                attribution="替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室")])
        self.approve("P1", "rev-a")
        self.m.merge_proposal("ws1", "P1")
        first = self.m.deliver("ws1", {"expected_draft": 2, "territory": "CN",
                                       "rights_deadline": DEADLINE})
        second = self.m.deliver("ws1", {"expected_draft": 2, "territory": "CN",
                                        "rights_deadline": DEADLINE})
        self.assertEqual(first["delivery"]["delivery_no"], 1)
        self.assertEqual(second["delivery"]["delivery_no"], 2)
        self.assertNotEqual(first["delivery"]["version_id"], second["delivery"]["version_id"])
        deliveries = self.m.list_deliveries("ws1")
        self.assertEqual([d["delivery_no"] for d in deliveries], [1, 2])
        # Earlier delivered version is untouched by later deliveries/merges.
        v1 = self.m.get_draft("ws1", 2)
        self.assertEqual(v1["version_no"], 2)

    def test_delivery_requires_expected_draft_and_deadline(self):
        self.ws()
        with self.assertRaises(ValidationError):
            self.plan(draft="")
        with self.assertRaises(ValidationError):
            self.m.plan_delivery("ws1", {"expected_draft": 1, "territory": "CN"})


if __name__ == "__main__":
    unittest.main()
