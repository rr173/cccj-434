"""发行交接领域服务测试（进程内模拟平台核心，确定性、可复跑）。

运行：
    python3 -m unittest tests.test_distribution -v
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radio_rights.distribution import (
    DistributionService, InProcessPlatformGateway)
from radio_rights.distribution_seed import (
    PLATFORM_CATALOG, PLAT_JIYU, PLAT_SHENGHUO, PLAT_YUNTING,
    SHOW_CANCEL, SHOW_HARBOR, SHOW_RULING_DIST,
    LIC_DR_OLD, LIC_DR_NEW, LIC_DH_FRAGILE_2, RULING_DIST_REF,
    VER_DC_NEW, VER_DR_NEW, VER_DH_FRAGILE, VER_DH_NEW,
    slot_key)
from radio_rights.errors import ApiError
from radio_rights.mock_platform import MockPlatformCore
from radio_rights.seed import seed_database
from radio_rights.service import RadioService


def iso_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


class DistributionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "distribution.db"
        seed_database(self.db, reset=True)
        self.core = MockPlatformCore(seed_world=True)
        self.gateway = InProcessPlatformGateway(self.core)
        self.svc = DistributionService(self.db, gateway=self.gateway)
        for plat in PLATFORM_CATALOG:
            self.svc.register_platform({"id": plat["id"], "name": plat["name"],
                                         "base_url": "inprocess://mock"})
        self.radio = RadioService(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def submit(self, rid: str, show: str, territory: str, target: str,
               version: str, days: int = 365, **extra):
        body = {
            "id": rid, "show_id": show, "territory": territory,
            "target_platform_id": target, "version_id": version,
            "play_deadline_at": iso_days(days),
        }
        body.update(extra)
        return self.svc.submit_request(body)

    def pump(self, rid: str, steps: int = 10) -> dict:
        for _ in range(steps):
            self.core.run_due()
            result = self.svc.advance_request(rid)
            if result["status"] != "in_progress":
                return result
            time.sleep(0.005)
        return self.svc.get_request(rid)

    def pump_ruling(self, ruling_id: str, steps: int = 10) -> dict:
        for _ in range(steps):
            self.core.run_due()
            ruling = self.svc.advance_ruling(ruling_id)
            if ruling["status"] == "resolved":
                return ruling
            time.sleep(0.005)
        return self.svc.get_ruling(ruling_id)

    def playable_keys(self, show: str, territory: str) -> list[dict]:
        return self.core.aggregate(show, territory)["playable"]

    def revoke_ruling_license(self, license_id: str = LIC_DR_OLD,
                              ref: str = RULING_DIST_REF) -> dict:
        return self.radio.revoke_license(license_id, {
            "reason": "法院作出立即停止传播的正式裁定",
            "immediate_stop_ruling": True,
            "ruling_reference": ref,
        })


class SubmitAndIdempotencyTests(DistributionTestBase):
    def test_submit_handover_records_every_layer_license(self) -> None:
        req, created = self.submit("DIST-T-001", SHOW_HARBOR, "CN",
                                   PLAT_SHENGHUO, VER_DH_NEW, days=365)
        self.assertTrue(created)
        self.assertEqual("handover", req["kind"])
        self.assertEqual("in_progress", req["status"])
        self.assertEqual(PLAT_YUNTING, req["current_platform_id"])
        self.assertEqual(slot_key(SHOW_HARBOR, "CN"), req["current_listing_key"])
        # 每一层（两个分段）实际采用的许可都可查，且带许可快照。
        adopted = req["adopted_licenses"]
        self.assertEqual([1, 2], [a["segment_position"] for a in adopted])
        self.assertEqual(["lic-dh-new-1", "lic-dh-new-2"],
                         [a["license_id"] for a in adopted])
        second = adopted[1]["license"]
        self.assertIn("回声实验室", second["credit_text"])
        self.assertIn("CN", second["territories"])
        self.assertTrue(second["valid_to"] is not None)
        self.assertEqual(["lic-dh-old-1", "lic-dh-old-2"], req["current_license_ids"])
        self.assertTrue(req["compliance_report_summary"]["ok"])

    def test_same_id_same_params_replays_original(self) -> None:
        body = {
            "id": "DIST-IDEM-1", "show_id": SHOW_HARBOR, "territory": "CN",
            "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DH_NEW,
            "play_deadline_at": iso_days(365),
        }
        first, created1 = self.svc.submit_request(dict(body))
        second, created2 = self.svc.submit_request(dict(body))
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(first["events"]), len(second["events"]))

    def test_same_id_different_params_rejected(self) -> None:
        self.submit("DIST-REUSE-1", SHOW_HARBOR, "CN", PLAT_SHENGHUO, VER_DH_NEW)
        with self.assertRaises(ApiError) as ctx:
            self.submit("DIST-REUSE-1", SHOW_HARBOR, "CN", PLAT_JIYU, VER_DH_NEW)
        self.assertEqual(409, ctx.exception.status)
        self.assertEqual("REQUEST_ID_REUSED", ctx.exception.code)

    def test_one_active_request_per_show_region(self) -> None:
        self.submit("DIST-SLOT-1", SHOW_HARBOR, "CN", PLAT_SHENGHUO, VER_DH_NEW)
        with self.assertRaises(ApiError) as ctx:
            self.submit("DIST-SLOT-2", SHOW_HARBOR, "CN", PLAT_JIYU, VER_DH_FRAGILE)
        self.assertEqual(409, ctx.exception.status)
        self.assertEqual("ACTIVE_DISTRIBUTION_EXISTS", ctx.exception.code)

        # 不同地区互不阻塞。
        req_hk, _ = self.submit("DIST-SLOT-HK", SHOW_HARBOR, "HK",
                                 PLAT_SHENGHUO, VER_DH_NEW)
        self.assertEqual("handover", req_hk["kind"])

    def test_target_must_differ_from_current_platform(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.submit("DIST-SAME-1", SHOW_HARBOR, "CN", PLAT_YUNTING, VER_DH_NEW)
        self.assertEqual(409, ctx.exception.status)
        self.assertEqual("TARGET_SAME_AS_CURRENT", ctx.exception.code)

    def test_compliance_rules_are_enforced_at_submission(self) -> None:
        # US 地域不在新剪辑许可地域内 → 422 并带回报告。
        with self.assertRaises(ApiError) as ctx:
            self.submit("DIST-BAD-TERR", SHOW_HARBOR, "US",
                        PLAT_SHENGHUO, VER_DH_NEW)
        self.assertEqual(422, ctx.exception.status)
        self.assertEqual("RIGHTS_VIOLATION", ctx.exception.code)
        codes = {v.get("code") for v in ctx.exception.details["report"]["violations"]}
        self.assertIn("TERRITORY_NOT_LICENSED", codes)

        # 播放截止超出许可期限 → 422。
        with self.assertRaises(ApiError) as ctx2:
            self.submit("DIST-BAD-DEADLINE", SHOW_HARBOR, "CN",
                        PLAT_SHENGHUO, VER_DH_NEW, days=900)
        self.assertEqual(422, ctx2.exception.status)
        codes2 = {v.get("code") for v in ctx2.exception.details["report"]["violations"]}
        self.assertIn("LICENSE_EXPIRED_BEFORE_ORDER_END", codes2)

    def test_past_deadline_rejected(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.submit("DIST-PAST", SHOW_HARBOR, "CN", PLAT_SHENGHUO, VER_DH_NEW,
                        days=-1)
        self.assertEqual(400, ctx.exception.status)

    def test_distribution_does_not_consume_listening_slots(self) -> None:
        self.submit("DIST-NO-SLOT", SHOW_HARBOR, "CN", PLAT_SHENGHUO, VER_DH_NEW)
        slots = self.radio.conn().execute(
            "SELECT COUNT(*) AS n FROM order_license_slots").fetchone()["n"]
        self.assertEqual(0, slots)


class HandoverFlowTests(DistributionTestBase):
    def test_full_handover_faults_lost_receipt_delay_resend_and_restart(self) -> None:
        rid = "DIST-FLOW-1"
        self.submit(rid, SHOW_HARBOR, "CN", PLAT_SHENGHUO, VER_DH_NEW, days=300)
        key = slot_key(SHOW_HARBOR, "CN")

        # 故障 1：旧下架指令已在平台执行，但回执响应丢失。
        self.core.set_control(PLAT_YUNTING, {"next_command_fault": "drop_response"})
        r1 = self.svc.advance_request(rid)
        old_cmd = next(c for c in r1["commands"] if c["kind"] == "delist")
        self.assertEqual("in_flight", old_cmd["state"])
        self.assertIn("lost receipt", old_cmd["last_error"])
        # 合作方侧操作真实发生：旧平台实际不可播（服务回滚无法撤销）。
        yunting = self.core.get_state(PLAT_YUNTING, SHOW_HARBOR, "CN")
        self.assertFalse(yunting[0]["playable"])

        # 故障 2：目标上架回执延迟（平台延迟执行）。在恢复旧回执的同一轮推进中，
        # 旧下架被轮询确认后会立即交办目标上架，因此提前装好延迟故障。
        self.core.set_control(PLAT_SHENGHUO, {
            "next_command_fault": "delay_execution", "delay_ms": 80})
        r2 = self.svc.advance_request(rid)
        old_cmd = next(c for c in r2["commands"] if c["kind"] == "delist")
        self.assertEqual("confirmed", old_cmd["state"])
        list_cmd = next(c for c in r2["commands"] if c["kind"] == "list")
        self.assertEqual("awaiting_receipt", list_cmd["state"])
        self.core.run_due()  # 模拟延迟到期执行
        r4 = self.svc.advance_request(rid)
        list_cmd = next(c for c in r4["commands"] if c["kind"] == "list")
        self.assertEqual("receipted", list_cmd["state"])
        self.assertNotEqual("completed", r4["status"])

        # 平台独立提交“实际可播”，并演示同一回执重送（幂等）。
        self.core.set_playable(PLAT_SHENGHUO, key, True, "目标媒体管线确认开播")
        receipt = self.core.get_command(PLAT_SHENGHUO, list_cmd["command_id"])["receipt"]
        ingested1 = self.svc.ingest_receipt({"platform_id": PLAT_SHENGHUO, "receipt": receipt})
        ingested2 = self.svc.ingest_receipt({"platform_id": PLAT_SHENGHUO, "receipt": receipt})
        self.assertEqual(ingested1["command"]["state"], ingested2["command"]["state"])

        final = self.pump(rid)
        self.assertEqual("completed", final["status"])
        self.assertEqual("completed", final["phase"])
        # 独家：槽位上只有目标平台实际可播。
        playable = self.playable_keys(SHOW_HARBOR, "CN")
        self.assertEqual(1, len(playable))
        self.assertEqual(PLAT_SHENGHUO, playable[0]["platform_id"])
        self.assertEqual(VER_DH_NEW, playable[0]["version_id"])
        # 确认事实与待核实清单。
        stages = {(c["kind"], c["state"]) for c in final["commands"]}
        self.assertIn(("delist", "confirmed"), stages)
        self.assertIn(("list", "confirmed"), stages)
        self.assertEqual([], final["pending_verification"])
        self.assertTrue(final["exclusivity"]["ok"])

        # 服务“重启”：用同一数据库新建服务实例，状态与确认记录原样可查。
        restarted = DistributionService(self.db, gateway=InProcessPlatformGateway(self.core))
        after = restarted.get_request(rid)
        self.assertEqual("completed", after["status"])
        self.assertEqual(2, len(after["confirmations"]))
        self.assertTrue(any(e["event_type"] == "handover_completed" for e in after["events"]))

    def test_instruction_not_executed_platform_offline_then_recovers(self) -> None:
        rid = "DIST-OFFLINE-1"
        self.submit(rid, SHOW_HARBOR, "HK", PLAT_SHENGHUO, VER_DH_NEW)
        self.core.set_control(PLAT_YUNTING, {"online": False})
        r1 = self.svc.advance_request(rid)
        old = next(c for c in r1["commands"] if c["kind"] == "delist")
        self.assertEqual("in_flight", old["state"])
        self.assertTrue(old["last_error"])
        # 平台恢复联络后推进即可完成旧下架确认并交办目标上架。
        self.core.set_control(PLAT_YUNTING, {"online": True})
        final = self.pump(rid)
        # 目标上架已执行回执，但平台尚未独立提交可播 → 停在 target_list_pending。
        self.assertEqual("in_progress", final["status"])
        list_cmd = next(c for c in final["commands"] if c["kind"] == "list")
        self.assertEqual("receipted", list_cmd["state"])
        self.core.set_playable(PLAT_SHENGHUO, slot_key(SHOW_HARBOR, "HK"), True)
        final = self.pump(rid)
        self.assertEqual("completed", final["status"])
        hk_playable = self.playable_keys(SHOW_HARBOR, "HK")
        self.assertEqual([PLAT_SHENGHUO], [l["platform_id"] for l in hk_playable])


class CancelAndTerminationTests(DistributionTestBase):
    def test_ordinary_cancel_keeps_partner_live_but_never_marks_success(self) -> None:
        rid = "DIST-CANCEL-1"
        self.submit(rid, SHOW_CANCEL, "CN", PLAT_SHENGHUO, VER_DC_NEW, days=200)
        self.pump(rid, steps=3)  # 旧下架确认 + 目标上架回执
        before = self.svc.get_request(rid)
        list_cmd = next(c for c in before["commands"] if c["kind"] == "list")
        self.assertEqual("receipted", list_cmd["state"])

        cancelled = self.svc.cancel_request(rid, {"reason": "发行计划取消"})
        self.assertEqual("cancelled", cancelled["status"])
        with self.assertRaises(ApiError) as ctx:
            self.svc.cancel_request(rid)
        self.assertEqual(409, ctx.exception.status)

        # 合作方随后独立确认目标实际可播（合作方操作不被服务撤销）。
        self.core.set_playable(PLAT_SHENGHUO, slot_key(SHOW_CANCEL, "CN"), True)
        after = self.svc.advance_request(rid)
        self.assertEqual("cancelled", after["status"])
        self.assertFalse(any(e["event_type"] == "handover_completed" for e in after["events"]))
        list_cmd = next(c for c in after["commands"] if c["kind"] == "list")
        self.assertEqual("confirmed", list_cmd["state"])  # 指令仍被核对
        # 已确认的指令不再出现在待核实清单。
        self.assertFalse(any(p["command_id"] == list_cmd["command_id"]
                             for p in after["pending_verification"]))
        # 平台真实状态：目标在播、旧平台已下（流程此前已确认旧下架）。
        playable = self.playable_keys(SHOW_CANCEL, "CN")
        self.assertEqual([PLAT_SHENGHUO], [l["platform_id"] for l in playable])

    def test_target_license_invalid_before_delist_keeps_compliant_old(self) -> None:
        rid = "DIST-TERM-KEEP"
        self.submit(rid, SHOW_HARBOR, "HK", PLAT_SHENGHUO, VER_DH_FRAGILE)
        # 尚未推进任何指令；目标易失许可被普通撤销。
        self.radio.revoke_license(LIC_DH_FRAGILE_2, {
            "reason": "目标剪辑许可到期后被撤销", "immediate_stop_ruling": False})
        result = self.svc.advance_request(rid)
        self.assertEqual("terminated", result["status"])
        self.assertEqual("target_license_invalid", result["terminated_reason"])
        self.assertFalse(result["termination_detail"]["old_delist_ordered"])
        self.assertEqual([], result["commands"])
        # 合规旧版仍在旧平台可播，系统不自动下架/恢复。
        hk = self.core.get_state(PLAT_YUNTING, SHOW_HARBOR, "HK")
        self.assertTrue(hk[0]["playable"])

    def test_target_license_invalid_after_delist_ordered_continues_check(self) -> None:
        rid = "DIST-TERM-CHECK"
        self.submit(rid, SHOW_HARBOR, "TW", PLAT_SHENGHUO, VER_DH_FRAGILE)
        self.core.set_control(PLAT_JIYU, {"next_command_fault": "drop_response"})
        # 第一次推进交办旧下架且回执丢失。
        r1 = self.svc.advance_request(rid)
        old = next(c for c in r1["commands"] if c["kind"] == "delist")
        self.assertEqual("in_flight", old["state"])

        self.radio.revoke_license(LIC_DH_FRAGILE_2, {
            "reason": "目标许可失效", "immediate_stop_ruling": False})
        result = self.svc.advance_request(rid)
        self.assertEqual("terminated", result["status"])
        self.assertEqual("target_license_invalid", result["terminated_reason"])
        self.assertTrue(result["termination_detail"]["old_delist_ordered"])
        # 继续核对已交办下架，最终确认；绝不自动恢复旧版、也不上架目标。
        final = self.pump(rid, steps=6)
        old = next(c for c in final["commands"] if c["kind"] == "delist")
        self.assertEqual("confirmed", old["state"])
        self.assertFalse(any(c["kind"] == "list" for c in final["commands"]))
        self.assertEqual("terminated", final["status"])
        tw = self.core.get_state(PLAT_JIYU, SHOW_HARBOR, "TW")
        self.assertFalse(tw[0]["playable"])
        # 全局推进仍可扫描到在途指令并收敛（此处已全部确认）。
        summary = self.svc.advance_all()
        self.assertIn("requests", summary)
        self.assertIn("rulings", summary)

    def test_past_deadline_midflight_blocks_target_list(self) -> None:
        from radio_rights.util import now_ms
        clock = {"now": now_ms()}
        svc = DistributionService(self.db, gateway=self.gateway, clock=lambda: clock["now"])
        for plat in PLATFORM_CATALOG:
            svc.register_platform({"id": plat["id"], "name": plat["name"],
                                   "base_url": "inprocess://mock"})
        # 截止 = 时钟 + 5 秒；提交时刻校验通过。
        body = {"id": "DIST-CLOCK-1", "show_id": SHOW_HARBOR, "territory": "CN",
                "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DH_NEW,
                "play_deadline_ms": clock["now"] + 5_000}
        req, created = svc.submit_request(body)
        self.assertTrue(created)
        svc.advance_request("DIST-CLOCK-1")  # 旧下架交办并确认
        clock["now"] += 6_000
        result = svc.advance_request("DIST-CLOCK-1")
        self.assertEqual("terminated", result["status"])
        self.assertEqual("play_deadline_exceeded", result["terminated_reason"])
        self.assertFalse(any(c["kind"] == "list" for c in result["commands"]))


class RulingTests(DistributionTestBase):
    def _start_ruling_world(self) -> str:
        # R-CN 换台：只推进一次，旧版下架在同一轮内交办并确认；目标上架尚未交办。
        self.submit("DIST-DR-CN", SHOW_RULING_DIST, "CN", PLAT_SHENGHUO, VER_DR_NEW, days=150)
        self.svc.advance_request("DIST-DR-CN")
        cn = self.svc.get_request("DIST-DR-CN")
        self.assertEqual("old_delist_pending", cn["phase"])
        self.assertEqual("confirmed",
                         next(c for c in cn["commands"] if c["kind"] == "delist")["state"])
        self.assertFalse(any(c["kind"] == "list" for c in cn["commands"]))

        # R-TW 首次上线：交办使用被裁定许可的旧版上架，回执丢失（结果不明）。
        self.submit("DIST-DR-TW", SHOW_RULING_DIST, "TW", PLAT_JIYU,
                    "ver-dr-old", days=150)
        self.core.set_control(PLAT_JIYU, {"next_command_fault": "drop_response"})
        self.svc.advance_request("DIST-DR-TW")
        tw = self.svc.get_request("DIST-DR-TW")
        self.assertEqual("in_flight",
                         next(c for c in tw["commands"] if c["kind"] == "list")["state"])

        # 附立即停止裁定撤销 lic-dr-old → 发行侧建追踪案并推进一轮。
        revoke = self.revoke_ruling_license()
        ruling = self.svc.register_ruling_from_revocation(
            LIC_DR_OLD, {"ruling_reference": RULING_DIST_REF,
                         "reason": revoke["revocation"]["reason"]},
            revoke["license"])
        self.svc.advance_ruling(ruling["id"])
        return ruling["id"]

    def test_ruling_tracks_all_and_resolves_then_continue(self) -> None:
        rid = self._start_ruling_world()
        ruling = self.pump_ruling(rid, steps=8)
        self.assertEqual("resolved", ruling["status"])
        keys = {(t["platform_id"], t["listing_key"]): t["target_state"]
                for t in ruling["targets"]}
        # HK 在播版本 + TW 结果不明上架，两个目标都确认不可播。
        self.assertIn((PLAT_JIYU, slot_key(SHOW_RULING_DIST, "HK")), keys)
        self.assertIn((PLAT_JIYU, slot_key(SHOW_RULING_DIST, "TW")), keys)
        self.assertTrue(all(state == "confirmed_down" for state in keys.values()), keys)

        # 模拟平台实际状态：所有使用 lic-dr-old 的槽位均不可播。
        for territory in ("CN", "HK", "TW"):
            agg = self.core.aggregate(SHOW_RULING_DIST, territory)
            self.assertEqual([], agg["playable"], (territory, agg["listings"]))
            for listing in agg["listings"]:
                if LIC_DR_OLD in listing.get("license_ids", []):
                    self.assertFalse(listing["playable"])

        # 迟到的旧栅栏指令被模拟平台拒绝，不能重新上架。
        far_deadline = int(datetime.now(timezone.utc).timestamp() * 1000) + 180 * 86400000
        stale = self.core.post_command(PLAT_YUNTING, {
            "command_id": "CMD-LATE-RCN-OLD-LIST", "platform_id": PLAT_YUNTING,
            "kind": "list", "fence_seq": 0,
            "listing_key": slot_key(SHOW_RULING_DIST, "CN"),
            "show_id": SHOW_RULING_DIST, "territory": "CN", "version_id": "ver-dr-old",
            "play_deadline_ms": far_deadline,
            "license_ids": [LIC_DR_OLD]})
        self.assertEqual("stale", stale["receipt"]["status"])
        self.assertFalse(self.core.get_state(PLAT_YUNTING, SHOW_RULING_DIST, "CN")[0]["playable"])

        # 服务端栅栏：为 TW 旧上架指令灌入一条更高下架栅栏之后的迟到“成功”回执，
        # 必须被标记忽略，裁定案与目标保持结案。
        tw_cmd = self.svc._get_command_by_command_id("CMD-DIST-DR-TW-LIST-A1")
        self.assertIsNotNone(tw_cmd)
        forged = {"receipt_id": "RCPT-LATE-FORGED", "command_id": tw_cmd["command_id"],
                  "platform_id": PLAT_JIYU, "status": "executed",
                  "fence_seq": tw_cmd["fence_seq"], "at_ms": int(time.time() * 1000),
                  "listing": {"playable": True}}
        ingested = self.svc.ingest_receipt({"receipt": forged})
        self.assertEqual("superseded", ingested["command"]["state"])
        self.assertTrue(ingested["command"]["stale_ignored"])
        ruling_after = self.svc.get_ruling(rid)
        self.assertEqual("resolved", ruling_after["status"])

        # 旧版按裁定下架后，仍符合许可（lic-dr-new）的 R-CN 目标继续交接至完成。
        final = self.pump("DIST-DR-CN", steps=6)
        list_cmd = next(c for c in final["commands"] if c["kind"] == "list")
        self.assertEqual("receipted", list_cmd["state"])
        self.core.set_playable(PLAT_SHENGHUO, slot_key(SHOW_RULING_DIST, "CN"), True)
        final = self.pump("DIST-DR-CN", steps=6)
        self.assertEqual("completed", final["status"], final.get("terminated_reason"))
        playable = self.playable_keys(SHOW_RULING_DIST, "CN")
        self.assertEqual([(PLAT_SHENGHUO, VER_DR_NEW)],
                         [(l["platform_id"], l["version_id"]) for l in playable])
        # lic-dr-new 未被裁定撤销。
        self.assertEqual("active", self.radio.get_license(LIC_DR_NEW)["status"])

    def test_ruling_endpoint_requires_revoked_ruling_license(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.svc.register_ruling({"license_id": LIC_DR_NEW})
        self.assertEqual(400, ctx.exception.status)


class ConcurrencyTests(DistributionTestBase):
    def test_concurrent_submissions_same_slot_one_wins(self) -> None:
        # CN 槽位有 yunting 种子在播；所有并发请求都换台到同一目标，
        # 槽位部分唯一索引 + BEGIN IMMEDIATE 保证只受理一项。
        bodies = [
            {"id": f"DIST-CONC-{i}", "show_id": SHOW_HARBOR, "territory": "CN",
             "target_platform_id": PLAT_SHENGHUO,
             "version_id": VER_DH_NEW, "play_deadline_at": iso_days(300)}
            for i in range(4)
        ]
        def submit(body):
            try:
                _, created = self.svc.submit_request(body)
                return ("ok", body["id"], created)
            except ApiError as exc:
                return ("error", exc.code)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, bodies))
        successes = [r for r in results if r[0] == "ok"]
        conflicts = [r for r in results if r == ("error", "ACTIVE_DISTRIBUTION_EXISTS")]
        self.assertEqual(1, len(successes), results)
        self.assertEqual(3, len(conflicts), results)


if __name__ == "__main__":
    unittest.main(verbosity=2)
