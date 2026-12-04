"""销售分账与按期关账的可复跑测试。

运行：
    python3 -m unittest tests.test_settlement -v
    python3 -m unittest discover -s tests -v
"""
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from radio_rights.errors import ApiError
from radio_rights.seed import seed_database
from radio_rights.service import RadioService
from radio_rights.settlement import allocate_shares
from radio_rights.util import now_ms

DAY = 24 * 60 * 60 * 1000


def iso_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


class AllocateSharesUnitTests(unittest.TestCase):
    """整数分拆分：先向下取整，余分按小数余数从大到小，余数相同按团队编号字典序。"""

    def test_floor_then_largest_remainder(self):
        self.assertEqual({"a": 33, "b": 33, "c": 34},
                         allocate_shares(100, {"b": 3333, "a": 3333, "c": 3334}))

    def test_remainder_tie_broken_by_team_id_lexicographic(self):
        self.assertEqual({"a": 51, "b": 50}, allocate_shares(101, {"b": 5000, "a": 5000}))

    def test_zero_net_and_empty_shares(self):
        self.assertEqual({"t": 0}, allocate_shares(0, {"t": 10000}))
        self.assertEqual({}, allocate_shares(100, {}))
        self.assertEqual({"t": 200}, allocate_shares(200, {"t": 10000}))


class SettlementServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "settlement-test.db"
        seed_database(self.db, reset=True)
        self.service = RadioService(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ---------- helpers ----------

    def create_ruling_order(self, order_id: str, *, version_id: str = "ver-ruling-repl",
                            price: int = 6000, days: int = 45) -> dict:
        return self.service.create_order({
            "id": order_id, "show_id": "show-ruling-case", "version_id": version_id,
            "territory": "CN", "buyer_name": f"buyer-{order_id}",
            "committed_expires_at": iso_days(days), "price_cents": price, "currency": "CNY",
        })

    def register_ruling_agreement(self, items, agreement_id=None,
                                  effective_from=None, effective_to=None) -> dict:
        payload = {
            "effective_from": effective_from if effective_from is not None else now_ms() - 2 * DAY,
            "effective_to": effective_to if effective_to is not None else now_ms() + 180 * DAY,
            "items": items,
        }
        if agreement_id:
            payload["id"] = agreement_id
        return self.service.register_share_agreement("show-ruling-case", payload)

    def close(self, cutoff_ms=None):
        if cutoff_ms is None:
            time.sleep(0.01)  # 保证事实严格早于截止（等于截止的事实留给后一期）
            cutoff_ms = now_ms()
        return self.service.close_settlement({"cutoff": cutoff_ms})

    @staticmethod
    def order_section(bill: dict, order_id: str):
        for section in bill["orders"]:
            if section["order_id"] == order_id:
                return section
        return None

    @staticmethod
    def lines_by_team(section: dict) -> dict:
        return {line["team_id"]: line for line in section["lines"]}

    @staticmethod
    def amounts(entries) -> dict:
        return {(e["team_id"], e["currency"]): e["amount_cents"] for e in entries}

    # ---------- 协议登记 ----------

    def test_agreement_registration_validation(self):
        with self.assertRaises(ApiError) as ctx:  # 合计超过 10000 万分比
            self.register_ruling_agreement([
                {"license_id": "lic-ruling-cn", "basis_points": 6000},
                {"license_id": "lic-ruling-repl-cn", "basis_points": 5000}])
        self.assertEqual(400, ctx.exception.status)

        with self.assertRaises(ApiError) as ctx:  # 区间无效（终点必须晚于起点）
            self.register_ruling_agreement(
                [{"license_id": "lic-ruling-cn", "basis_points": 100}],
                effective_from=now_ms(), effective_to=now_ms() - 1)
        self.assertEqual(400, ctx.exception.status)

        with self.assertRaises(ApiError) as ctx:  # 许可不存在
            self.register_ruling_agreement([{"license_id": "lic-unknown", "basis_points": 100}])
        self.assertEqual(404, ctx.exception.status)

        with self.assertRaises(ApiError) as ctx:  # 剧目不存在
            self.service.register_share_agreement("show-missing", {
                "effective_from": 0, "effective_to": 1,
                "items": [{"license_id": "lic-ruling-cn", "basis_points": 1}]})
        self.assertEqual(404, ctx.exception.status)

        first = self.register_ruling_agreement(
            [{"license_id": "lic-ruling-cn", "basis_points": 3000}], "AGR-T-1")
        second = self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-T-2")
        self.assertEqual(1, first["version_no"])
        self.assertEqual(2, second["version_no"])
        self.assertLess(first["seq"], second["seq"])
        self.assertEqual(3000, first["total_basis_points"])
        self.assertEqual(7000, first["unallocated_basis_points"])
        listed = self.service.list_share_agreements("show-ruling-case")
        self.assertEqual(["AGR-T-1", "AGR-T-2"], [a["id"] for a in listed])
        self.assertEqual("AGR-T-2", self.service.get_share_agreement("AGR-T-2")["id"])

        with self.assertRaises(ApiError) as ctx:  # 协议 id 冲突
            self.register_ruling_agreement(
                [{"license_id": "lic-ruling-cn", "basis_points": 1}], "AGR-T-1")
        self.assertEqual(409, ctx.exception.status)

    # ---------- 协议适用规则 ----------

    def test_interval_includes_start_excludes_end(self):
        order = self.create_ruling_order("ORD-BOUND")
        created = order["created_at_ms"]
        # 终点恰为成交时刻 → 不含终点，不适用
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-END-EXCL",
            effective_from=created - 1000, effective_to=created)
        bill1, _ = self.close()
        self.assertIsNone(self.order_section(bill1, "ORD-BOUND"))
        self.assertIn("ORD-BOUND", [p["order_id"] for p in bill1["pending_orders"]])

        # 起点恰为成交时刻 → 含起点，适用
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-START-INCL",
            effective_from=created, effective_to=created + 1000)
        bill2, _ = self.close()
        section = self.order_section(bill2, "ORD-BOUND")
        self.assertIsNotNone(section)
        self.assertEqual("AGR-START-INCL", section["agreement"]["id"])
        self.assertEqual([], bill2["pending_orders"])

    def test_last_registered_wins_and_correction_settles_difference(self):
        self.create_ruling_order("ORD-CORR", price=6000)
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-V1")
        bill1, _ = self.close()
        section1 = self.order_section(bill1, "ORD-CORR")
        self.assertEqual("AGR-V1", section1["agreement"]["id"])
        lines1 = self.lines_by_team(section1)
        self.assertEqual(1500, lines1["team-echo"]["entitlement_cents"])
        self.assertEqual(4500, lines1["team-lantern"]["entitlement_cents"])

        # 更正：同一适用区间后登记的协议为准，差额在下一期结清
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 5000}], "AGR-V2")
        bill2, _ = self.close()
        section2 = self.order_section(bill2, "ORD-CORR")
        self.assertEqual("AGR-V2", section2["agreement"]["id"])
        self.assertEqual(2, section2["agreement"]["version_no"])
        lines2 = self.lines_by_team(section2)
        self.assertEqual(3000, lines2["team-echo"]["entitlement_cents"])
        self.assertEqual(1500, lines2["team-echo"]["booked_before_cents"])
        self.assertEqual(1500, lines2["team-echo"]["delta_cents"])
        self.assertEqual(-1500, lines2["team-lantern"]["delta_cents"])
        pay2 = self.amounts(bill2["payment_list"])
        self.assertEqual(1500, pay2[("team-echo", "CNY")])
        carry2 = self.amounts(bill2["carry_forward"])
        self.assertEqual(-1500, carry2[("team-lantern", "CNY")])

        # 账单一经生成即冻结：第一张仍引用 AGR-V1，重启查询结果一致
        frozen = self.service.get_settlement_bill(bill1["id"])
        self.assertEqual(bill1, frozen)
        self.assertEqual("AGR-V1", self.order_section(frozen, "ORD-CORR")["agreement"]["id"])

    def test_same_registration_instant_later_accepted_wins(self):
        self.create_ruling_order("ORD-TIE", price=10000)
        fixed = now_ms()
        with mock.patch("radio_rights.settlement.now_ms", return_value=fixed):
            self.register_ruling_agreement(
                [{"license_id": "lic-ruling-repl-cn", "basis_points": 1000}], "AGR-TIE-1")
            self.register_ruling_agreement(
                [{"license_id": "lic-ruling-repl-cn", "basis_points": 4000}], "AGR-TIE-2")
        bill, _ = self.close()
        section = self.order_section(bill, "ORD-TIE")
        self.assertEqual("AGR-TIE-2", section["agreement"]["id"])
        lines = self.lines_by_team(section)
        self.assertEqual(4000, lines["team-echo"]["entitlement_cents"])

    # ---------- 分账计算 ----------

    def test_team_merge_and_production_remainder(self):
        # 直接成交于替录版：成交许可 core+finale（灯匣）与 echo-r2（回声）
        self.service.register_share_agreement("show-night-corridor", {
            "id": "AGR-NC-MERGE",
            "effective_from": now_ms() - DAY,
            "effective_to": now_ms() + 400 * DAY,
            "items": [
                {"license_id": "lic-nc-cn-core", "basis_points": 1200},
                {"license_id": "lic-nc-cn-finale", "basis_points": 800},
                {"license_id": "lic-nc-echo-cn-r2", "basis_points": 1500},
            ],
        })
        self.service.create_order({
            "id": "ORD-MERGE", "show_id": "show-night-corridor",
            "version_id": "ver-nc-replaced-r2", "territory": "CN",
            "buyer_name": "merge buyer", "committed_expires_at": iso_days(365),
            "price_cents": 10000, "currency": "CNY",
        })
        bill, _ = self.close()
        section = self.order_section(bill, "ORD-MERGE")
        deal = {lic["license_id"]: lic["basis_points"] for lic in section["deal_licenses"]}
        self.assertEqual({"lic-nc-cn-core": 1200, "lic-nc-cn-finale": 800,
                          "lic-nc-echo-cn-r2": 1500}, deal)
        lines = self.lines_by_team(section)
        # 同一权利团队先合并（1200+800），未分出的 6500 归制作团队（灯匣）
        self.assertEqual(8500, lines["team-lantern"]["basis_points"])
        self.assertEqual(8500, lines["team-lantern"]["entitlement_cents"])
        self.assertEqual(1500, lines["team-echo"]["basis_points"])
        self.assertEqual(1500, lines["team-echo"]["entitlement_cents"])

    def test_switch_and_revocation_do_not_resplit(self):
        self.register_ruling_agreement([
            {"license_id": "lic-ruling-cn", "basis_points": 3000},
            {"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-NORESPLIT")
        # 成交时用 lic-ruling-cn；之后换版到替录版不影响分账
        self.create_ruling_order("ORD-SWITCHED", version_id="ver-ruling-v1", price=6000)
        self.service.switch_version("ORD-SWITCHED", {"version_id": "ver-ruling-repl"})
        # 另一笔成交后许可被普通撤销，同样不重分
        self.create_ruling_order("ORD-REVOKED", version_id="ver-ruling-v1", price=6000)
        self.service.revoke_license("lic-ruling-cn", {
            "reason": "ordinary withdrawal", "immediate_stop_ruling": False})

        bill, _ = self.close()
        for order_id in ("ORD-SWITCHED", "ORD-REVOKED"):
            section = self.order_section(bill, order_id)
            self.assertEqual(["lic-ruling-cn"],
                             [lic["license_id"] for lic in section["deal_licenses"]])
            lines = self.lines_by_team(section)
            self.assertNotIn("team-echo", lines)
            self.assertEqual(10000, lines["team-lantern"]["basis_points"])
            self.assertEqual(6000, lines["team-lantern"]["entitlement_cents"])

    # ---------- 退款与净额 ----------

    def test_refund_processed_before_cutoff_reduces_net(self):
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-REF")
        order = self.create_ruling_order("ORD-REF", price=6000)
        stopped_at = order["committed_expires_at_ms"] - 30 * DAY  # 剩余 30/45 天
        stopped = self.service.stop_order("ORD-REF", {"stopped_at": stopped_at})
        self.assertEqual(4000, stopped["refund"]["amount_cents"])

        bill1, _ = self.close()
        section1 = self.order_section(bill1, "ORD-REF")
        self.assertEqual(6000, section1["net_cents"])  # 应退未支付暂不扣
        self.assertEqual([], section1["refunds"])

        self.service.process_refund("ORD-REF", {"reference": "REF-1"})
        bill2, _ = self.close()
        section2 = self.order_section(bill2, "ORD-REF")
        self.assertEqual(2000, section2["net_cents"])
        self.assertEqual(4000, section2["refunded_cents"])
        self.assertEqual("REF-1", section2["refunds"][0]["reference"])
        lines2 = self.lines_by_team(section2)
        self.assertEqual(500, lines2["team-echo"]["entitlement_cents"])
        self.assertEqual(-1000, lines2["team-echo"]["delta_cents"])   # 500 - 1500
        self.assertEqual(-3000, lines2["team-lantern"]["delta_cents"])  # 1500 - 4500
        self.assertEqual([], bill2["payment_list"])  # 只有负差额，不出付款清单
        carry2 = self.amounts(bill2["carry_forward"])
        self.assertEqual(-1000, carry2[("team-echo", "CNY")])
        self.assertEqual(-3000, carry2[("team-lantern", "CNY")])

    def test_carried_negative_offsets_later_positive(self):
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-OFF")
        order = self.create_ruling_order("ORD-OFF-1", price=6000)
        stopped_at = order["committed_expires_at_ms"] - 30 * DAY
        self.service.stop_order("ORD-OFF-1", {"stopped_at": stopped_at})
        self.close()  # 第一期：退款未处理，按全额入账
        self.service.process_refund("ORD-OFF-1", {"reference": "REF-OFF"})
        bill2, _ = self.close()  # 第二期：负差额结转
        self.assertEqual(-1000, self.amounts(bill2["carry_forward"])[("team-echo", "CNY")])

        self.create_ruling_order("ORD-OFF-2", price=9000)
        bill3, _ = self.close()  # 第三期：先抵扣结转负额，再列付款清单
        pay3 = self.amounts(bill3["payment_list"])
        self.assertEqual(2250 - 1000, pay3[("team-echo", "CNY")])
        self.assertEqual(6750 - 3000, pay3[("team-lantern", "CNY")])
        self.assertEqual([], bill3["carry_forward"])
        totals3 = {(t["team_id"], t["currency"]): t for t in bill3["totals"]}
        self.assertEqual(-1000, totals3[("team-echo", "CNY")]["carried_in_cents"])
        self.assertEqual(0, totals3[("team-echo", "CNY")]["carried_out_cents"])

    # ---------- 待结与补签 ----------

    def test_pending_orders_join_after_backsign(self):
        self.create_ruling_order("ORD-PENDING", price=6000)
        bill1, _ = self.close()
        self.assertEqual([], bill1["orders"])
        self.assertEqual([], bill1["payment_list"])
        pending = {p["order_id"]: p for p in bill1["pending_orders"]}
        self.assertIn("ORD-PENDING", pending)
        self.assertEqual("NO_APPLICABLE_AGREEMENT", pending["ORD-PENDING"]["reason"])

        # 补签：生效区间回溯覆盖成交时刻，下一期纳入并全额入账
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-BACKSIGN")
        bill2, _ = self.close()
        self.assertEqual([], bill2["pending_orders"])
        section = self.order_section(bill2, "ORD-PENDING")
        self.assertEqual("AGR-BACKSIGN", section["agreement"]["id"])
        lines = self.lines_by_team(section)
        self.assertEqual(0, lines["team-echo"]["booked_before_cents"])
        self.assertEqual(1500, lines["team-echo"]["delta_cents"])
        pay2 = self.amounts(bill2["payment_list"])
        self.assertEqual(1500, pay2[("team-echo", "CNY")])
        self.assertEqual(4500, pay2[("team-lantern", "CNY")])

    # ---------- 截止边界 ----------

    def test_facts_equal_to_cutoff_defer_to_next_bill(self):
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-EQ")
        order = self.create_ruling_order("ORD-EQ", price=6000)
        bill1, _ = self.close(cutoff_ms=order["created_at_ms"])  # 等于截止 → 留给后一期
        self.assertEqual([], bill1["orders"])
        self.assertEqual([], bill1["pending_orders"])
        bill2, _ = self.close()
        self.assertIsNotNone(self.order_section(bill2, "ORD-EQ"))

    def test_refund_processed_exactly_at_cutoff_defers(self):
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-REQ")
        order = self.create_ruling_order("ORD-REQ", price=6000)
        stopped_at = order["committed_expires_at_ms"] - 30 * DAY
        self.service.stop_order("ORD-REQ", {"stopped_at": stopped_at})
        processed = self.service.process_refund("ORD-REQ", {"reference": "REF-EQ"})
        event = [e for e in processed["events"] if e["event_type"] == "refund_processed"][0]
        bill1, _ = self.close(cutoff_ms=event["created_at_ms"])  # 等于截止 → 不扣
        self.assertEqual(6000, self.order_section(bill1, "ORD-REQ")["net_cents"])
        bill2, _ = self.close()
        self.assertEqual(2000, self.order_section(bill2, "ORD-REQ")["net_cents"])

    def test_cutoff_must_not_be_in_future_and_must_increase(self):
        with self.assertRaises(ApiError) as ctx:  # 截止不得晚于当前时间
            self.service.close_settlement({"cutoff": now_ms() + 60_000})
        self.assertEqual(400, ctx.exception.status)

        bill1, created1 = self.close()
        self.assertTrue(created1)
        replay, created_replay = self.service.close_settlement({"cutoff": bill1["cutoff_ms"]})
        self.assertFalse(created_replay)
        self.assertEqual(bill1, replay)  # 原截止重送返回同一张

        with self.assertRaises(ApiError) as ctx:  # 新账单截止须晚于上一张
            self.service.close_settlement({"cutoff": bill1["cutoff_ms"] - 1})
        self.assertEqual(409, ctx.exception.status)
        self.assertEqual(1, len(self.service.list_settlement_bills()))

    # ---------- 并发与持久化 ----------

    def test_concurrent_close_same_cutoff_pays_once(self):
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-CONC")
        self.create_ruling_order("ORD-CONC", price=6000)
        time.sleep(0.01)
        cutoff = now_ms()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: self.service.close_settlement({"cutoff": cutoff}), range(8)))
        self.assertEqual(1, len({bill["id"] for bill, _ in results}))
        self.assertEqual(1, sum(1 for _, created in results if created))
        bills = self.service.list_settlement_bills()
        self.assertEqual(1, len(bills))
        pay = self.amounts(bills[0]["payment_list"])
        self.assertEqual(1500, pay[("team-echo", "CNY")])  # 并发关账不重复出款

    def test_restart_keeps_bills_and_continues_settlement(self):
        self.register_ruling_agreement(
            [{"license_id": "lic-ruling-repl-cn", "basis_points": 2500}], "AGR-RST")
        self.create_ruling_order("ORD-RST", price=6000)
        bill1, _ = self.close()

        reopened = RadioService(self.db)  # 模拟重启：同一 SQLite 文件
        self.assertEqual(["BILL-0001"], [b["id"] for b in reopened.list_settlement_bills()])
        self.assertEqual(bill1, reopened.get_settlement_bill("BILL-0001"))

        reopened.create_order({
            "id": "ORD-RST-2", "show_id": "show-ruling-case", "version_id": "ver-ruling-repl",
            "territory": "CN", "buyer_name": "buyer-ORD-RST-2",
            "committed_expires_at": iso_days(45), "price_cents": 9000, "currency": "CNY"})
        time.sleep(0.01)
        bill2, created = reopened.close_settlement({"cutoff": now_ms()})
        self.assertTrue(created)
        self.assertEqual(2, bill2["seq"])
        self.assertEqual("BILL-0001", bill2["previous_bill"]["id"])
        section = self.order_section(bill2, "ORD-RST-2")
        self.assertEqual(2250, self.lines_by_team(section)["team-echo"]["delta_cents"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
