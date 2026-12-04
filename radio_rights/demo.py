"""Local end-to-end demo client for the radio-rights HTTP API.

Typical use via scripts/demo.sh starts and restarts the server automatically.
Against an already running server:

    python -m radio_rights.demo --base-url http://127.0.0.1:8000
    python -m radio_rights.demo --base-url http://127.0.0.1:8000 --verify-restart
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

EXPECTED_ORDER_IDS = [
    "ORD-CN-DEMO-001",
    "ORD-HK-DEMO-001",
    "ORD-JP-DEMO-001",
    "ORD-RULING-SW-001",
    "ORD-RULING-STOP-001",
]
ILLEGAL_VERSION_ID = "ver-demo-illegal-mix"


class DemoRunner:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.failures = 0
        self.passes = 0

    def check(self, condition: bool, label: str, detail: Any = None) -> bool:
        if condition:
            self.passes += 1
            print(f"  PASS  {label}")
            return True
        self.failures += 1
        print(f"  FAIL  {label}")
        if detail is not None:
            print(f"        {json.dumps(detail, ensure_ascii=False, indent=2)[:4000]}")
        return False

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return exc.code, payload
        except urllib.error.URLError as exc:
            raise RuntimeError(f"cannot reach {url}: {exc}") from exc

    def ok(self, method: str, path: str, body: dict[str, Any] | None = None, label: str = "") -> dict[str, Any]:
        status, payload = self.call(method, path, body)
        self.check(200 <= status < 300, f"{label or method + ' ' + path} -> {status}", payload)
        if not (200 <= status < 300):
            raise AssertionError(f"expected success for {path}, got {status}: {payload}")
        return payload

    def expect_status(self, expected: int, method: str, path: str,
                      body: dict[str, Any] | None = None, label: str = "") -> dict[str, Any]:
        status, payload = self.call(method, path, body)
        self.check(status == expected, f"{label or path} expected HTTP {expected}, got {status}", payload)
        return payload

    def wait_for_health(self, attempts: int = 40) -> None:
        for _ in range(attempts):
            try:
                status, payload = self.call("GET", "/api/health")
                if status == 200 and payload.get("ok"):
                    print(f"Server healthy: {payload}")
                    return
            except RuntimeError:
                pass
            time.sleep(0.25)
        raise RuntimeError("server did not become healthy")

    @staticmethod
    def iso_days(days: int) -> str:
        return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")

    @staticmethod
    def now_iso() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def split_cents(net_cents: int, shares_bp: dict[str, int]) -> dict[str, int]:
        """与服务端一致的整数分拆分（向下取整 + 最大余数 + 团队编号字典序）。"""
        floors = {t: (net_cents * bp) // 10000 for t, bp in shares_bp.items()}
        remainder = net_cents - sum(floors.values())
        ranked = sorted(shares_bp, key=lambda t: (-((net_cents * shares_bp[t]) % 10000), t))
        result = dict(floors)
        for team in ranked[:remainder]:
            result[team] += 1
        return result

    def run(self) -> int:
        print("\n=== 0. 服务与目录 ===")
        self.wait_for_health()
        catalog = self.ok("GET", "/api/catalog", label="读取本地目录")
        self.check(len(catalog.get("shows", [])) >= 2, "种子包含多个演出/区域数据",
                   {"shows": [s["id"] for s in catalog.get("shows", [])]})
        self.check(len(catalog.get("licenses", [])) >= 8, "种子包含多地域、多时间窗、名额许可")

        print("\n=== 1. 多个国家/地区先售订单（CN / HK / JP） ===")
        cn = self.ok("POST", "/api/orders", {
            "id": "ORD-CN-DEMO-001", "show_id": "show-night-corridor",
            "version_id": "ver-nc-original", "territory": "CN",
            "buyer_name": "华南有声平台", "committed_expires_at": self.iso_days(365),
            "price_cents": 12800, "currency": "CNY",
        }, "创建 CN 订单 ORD-CN-DEMO-001")
        print(f"        CN order current version={cn['current_version']['id']}, "
              f"held licenses={[s['license_id'] for s in cn['license_slots'] if s['state'] == 'held']}")

        hk = self.ok("POST", "/api/orders", {
            "id": "ORD-HK-DEMO-001", "show_id": "show-night-corridor",
            "version_id": "ver-nc-original", "territory": "HK",
            "buyer_name": "香江广播网", "committed_expires_at": self.iso_days(300),
            "price_cents": 9800, "currency": "HKD",
        }, "创建 HK 订单 ORD-HK-DEMO-001")
        print(f"        HK order current version={hk['current_version']['id']}")

        jp = self.ok("POST", "/api/orders", {
            "id": "ORD-JP-DEMO-001", "show_id": "show-night-corridor",
            "version_id": "ver-nc-jp-original", "territory": "JP",
            "buyer_name": "東京リスニング", "committed_expires_at": self.iso_days(365),
            "price_cents": 15000, "currency": "JPY",
        }, "创建 JP 订单 ORD-JP-DEMO-001")
        print(f"        JP order slots={[s['license_id'] for s in jp['license_slots'] if s['state'] == 'held']}")

        cap_fail = self.expect_status(409, "POST", "/api/orders", {
            "id": "ORD-TW-CAP-FAIL", "show_id": "show-night-corridor",
            "version_id": "ver-nc-original", "territory": "TW",
            "buyer_name": "台湾新收听平台", "committed_expires_at": self.iso_days(300),
            "price_cents": 8800, "currency": "TWD",
        }, "第三笔大中华区订单被许可上限拒绝")
        self.check(cap_fail.get("error", {}).get("code") == "LICENSE_CAPACITY_EXCEEDED",
                   "容量错误码为 LICENSE_CAPACITY_EXCEEDED", cap_fail)
        print(f"        容量冲突明细: {json.dumps(cap_fail.get('error',{}).get('details',{}).get('conflicts',[]), ensure_ascii=False)}")

        print("\n=== 2. 先售后换：CN 订单改用登记替录版，沿用旧名额并新增许可 ===")
        switched = self.ok("POST", "/api/orders/ORD-CN-DEMO-001/switch-version", {
            "version_id": "ver-nc-replaced-r2",
            "reason": "第二轮原版片段不可用，切换到正式登记替录；其他场次不变",
        }, "CN 订单切换到 ver-nc-replaced-r2")
        self.check(switched["version_id"] == "ver-nc-replaced-r2", "CN 当前收听版本已更新")
        last_event = switched["events"][-1]
        detail = last_event.get("detail", {})
        self.check(set(detail.get("retained_license_ids", [])) >= {"lic-nc-cn-core", "lic-nc-cn-finale"},
                   "仍使用的灯匣许可沿用同一订单原名额", detail)
        self.check("lic-nc-echo-cn-r2" in detail.get("reserved_license_ids", []),
                   "替录许可在同一事务中占用新名额", detail)
        held_cn = {s["license_id"] for s in switched["license_slots"] if s["state"] == "held"}
        self.check({"lic-nc-cn-core", "lic-nc-cn-finale", "lic-nc-echo-cn-r2"} <= held_cn,
                   "CN 订单持有三个许可名额", sorted(held_cn))

        print("\n=== 3. 换版竞争：HK 不能复用已被 CN 消耗的替录唯一空位 ===")
        hk_switch_fail = self.expect_status(409, "POST", "/api/orders/ORD-HK-DEMO-001/switch-version", {
            "version_id": "ver-nc-replaced-r2", "reason": "尝试同样切换到替录版",
        }, "HK 切换到同一替录版被容量事务拒绝")
        self.check(hk_switch_fail.get("error", {}).get("code") == "LICENSE_CAPACITY_EXCEEDED",
                   "拒绝原因是替录许可上限 1 已被 CN 订单持有", hk_switch_fail)
        hk_after = self.ok("GET", "/api/orders/ORD-HK-DEMO-001", label="查询 HK 订单仍保持旧版本")
        self.check(hk_after["version_id"] == "ver-nc-original", "失败换版不会改动 HK 当前版本/名额")

        new_echo_fail = self.expect_status(409, "POST", "/api/orders", {
            "id": "ORD-CN-NEW-COMPETE-FAIL", "show_id": "show-night-corridor",
            "version_id": "ver-nc-replaced-r2", "territory": "CN",
            "buyer_name": "试图插入的新订单", "committed_expires_at": self.iso_days(200),
            "price_cents": 9000,
        }, "新订单不能抢占已有订单持有名额")
        self.check(new_echo_fail.get("error", {}).get("code") == "LICENSE_CAPACITY_EXCEEDED",
                   "新订单在容量规划阶段失败并回滚", new_echo_fail)

        print("\n=== 4. 预览可解释的混剪禁播 ===")
        illegal_version = {
            "id": ILLEGAL_VERSION_ID,
            "show_id": "show-night-corridor",
            "title": "非法混剪样稿（US 地域 + 未授权叠层 + 缺第二轮）",
            "status": "published",
            "segments": [
                {"position": 1, "attribution": "开场署名：灯匣广播剧团；出演：林夏。",
                 "items": [{"clip_id": "clip-nc-open", "source_start_ms": 0, "source_end_ms": 45000}]},
                {"position": 2,
                 "attribution": "混剪叠段；灯匣广播剧团；出演林夏、周屿、叶岚。",
                 "items": [
                     {"clip_id": "clip-nc-talk-r1", "source_start_ms": 45000, "source_end_ms": 120000},
                     {"clip_id": "clip-nc-star-overlap", "source_start_ms": 0, "source_end_ms": 25000},
                 ]},
                {"position": 3, "attribution": "终局署名：灯匣广播剧团；出演沈述。",
                 "items": [{"clip_id": "clip-nc-finale", "source_start_ms": 190000, "source_end_ms": 280000}]},
            ],
        }
        preview_status, preview = self.call("POST", "/api/versions/preview", {
            **illegal_version, "territory": "US",
        })
        self.check(preview_status == 422 and preview.get("ok") is False,
                   "非法混剪预览返回 422 且 ok=false", preview)
        codes = {v.get("code") for v in preview.get("violations", [])}
        self.check("TERRITORY_NOT_LICENSED" in codes, "指出叠入的星声片段不覆盖 US 地域",
                   preview.get("violations"))
        self.check("REQUIRED_SCENE_INTERVAL_NOT_COVERED" in codes,
                   "指出缺少不可少的第二轮原始语料轮次", preview.get("required_coverage"))
        star_segment = preview["segments"][1]
        star_item = star_segment["items"][1]
        print("        未满足叠层片段解释:")
        for diag in star_item.get("diagnostics", []):
            print(f"          - [{diag.get('code')}] {diag.get('message')}")
        self.check(any(
            any(performer.get("performer_name") == "叶岚（新片段）" for performer in group.get("performers", []))
            and group.get("satisfied") is False
            for group in star_segment.get("overlapping_performers", [])),
            "同段叠在一处的叶岚出演被标记为未满足", star_segment["overlapping_performers"])

        saved_bad = self.ok("POST", "/api/versions", illegal_version, label="仍可保存被预览拒绝的草稿版本")
        self.check(saved_bad["id"] == ILLEGAL_VERSION_ID, "非法版本已持久化供复查")
        illegal_order = self.expect_status(422, "POST", "/api/orders", {
            "id": "ORD-ILLEGAL-001", "show_id": "show-night-corridor",
            "version_id": ILLEGAL_VERSION_ID, "territory": "US",
            "buyer_name": "不应成立的混剪订单", "committed_expires_at": self.iso_days(365),
            "price_cents": 100,
        }, "使用非法混剪版下单被最终拒绝")
        self.check(illegal_order.get("error", {}).get("code") == "RIGHTS_VIOLATION",
                   "订单接口返回 RIGHTS_VIOLATION 及分段报告", illegal_order)

        valid_version_body = self._stored_version_body("ver-nc-replaced-r2")
        valid_preview = self.ok("POST", "/api/versions/preview", {
            **valid_version_body,
            "territory": "CN", "committed_expires_at": self.iso_days(365),
        }, label="合规替录版 CN 预览通过")
        self.check(valid_preview.get("ok") is True, "合规换版覆盖全部必选轮次且权利满足",
                   valid_preview.get("violations"))

        print("\n=== 5. 附立即停止裁定的撤销：切换合规版 / 停止并记剩余退款 ===")
        self.ok("POST", "/api/orders", {
            "id": "ORD-RULING-SW-001", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-v1", "territory": "CN",
            "buyer_name": "裁定切换演示平台", "committed_expires_at": self.iso_days(45),
            "price_cents": 6000, "currency": "CNY",
        }, "创建裁定场景订单 A（将换版）")
        stop_order = self.ok("POST", "/api/orders", {
            "id": "ORD-RULING-STOP-001", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-v1", "territory": "CN",
            "buyer_name": "裁定退款演示平台", "committed_expires_at": self.iso_days(45),
            "price_cents": 6000, "currency": "CNY",
        }, "创建裁定场景订单 B（将停止退款）")

        revoke = self.ok("POST", "/api/licenses/lic-ruling-cn/revoke", {
            "reason": "法院就该片段作出立即停止传播的正式裁定",
            "immediate_stop_ruling": True,
            "ruling_reference": "RULING-CN-2026-12-001",
        }, "撤销 lic-ruling-cn 并登记立即停止裁定")
        affected = {a["order_id"]: a for a in revoke.get("affected_orders", [])}
        self.check({"ORD-RULING-SW-001", "ORD-RULING-STOP-001"} <= set(affected),
                   "撤销响应列出所有持有该许可名额的已售订单", revoke)
        self.check(all(a.get("current_version_compliant") is False for a in affected.values()),
                   "立即裁定后两笔订单当前版本均不再合规")

        revoked_preview = self.expect_status(422, "POST", "/api/versions/ver-ruling-v1/validate", {
            "territory": "CN", "committed_expires_at": self.iso_days(45),
        }, "撤销后旧版预览明确给出 LICENSE_REVOKED")
        self.check(any(v.get("code") == "LICENSE_REVOKED" for v in revoked_preview.get("violations", [])),
                   "旧版失败原因包含正式撤销/立即裁定", revoked_preview)

        ruling_switch = self.ok("POST", "/api/orders/ORD-RULING-SW-001/switch-version", {
            "version_id": "ver-ruling-repl",
            "reason": "按立即停止裁定，切换到仍符合 CN 购买地域与主场次覆盖的登记替录版",
        }, "裁定订单 A 切换到合规替录版")
        self.check(ruling_switch["version_id"] == "ver-ruling-repl", "A 已切换到合规版本")
        held_a = {s["license_id"] for s in ruling_switch["license_slots"] if s["state"] == "held"}
        self.check("lic-ruling-repl-cn" in held_a and "lic-ruling-cn" not in held_a,
                   "A 释放被撤销许可名额并占用替录许可", sorted(held_a))

        stopped = self.ok("POST", "/api/orders/ORD-RULING-STOP-001/stop", {
            "reason": "按立即停止裁定选择明确停止，并记录应退剩余天数",
        }, "裁定订单 B 明确停止")
        refund = stopped.get("refund", {})
        self.check(stopped["status"] == "stopped" and refund.get("status") == "due",
                   "订单状态 stopped，退款状态 due", stopped)
        self.check(isinstance(refund.get("remaining_days"), int) and refund["remaining_days"] > 0,
                   f"记录应退剩余天数：{refund.get('remaining_days')} 天 / 总 {refund.get('total_days')} 天",
                   refund)
        self.check(refund.get("amount_cents", 0) > 0,
                   f"按剩余天数计算应退金额：{refund.get('amount_cents')} 分", refund)
        held_b = {s["license_id"] for s in stopped["license_slots"] if s["state"] == "held"}
        self.check(not held_b, "停止后释放全部收听许可名额", sorted(held_b))

        processed = self.ok("POST", "/api/orders/ORD-RULING-STOP-001/refund/process", {
            "reference": "REF-DEMO-2026-12-001",
        }, "登记退款已处理")
        self.check(processed["refund"]["status"] == "processed", "退款状态变为 processed", processed["refund"])

        print("\n=== 6. 最终订单 / 收听版本 / 退款状态 ===")
        orders = self.ok("GET", "/api/orders", label="查询全部订单")
        for order in orders.get("orders", []):
            print(f"  {order['id']:<22} {order['territory']:<3} {order['status']:<8} "
                  f"v={order['version_id']:<24} refund={order['refund']['status']:<9} "
                  f"remaining={order['refund']['remaining_days']}d amount={order['refund']['amount_cents']}")

        print("\n=== 7. 销售分账：协议登记、按期关账付款清单、退款/补签结清差额 ===")
        time.sleep(0.02)
        cutoff1 = self.now_iso()
        bill1 = self.ok("POST", "/api/settlements/close", {"cutoff": cutoff1},
                        "无任何分账协议时首次关账")
        self.check(bill1["seq"] == 1 and bill1["payment_list"] == [],
                   "首期付款清单为空", bill1.get("payment_list"))
        self.check(len(bill1.get("pending_orders", [])) >= 5,
                   "缺适用协议的成交全部列为待结",
                   [p["order_id"] for p in bill1.get("pending_orders", [])])

        agr_ruling = self.ok("POST", "/api/shows/show-ruling-case/share-agreements", {
            "id": "AGR-RULING-001",
            "effective_from": self.iso_days(-2),
            "effective_to": self.iso_days(180),
            "note": "补签：生效区间回溯覆盖既有成交",
            "items": [
                {"license_id": "lic-ruling-cn", "basis_points": 3000},
                {"license_id": "lic-ruling-repl-cn", "basis_points": 2500},
            ],
        }, "登记裁定样剧分账协议（补签）")
        self.check(agr_ruling["total_basis_points"] == 5500
                   and agr_ruling["unallocated_basis_points"] == 4500,
                   "协议万分比合计 5500，未分出 4500 归制作团队", agr_ruling)

        self.ok("POST", "/api/shows/show-night-corridor/share-agreements", {
            "id": "AGR-NC-001",
            "effective_from": self.iso_days(-40),
            "effective_to": self.iso_days(400),
            "items": [
                {"license_id": "lic-nc-cn-core", "basis_points": 1200},
                {"license_id": "lic-nc-cn-finale", "basis_points": 800},
                {"license_id": "lic-nc-jp-all", "basis_points": 2000},
                {"license_id": "lic-nc-echo-cn-r2", "basis_points": 1500},
            ],
        }, "登记夜廊回声分账协议")

        too_much = self.expect_status(400, "POST",
                                      "/api/shows/show-ruling-case/share-agreements", {
                                          "effective_from": self.iso_days(-2),
                                          "effective_to": self.iso_days(180),
                                          "items": [
                                              {"license_id": "lic-ruling-cn", "basis_points": 7000},
                                              {"license_id": "lic-ruling-repl-cn", "basis_points": 4000},
                                          ],
                                      }, "万分比合计超过 10000 被拒绝")

        self.ok("POST", "/api/orders", {
            "id": "ORD-RULING-REPL-001", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-repl", "territory": "CN",
            "buyer_name": "分账演示平台", "committed_expires_at": self.iso_days(45),
            "price_cents": 6000, "currency": "CNY",
        }, "创建直接成交于替录版的订单（成交许可=回声替录许可）")

        time.sleep(0.02)
        cutoff2 = self.now_iso()
        bill2 = self.ok("POST", "/api/settlements/close", {"cutoff": cutoff2},
                        "协议补齐后第二次关账")
        self.check(bill2["seq"] == 2 and bill2["previous_bill"]["id"] == bill1["id"],
                   "账单连续编号并引用上一张", bill2.get("previous_bill"))
        self.check(bill2.get("pending_orders") == [], "补签后无待结订单")

        sections = {o["order_id"]: o for o in bill2["orders"]}
        repl = sections["ORD-RULING-REPL-001"]
        self.check(repl["agreement"]["id"] == "AGR-RULING-001"
                   and repl["agreement"]["version_no"] == 1,
                   "账单注明协议版本", repl["agreement"])
        self.check([lic["license_id"] for lic in repl["deal_licenses"]] == ["lic-ruling-repl-cn"],
                   "注明成交许可（下单时刻实际用到）", repl["deal_licenses"])
        repl_lines = {l["team_id"]: l for l in repl["lines"]}
        self.check(repl_lines["team-echo"]["basis_points"] == 2500
                   and repl_lines["team-echo"]["delta_cents"] == 1500,
                   "回声实验室按 2500 万分比得 1500 分", repl_lines.get("team-echo"))
        self.check(repl_lines["team-lantern"]["basis_points"] == 7500
                   and repl_lines["team-lantern"]["delta_cents"] == 4500,
                   "未分出比例归剧目制作团队（灯匣 7500 万分比）", repl_lines.get("team-lantern"))

        switched = sections["ORD-RULING-SW-001"]
        self.check([lic["license_id"] for lic in switched["deal_licenses"]] == ["lic-ruling-cn"],
                   "换版订单仍按成交时的 lic-ruling-cn 分账（换版不重分）",
                   switched["deal_licenses"])
        switched_lines = {l["team_id"]: l for l in switched["lines"]}
        self.check("team-echo" not in switched_lines
                   and switched_lines["team-lantern"]["delta_cents"] == 6000,
                   "换版订单全部归灯匣", switched_lines)

        stop_state = self.ok("GET", "/api/orders/ORD-RULING-STOP-001", label="查询已退款订单")
        stop_refund = stop_state["refund"]["amount_cents"]
        stopped_section = sections["ORD-RULING-STOP-001"]
        self.check(stopped_section["net_cents"] == 6000 - stop_refund
                   and stopped_section["refunded_cents"] == stop_refund,
                   "净额=订单金额−截止前已处理退款", stopped_section)
        self.check(len(stopped_section["refunds"]) == 1
                   and stopped_section["refunds"][0]["reference"] == "REF-DEMO-2026-12-001",
                   "注明参与计算的退款记录", stopped_section["refunds"])

        pay2 = {(p["team_id"], p["currency"]): p["amount_cents"] for p in bill2["payment_list"]}
        self.check(pay2.get(("team-lantern", "CNY")) == 12800 + 6000 + (6000 - stop_refund) + 4500,
                   "灯匣 CNY 应付汇总（含 CN 订单、裁定两单、替录单制作方份额）", pay2)
        self.check(pay2.get(("team-echo", "CNY")) == 1500, "回声 CNY 应付", pay2)
        self.check(pay2.get(("team-lantern", "HKD")) == 9800, "灯匣 HKD 应付（按币种分列）", pay2)
        self.check(pay2.get(("team-lantern", "JPY")) == 15000, "灯匣 JPY 应付", pay2)

        stopped_repl = self.ok("POST", "/api/orders/ORD-RULING-REPL-001/stop", {
            "reason": "分账演示：停止并付出退款",
        }, "停止替录订单（退款付出后结清差额）")
        repl_refund = stopped_repl["refund"]["amount_cents"]
        self.ok("POST", "/api/orders/ORD-RULING-REPL-001/refund/process", {
            "reference": "REF-DEMO-REPL-001",
        }, "登记退款已付出")
        time.sleep(0.02)
        bill3 = self.ok("POST", "/api/settlements/close", {"cutoff": self.now_iso()},
                        "退款付出后第三次关账")
        repl3 = {o["order_id"]: o for o in bill3["orders"]}["ORD-RULING-REPL-001"]
        net3 = 6000 - repl_refund
        exp3 = self.split_cents(net3, {"team-echo": 2500, "team-lantern": 7500})
        lines3 = {l["team_id"]: l for l in repl3["lines"]}
        self.check(lines3["team-echo"]["entitlement_cents"] == exp3["team-echo"]
                   and lines3["team-echo"]["delta_cents"] == exp3["team-echo"] - 1500,
                   "回声差额=新净额份额−此前累计已入账", lines3.get("team-echo"))
        self.check(bill3["payment_list"] == [], "仅负差额时不列付款清单", bill3["payment_list"])
        carry3 = {(c["team_id"], c["currency"]): c["amount_cents"] for c in bill3["carry_forward"]}
        self.check(carry3.get(("team-echo", "CNY")) == exp3["team-echo"] - 1500
                   and carry3.get(("team-lantern", "CNY")) == exp3["team-lantern"] - 4500,
                   "负额结转至后续账单", carry3)

        self.ok("POST", "/api/orders", {
            "id": "ORD-RULING-REPL-002", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-repl", "territory": "CN",
            "buyer_name": "分账演示平台二期", "committed_expires_at": self.iso_days(45),
            "price_cents": 9000, "currency": "CNY",
        }, "新成交产生正额（用于抵扣结转负额）")
        time.sleep(0.02)
        cutoff4 = self.now_iso()
        bill4 = self.ok("POST", "/api/settlements/close", {"cutoff": cutoff4},
                        "第四次关账：先抵扣此前未抵完的负额")
        exp4 = self.split_cents(9000, {"team-echo": 2500, "team-lantern": 7500})
        pay4 = {(p["team_id"], p["currency"]): p["amount_cents"] for p in bill4["payment_list"]}
        self.check(pay4.get(("team-echo", "CNY")) == exp4["team-echo"] + carry3[("team-echo", "CNY")],
                   "回声本期正额先抵扣结转负额再列付款清单", pay4)
        self.check(pay4.get(("team-lantern", "CNY"))
                   == exp4["team-lantern"] + carry3[("team-lantern", "CNY")],
                   "灯匣同理抵扣", pay4)
        self.check(bill4["carry_forward"] == [], "抵扣后无剩余负额", bill4["carry_forward"])

        status, replay = self.call("POST", "/api/settlements/close", {"cutoff": cutoff4})
        self.check(status == 200 and replay["id"] == bill4["id"],
                   "原截止重送返回同一张账单（HTTP 200 幂等）", {"status": status, "id": replay.get("id")})
        bills = self.ok("GET", "/api/settlements", label="查询全部账单")
        self.check(len(bills.get("bills", [])) == 4, "重送/并发不产生重复账单",
                   [b["id"] for b in bills.get("bills", [])])
        self.expect_status(400, "POST", "/api/settlements/close",
                           {"cutoff": self.iso_days(1)}, "截止晚于当前时间被拒绝")
        c1 = datetime.fromisoformat(cutoff1.replace("Z", "+00:00"))
        c2 = datetime.fromisoformat(cutoff2.replace("Z", "+00:00"))
        stale_cutoff = (c1 + (c2 - c1) / 2).isoformat().replace("+00:00", "Z")
        self.expect_status(409, "POST", "/api/settlements/close",
                           {"cutoff": stale_cutoff}, "不晚于上一张账单的截止被拒绝")
        bill2_frozen = self.ok("GET", f"/api/settlements/{bill2['id']}", label="原样查询历史账单")
        self.check(bill2_frozen == bill2, "账单一经生成即可原样查询（内容冻结）")

        state_path = Path("/tmp/radio_rights_demo_state.json")
        state_path.write_text(json.dumps({
            "base_url": self.base_url, "passes": self.passes, "failures": self.failures,
            "order_ids": EXPECTED_ORDER_IDS, "illegal_version_id": ILLEGAL_VERSION_ID,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nState written to {state_path}")
        print(f"\nDEMO SUMMARY: {self.passes} checks passed, {self.failures} failed")
        return 1 if self.failures else 0

    def _stored_version_body(self, version_id: str) -> dict[str, Any]:
        status, version = self.call("GET", f"/api/versions/{version_id}")
        if status != 200:
            raise RuntimeError(f"cannot load {version_id}: {version}")
        return version

    def verify_restart(self) -> int:
        print("=== Restart persistence verification ===")
        self.wait_for_health()
        checks = 0
        failures = 0

        def check(condition: bool, label: str, detail: Any = None) -> None:
            nonlocal checks, failures
            checks += 1
            if condition:
                print(f"  PASS  {label}")
            else:
                failures += 1
                print(f"  FAIL  {label}\n        {json.dumps(detail, ensure_ascii=False, indent=2)[:3000]}")

        expected_versions = {
            "ORD-CN-DEMO-001": "ver-nc-replaced-r2",
            "ORD-HK-DEMO-001": "ver-nc-original",
            "ORD-JP-DEMO-001": "ver-nc-jp-original",
            "ORD-RULING-SW-001": "ver-ruling-repl",
            "ORD-RULING-STOP-001": "ver-ruling-v1",
        }
        for oid, version_id in expected_versions.items():
            status, order = self.call("GET", f"/api/orders/{oid}")
            check(status == 200, f"重启后可查询最终订单 {oid}", order)
            check(order.get("version_id") == version_id,
                  f"{oid} 的最终收听版本仍为 {version_id}", order.get("version_id"))
            check(bool(order.get("current_version", {}).get("segments")),
                  f"{oid} 可返回完整收听版本片段/署名")
            if oid == "ORD-RULING-STOP-001":
                refund = order.get("refund", {})
                check(order.get("status") == "stopped", "停止状态持久化")
                check(refund.get("status") == "processed", "退款状态 processed 持久化", refund)
                check(refund.get("remaining_days", 0) > 0 and refund.get("amount_cents", 0) > 0,
                      "应退剩余天数和金额持久化", refund)
                check(any(e.get("event_type") == "refund_processed" for e in order.get("events", [])),
                      "退款处理事件可查")
            else:
                check(order.get("status") == "active", f"{oid} 仍为 active")

        status, license_data = self.call("GET", "/api/licenses/lic-ruling-cn")
        check(status == 200 and license_data.get("status") == "revoked"
              and license_data.get("immediate_stop_ruling") is True,
              "撤销裁定状态重启后仍可查", license_data)
        status, illegal = self.call("GET", f"/api/versions/{ILLEGAL_VERSION_ID}")
        check(status == 200 and illegal.get("id") == ILLEGAL_VERSION_ID,
              "预览过的非法版本定义重启后仍可查", illegal)
        status, orders = self.call("GET", "/api/orders")
        check(status == 200 and len(orders.get("orders", [])) >= 5,
              "订单列表重启后完整", {"count": len(orders.get("orders", []))})

        status, bills = self.call("GET", "/api/settlements")
        check(status == 200 and [b["id"] for b in bills.get("bills", [])]
              == ["BILL-0001", "BILL-0002", "BILL-0003", "BILL-0004"],
              "重启后历史账单可查且连续", bills)
        status, bill2 = self.call("GET", "/api/settlements/BILL-0002")
        check(status == 200 and bill2.get("seq") == 2
              and any(p.get("team_id") == "team-echo" and p.get("amount_cents") == 1500
                      for p in bill2.get("payment_list", [])),
              "BILL-0002 付款清单重启后原样可查", bill2.get("payment_list"))
        status, bill3 = self.call("GET", "/api/settlements/BILL-0003")
        check(status == 200 and bill3.get("payment_list") == []
              and len(bill3.get("carry_forward", [])) == 2,
              "BILL-0003 负额结转原样可查", bill3.get("carry_forward"))
        status, agreements = self.call("GET", "/api/shows/show-ruling-case/share-agreements")
        check(status == 200 and len(agreements.get("agreements", [])) == 1,
              "分账协议重启后可查", agreements)

        time.sleep(0.02)
        cutoff5 = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        status, bill5 = self.call("POST", "/api/settlements/close", {"cutoff": cutoff5})
        check(status == 201 and bill5.get("seq") == 5
              and bill5.get("previous_bill", {}).get("id") == "BILL-0004",
              "重启后继续关账：BILL-0005 紧接上一张", bill5)
        status, replay = self.call("POST", "/api/settlements/close", {"cutoff": cutoff5})
        check(status == 200 and replay.get("id") == bill5.get("id"),
              "重启后原截止重送仍返回同一张", {"status": status})
        print(f"\nRESTART VERIFY: {checks - failures}/{checks} checks passed")
        return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run radio-rights API demo scenarios")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--verify-restart", action="store_true",
                        help="verify data after server/database restart")
    args = parser.parse_args()
    runner = DemoRunner(args.base_url)
    if args.verify_restart:
        return runner.verify_restart()
    try:
        return runner.run()
    except RuntimeError as exc:
        print(f"DEMO ABORTED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
