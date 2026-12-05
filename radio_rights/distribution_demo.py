"""发行交接本地端到端演示客户端（配合 scripts/distribution_demo.sh）。

两个阶段由 shell 脚本在中间重启发行后端：

    phase1：注册模拟平台、提交换台、幂等/编号复用/槽位互斥/同平台拒绝、
            注入“旧下架已执行但回执丢失”，写出检查点；
    phase2：后端以同一 SQLite 重启后继续推进——离线指令未执行→恢复重发、
            回执延迟/重送、平台独立提交可播、交接完成；随后演示
            立即停止裁定追踪（多平台在播版本 + 不明上架 + 迟到旧回执栅栏 +
            裁定后合规目标继续）、目标许可失效两种终止策略、普通撤销与
            迟到成功回执防护。

也可以在已启动的一对服务上直接运行：
    python -m radio_rights.mock_platform --port 8101 --seed-world &
    python -m radio_rights.server --port 8100 --db data/distribution.db --reset &
    python -m radio_rights.distribution_demo --base-url http://127.0.0.1:8100 \
        --mock-url http://127.0.0.1:8101 --phase all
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

from .distribution_seed import (
    PLATFORM_CATALOG, PLAT_JIYU, PLAT_SHENGHUO, PLAT_YUNTING,
    SHOW_CANCEL, SHOW_HARBOR, SHOW_RULING_DIST, LIC_DR_OLD,
    LIC_DH_FRAGILE_2, LIC_DH_FRAGILE_A, RULING_DIST_REF,
    VER_DC_NEW, VER_DR_NEW, VER_DH_FRAGILE, VER_DH_FRAGILE_A, VER_DH_NEW,
    slot_key)

CHECKPOINT_PATH = Path("/tmp/dist-demo-checkpoint.json")
STATE_PATH = Path("/tmp/dist-demo-state.json")


def iso_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


class Reporter:
    def __init__(self) -> None:
        self.passes = 0
        self.failures = 0

    def check(self, condition: bool, label: str, detail: Any = None) -> bool:
        if condition:
            self.passes += 1
            print(f"  PASS  {label}")
            return True
        self.failures += 1
        print(f"  FAIL  {label}")
        if detail is not None:
            print("        " + json.dumps(detail, ensure_ascii=False, indent=2)[:3000])
        return False

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")


class Client:
    def __init__(self, base_url: str, reporter: Reporter, timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self.r = reporter
        self.timeout = timeout

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except urllib.error.URLError as exc:
            raise RuntimeError(f"cannot reach {url}: {exc}") from exc

    def ok(self, method: str, path: str, body: dict | None = None, label: str = "") -> dict:
        status, payload = self.call(method, path, body)
        self.r.check(200 <= status < 300, f"{label or method + ' ' + path} -> {status}", payload)
        if not (200 <= status < 300):
            raise AssertionError(f"expected success {path}, got {status}: {payload}")
        return payload

    def expect(self, expected: int, method: str, path: str, body: dict | None = None,
               label: str = "") -> dict:
        status, payload = self.call(method, path, body)
        self.r.check(status == expected, f"{label or path} 期望 HTTP {expected}，实际 {status}", payload)
        return payload

    def wait_health(self, attempts: int = 60) -> None:
        for _ in range(attempts):
            try:
                status, payload = self.call("GET", "/api/health")
                if status == 200 and payload.get("ok"):
                    return
            except RuntimeError:
                pass
            time.sleep(0.25)
        raise RuntimeError(f"backend {self.base_url} not healthy")

    def get_request(self, rid: str) -> dict:
        return self.ok("GET", f"/api/distribution/requests/{rid}", label=f"查询请求 {rid}")

    def advance_request(self, rid: str) -> dict:
        return self.ok("POST", f"/api/distribution/requests/{rid}/advance", {},
                       label=f"推进请求 {rid}")

    def wait_request(self, rid: str, predicate, attempts: int = 60, interval: float = 0.15) -> dict:
        last = None
        for _ in range(attempts):
            self.advance_request(rid)
            detail = self.get_request(rid)
            last = detail
            if predicate(detail):
                return detail
            time.sleep(interval)
        raise AssertionError(f"request {rid} did not reach condition; last={json.dumps(last, ensure_ascii=False)[:2000]}")

    def wait_ruling(self, ruling_id: str, attempts: int = 60) -> dict:
        last = None
        for _ in range(attempts):
            self.ok("POST", f"/api/distribution/rulings/{ruling_id}/advance", {},
                    label=f"推进裁定 {ruling_id}")
            _, payload = self.call("GET", f"/api/distribution/rulings/{ruling_id}")
            last = payload
            if payload.get("status") == "resolved":
                return payload
            time.sleep(0.15)
        raise AssertionError(f"ruling {ruling_id} not resolved; last={json.dumps(last, ensure_ascii=False)[:2000]}")


class MockClient(Client):
    def __init__(self, base_url: str, reporter: Reporter):
        super().__init__(base_url, reporter)

    def control(self, body: dict, label: str = "模拟平台故障控制") -> dict:
        return self.ok("POST", "/mock/control", body, label)

    def aggregate(self, show: str, territory: str) -> dict:
        return self.ok("GET", f"/mock/aggregate?show_id={show}&territory={territory}",
                       label=f"模拟平台实际状态 {show}/{territory}")

    def set_playable(self, pid: str, key: str, playable: bool, note: str = "") -> dict:
        return self.ok("POST", f"/mock/platforms/{pid}/listings/playable",
                       {"listing_key": key, "playable": playable, "note": note},
                       label=f"平台独立提交可播状态 {pid}/{key}={playable}")

    def command_receipt(self, pid: str, command_id: str) -> dict:
        return self.ok("GET", f"/mock/platforms/{pid}/commands/{command_id}",
                       label=f"轮询平台指令回执 {command_id}")


def register_platforms(api: Client, mock: MockClient) -> None:
    mock.ok("GET", "/mock/health", label="模拟平台健康")
    for plat in PLATFORM_CATALOG:
        api.ok("POST", "/api/distribution/platforms",
               {"id": plat["id"], "name": plat["name"], "base_url": mock.base_url,
                "note": plat["note"]},
               label=f"登记模拟平台 {plat['id']} → {mock.base_url}")
    status, payload = api.call("GET", "/api/distribution/platforms")
    api.r.check(status == 200 and all(p["live"]["reachable"] for p in payload["platforms"]),
                "后端可联络全部模拟平台并读到实际状态", payload)
    agg = mock.aggregate(SHOW_HARBOR, "CN")
    api.r.check(len(agg["playable"]) == 1
                and agg["playable"][0]["platform_id"] == PLAT_YUNTING
                and agg["playable"][0]["version_id"] == "ver-dh-old",
                "演示初始状态：雾港夜航 CN 仅云栖听书实际在播旧剪辑", agg["playable"])


def phase1(api: Client, mock: MockClient, r: Reporter) -> None:
    r.section("阶段 1（重启前）：受理换台、幂等与互斥、制造回执丢失")
    api.wait_health()
    register_platforms(api, mock)

    body = {
        "id": "DIST-DEMO-H-CN", "show_id": SHOW_HARBOR, "territory": "CN",
        "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DH_NEW,
        "play_deadline_at": iso_days(300),
        "reason": "发行团队把《雾港夜航》CN 独家从云栖听书换到声活 FM",
    }
    created = api.ok("POST", "/api/distribution/requests", body, "提交换台请求 DIST-DEMO-H-CN（201）")
    # POST 成功返回的是请求详情；状态码在 call 层已校验 2xx。
    r.check(created["kind"] == "handover" and created["current_platform_id"] == PLAT_YUNTING,
            "系统据平台实际状态判定为换台，当前平台=云栖听书",
            {"kind": created["kind"], "current": created["current_platform_id"]})
    r.check([a["license_id"] for a in created["adopted_licenses"]] == ["lic-dh-new-1", "lic-dh-new-2"],
            "两个剪辑分层实际采用的许可均已记录", created["adopted_license_ids"])
    for layer in created["adopted_licenses"]:
        lic = layer["license"]
        print(f"        第 {layer['segment_position']} 层 {layer['clip_id']} → "
              f"{layer['license_id']}（{lic['title']}；地域 {','.join(lic['territories'])}；"
              f"有效期至 {lic['valid_to']}；署名要求 {lic['credit_text']!r}）")

    replay_status, replay = api.call("POST", "/api/distribution/requests", dict(body))
    r.check(replay_status == 200 and replay["id"] == body["id"],
            "相同编号+相同参数重送返回原请求（HTTP 200 幂等）", {"status": replay_status})
    reused = api.expect(409, "POST", "/api/distribution/requests",
                         {**body, "target_platform_id": PLAT_JIYU},
                         "相同编号改作其他用途被拒绝")
    r.check(reused.get("error", {}).get("code") == "REQUEST_ID_REUSED",
            "错误码 REQUEST_ID_REUSED", reused)
    dup = api.expect(409, "POST", "/api/distribution/requests", {**body, "id": "DIST-DEMO-H-CN-2"},
                     "同剧目同地区第二项未结束请求被拒绝")
    r.check(dup.get("error", {}).get("code") == "ACTIVE_DISTRIBUTION_EXISTS",
            "错误码 ACTIVE_DISTRIBUTION_EXISTS", dup)
    same = api.expect(409, "POST", "/api/distribution/requests",
                      {**body, "id": "DIST-DEMO-SAME", "target_platform_id": PLAT_YUNTING},
                      "换台目标与当前平台相同被拒绝")
    r.check(same.get("error", {}).get("code") == "TARGET_SAME_AS_CURRENT",
            "错误码 TARGET_SAME_AS_CURRENT", same)

    r.section("阶段 1 故障注入：旧下架已执行但回执丢失")
    mock.control({"platform_id": PLAT_YUNTING, "next_command_fault": "drop_response"},
                 "对云栖听书下一条指令注入“回执响应丢失”")
    advanced = api.advance_request("DIST-DEMO-H-CN")
    old_cmd = next(c for c in advanced["commands"] if c["kind"] == "delist")
    r.check(old_cmd["state"] == "in_flight",
            "服务记录旧下架指令结果不明（in_flight），进入待核实", old_cmd)
    agg = mock.aggregate(SHOW_HARBOR, "CN")
    old_listing = next(l for l in agg["listings"] if l["platform_id"] == PLAT_YUNTING)
    r.check(old_listing["playable"] is False,
            "模拟平台实际状态：旧版已不可播——合作方操作不因服务事务/回执丢失而撤销",
            old_listing)
    r.check(any(p["command_id"] == old_cmd["command_id"] for p in advanced["pending_verification"]),
            "请求进度的仍待核实事项列出该指令", advanced["pending_verification"])

    CHECKPOINT_PATH.write_text(json.dumps({
        "phase": 1, "request_id": "DIST-DEMO-H-CN",
        "api_base": api.base_url, "mock_base": mock.base_url,
        "old_command_id": old_cmd["command_id"],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[checkpoint] 检查点已写入 {CHECKPOINT_PATH}；现在重启发行后端（同一 SQLite）……")


def phase2(api: Client, mock: MockClient, r: Reporter) -> None:
    r.section("阶段 2（重启后）：恢复丢失回执、离线重试、延迟/重送回执、完成独家交接")
    api.wait_health()
    cp = json.loads(CHECKPOINT_PATH.read_text(encoding="utf-8")) if CHECKPOINT_PATH.exists() else {}
    rid = cp.get("request_id", "DIST-DEMO-H-CN")
    detail = api.get_request(rid)
    r.check(detail["status"] == "in_progress"
            and any(c["kind"] == "delist" and c["state"] == "in_flight" for c in detail["commands"]),
            "重启后请求与“结果不明”的下架指令原样可查",
            {"status": detail["status"], "commands": [(c["kind"], c["state"]) for c in detail["commands"]]})

    # 先让目标平台联络中断：下一轮推进在确认旧下架后交办目标上架，指令未送达。
    mock.control({"platform_id": PLAT_SHENGHUO, "online": False},
                 "声活 FM 模拟平台联络中断（指令未执行）")
    advanced = api.advance_request(rid)
    old_cmd = next(c for c in advanced["commands"] if c["kind"] == "delist")
    target_cmd = next((c for c in advanced["commands"] if c["kind"] == "list"), None)
    r.check(old_cmd["state"] == "confirmed",
            "重启后轮询取回丢失的旧下架回执并与实际状态双确认", old_cmd)
    r.check(target_cmd is not None and target_cmd["state"] == "in_flight"
            and target_cmd["last_error"],
            "目标上架交办时平台离线：指令未执行，记录联络错误待重试", target_cmd)

    # 恢复联络，并对同一条指令的重发注入“延迟执行”回执。
    mock.control({"platform_id": PLAT_SHENGHUO, "online": True}, "声活 FM 恢复联络")
    mock.control({"platform_id": PLAT_SHENGHUO, "next_command_fault": "delay_execution",
                  "delay_ms": 400}, "对重发的上架指令注入回执延迟 400ms")
    detail = api.wait_request(
        rid,
        lambda d: any(c["kind"] == "list" and c["state"] in ("receipted", "confirmed")
                      for c in d["commands"]),
        attempts=40, interval=0.1)
    list_cmd = next(c for c in detail["commands"] if c["kind"] == "list")
    r.check(list_cmd["state"] in ("receipted", "confirmed"),
            "同一 command_id 幂等重发成功，延迟回执经轮询收敛", list_cmd)
    r.check(list_cmd["attempts"] >= 2, "指令尝试次数记录为重发", {"attempts": list_cmd["attempts"]})

    # 平台独立提交“实际可播”；随后重送同一回执两次，服务幂等处理。
    key = slot_key(SHOW_HARBOR, "CN")
    mock.set_playable(PLAT_SHENGHUO, key, True, "声活 FM 媒体管线确认《雾港夜航》新剪辑可播")
    receipt_resp = mock.command_receipt(PLAT_SHENGHUO, list_cmd["command_id"])
    receipt = receipt_resp["receipt"]
    for i in range(2):
        status, ingested = api.call("POST", "/api/distribution/receipts",
                                    {"platform_id": PLAT_SHENGHUO, "receipt": receipt})
        r.check(status == 200 and ingested["command"]["command_id"] == list_cmd["command_id"],
                f"第 {i + 1} 次重送同一回执被幂等接受", ingested.get("command", {}).get("state"))

    final = api.wait_request(rid, lambda d: d["status"] == "completed", attempts=40)
    r.check(final["status"] == "completed" and final["phase"] == "completed",
            "目标实际可播且旧平台确认下架后，交接完成",
            {"status": final["status"], "phase": final["phase"]})
    r.check(len(final["confirmations"]) == 2 and final["pending_verification"] == [],
            "两项上下架均有确认事实，无待核实事项",
            {"confirmations": [c["stage"] for c in final["confirmations"]],
             "pending": final["pending_verification"]})
    agg = mock.aggregate(SHOW_HARBOR, "CN")
    r.check(len(agg["playable"]) == 1
            and agg["playable"][0]["platform_id"] == PLAT_SHENGHUO
            and agg["playable"][0]["version_id"] == VER_DH_NEW,
            "模拟平台实际可播状态验证独家交接：CN 仅声活 FM 播放新剪辑", agg["playable"])

    run_ruling_scenario(api, mock, r)
    run_termination_and_cancel_scenarios(api, mock, r)

    r.section("全部发行请求 / 裁定追踪最终台账")
    _, reqs = api.call("GET", "/api/distribution/requests")
    for item in reqs.get("requests", []):
        print(f"  {item['id']:<24} {item['territory']:<3} {item['status']:<11} "
              f"{item['phase']:<28} target={item['target_platform_id']} open={item['open_command_count']}")
    _, rulings = api.call("GET", "/api/distribution/rulings")
    for ruling in rulings.get("rulings", []):
        print(f"  ruling {ruling['id']} license={ruling['license_id']} status={ruling['status']} "
              f"targets={[t['target_state'] for t in ruling['targets']]}")

    STATE_PATH.write_text(json.dumps({"passes": r.passes, "failures": r.failures,
                                      "requests": [x["id"] for x in reqs.get("requests", [])]},
                                     ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nDISTRIBUTION DEMO SUMMARY: {r.passes} checks passed, {r.failures} failed")


def run_ruling_scenario(api: Client, mock: MockClient, r: Reporter) -> None:
    r.section("阶段 2 场景 B：立即停止裁定——追踪在播版本与不明上架，裁定后继续交接")
    cn_body = {"id": "DIST-DEMO-DR-CN", "show_id": SHOW_RULING_DIST, "territory": "CN",
              "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DR_NEW,
              "play_deadline_at": iso_days(150),
              "reason": "潮声裁定剧 CN 换台到声活 FM（目标使用未被裁定的替录许可）"}
    api.ok("POST", "/api/distribution/requests", cn_body, "提交 R-CN 换台 DIST-DEMO-DR-CN")
    adv = api.advance_request("DIST-DEMO-DR-CN")
    r.check(next(c for c in adv["commands"] if c["kind"] == "delist")["state"] == "confirmed",
            "R-CN 旧版（云栖）下架先确认", adv["commands"])

    tw_body = {"id": "DIST-DEMO-DR-TW", "show_id": SHOW_RULING_DIST, "territory": "TW",
               "target_platform_id": PLAT_JIYU, "version_id": "ver-dr-old",
               "play_deadline_at": iso_days(150),
               "reason": "R-TW 首次上线使用将被裁定的旧版许可"}
    api.ok("POST", "/api/distribution/requests", tw_body, "提交 R-TW 首次上线 DIST-DEMO-DR-TW")
    mock.control({"platform_id": PLAT_JIYU, "next_command_fault": "drop_response"},
                 "对吉雨音频 R-TW 上架注入回执丢失")
    adv_tw = api.advance_request("DIST-DEMO-DR-TW")
    tw_list = next(c for c in adv_tw["commands"] if c["kind"] == "list")
    r.check(tw_list["state"] == "in_flight", "R-TW 上架已交办但结果不明，纳入裁定追踪", tw_list)

    # 裁定下架指令也注入一次回执丢失，证明追踪案能轮询收敛。
    mock.control({"platform_id": PLAT_JIYU, "next_command_fault": "drop_response"},
                 "对吉雨音频裁定下架指令注入回执丢失")
    revoke = api.ok("POST", f"/api/licenses/{LIC_DR_OLD}/revoke", {
        "reason": "法院就《潮声裁定》原版主段作出立即停止传播的正式裁定",
        "immediate_stop_ruling": True, "ruling_reference": RULING_DIST_REF,
    }, f"撤销 {LIC_DR_OLD} 并附裁定 {RULING_DIST_REF}（自动建立发行追踪案）")
    ruling = revoke.get("distribution_ruling")
    r.check(ruling is not None, "撤销响应附带 distribution_ruling 追踪案", revoke.get("distribution_ruling_error"))
    rid = ruling["id"]
    target_desc = sorted({(t["platform_id"], t["listing_key"], t["source_kind"]) for t in ruling["targets"]})
    print(f"        裁定追踪目标（首轮发现）：{json.dumps(target_desc, ensure_ascii=False)}")
    r.check(any(p == PLAT_JIYU and k == slot_key(SHOW_RULING_DIST, "HK")
                for p, k, _ in target_desc),
            "追踪到 R-HK 吉雨音频仍在播的使用该许可版本")
    r.check(any(k == slot_key(SHOW_RULING_DIST, "TW") for _, k, kind in target_desc
                if kind == "unknown_list_command"),
            "追踪到 R-TW 已交办但结果不明的上架指令")

    resolved = api.wait_ruling(rid, attempts=50)
    r.check(resolved["status"] == "resolved", "裁定追踪案收敛为 resolved",
            [{"key": t["listing_key"], "state": t["target_state"]} for t in resolved["targets"]])
    r.check(all(t["target_state"] == "confirmed_down" for t in resolved["targets"]),
            "每个追踪目标都确认不可播", resolved["targets"])
    for territory in ("CN", "HK", "TW"):
        agg = mock.aggregate(SHOW_RULING_DIST, territory)
        r.check(agg["playable"] == [], f"模拟平台实际状态：R-{territory} 无任何可播版本",
                [l["listing_key"] for l in agg["listings"] if l["playable"]])

    # 迟到的旧栅栏指令：模拟平台直接拒绝（fence 小于已应用世代）。
    status, stale = mock.call("POST", "/mock/platforms/plat-yunting/commands", {
        "command_id": "CMD-DEMO-LATE-RCN-LIST", "platform_id": PLAT_YUNTING,
        "kind": "list", "fence_seq": 0,
        "listing_key": slot_key(SHOW_RULING_DIST, "CN"),
        "show_id": SHOW_RULING_DIST, "territory": "CN", "version_id": "ver-dr-old",
        "play_deadline_ms": int(time.time() * 1000) + 150 * 86400000,
        "license_ids": [LIC_DR_OLD]})
    r.check(status == 200 and stale["receipt"]["status"] == "stale",
            "迟到的旧栅栏上架指令被模拟平台拒绝，不能重新上架", stale.get("receipt"))

    # 服务端栅栏：为 TW 旧上架灌入一条更高下架栅栏之后的迟到成功回执。
    tw_detail = api.get_request("DIST-DEMO-DR-TW")
    tw_cmd = next(c for c in tw_detail["commands"] if c["kind"] == "list")
    forged = {"receipt_id": "RCPT-DEMO-LATE-FORGED", "command_id": tw_cmd["command_id"],
              "platform_id": PLAT_JIYU, "status": "executed", "fence_seq": tw_cmd["fence_seq"],
              "at_ms": int(time.time() * 1000), "listing": {"playable": True}}
    status, ingested = api.call("POST", "/api/distribution/receipts", {"receipt": forged})
    r.check(status == 200 and ingested["command"]["state"] == "superseded"
            and ingested["command"]["stale_ignored"],
            "迟到旧回执被服务端栅栏标记忽略，不推翻已确认下架", ingested.get("command"))
    ruling_after = api.ok("GET", f"/api/distribution/rulings/{rid}", label="裁定案结案后可查")
    r.check(ruling_after["status"] == "resolved", "裁定案保持 resolved")

    tw_final = api.wait_request("DIST-DEMO-DR-TW",
                                lambda d: d["status"] == "terminated", attempts=30)
    r.check(tw_final["terminated_reason"] == "target_license_invalid",
            "TW 首次上线因目标许可（被裁定撤销）失效而终止", tw_final["termination_detail"])

    # 旧版按裁定下架后，仍符合许可（lic-dr-new）的 R-CN 目标继续交接。
    cn_detail = api.wait_request(
        "DIST-DEMO-DR-CN",
        lambda d: any(c["kind"] == "list" and c["state"] in ("receipted", "confirmed")
                      for c in d["commands"]), attempts=40)
    r.check(next(c for c in cn_detail["commands"] if c["kind"] == "list")["state"] == "receipted",
            "R-CN 重新核实目标授权通过（lic-dr-new 仍有效），交办目标上架", cn_detail["commands"])
    mock.set_playable(PLAT_SHENGHUO, slot_key(SHOW_RULING_DIST, "CN"), True,
                      "R-CN 声活 FM 确认替录版可播")
    cn_done = api.wait_request("DIST-DEMO-DR-CN", lambda d: d["status"] == "completed", attempts=40)
    r.check(cn_done["status"] == "completed", "裁定下架后合规目标继续交接至完成",
            cn_done.get("terminated_reason"))
    agg = mock.aggregate(SHOW_RULING_DIST, "CN")
    r.check([(l["platform_id"], l["version_id"]) for l in agg["playable"]]
            == [(PLAT_SHENGHUO, VER_DR_NEW)],
            "R-CN 独家落到声活 FM 的合规替录版", agg["playable"])


def run_termination_and_cancel_scenarios(api: Client, mock: MockClient, r: Reporter) -> None:
    r.section("阶段 2 场景 C：目标许可失效终止策略 + 普通撤销与迟到回执防护")

    # C1：尚未交办旧下架 → 终止后合规旧版保留在播（使用独立的易失许可 A）。
    c1 = {"id": "DIST-DEMO-H-HK-KEEP", "show_id": SHOW_HARBOR, "territory": "HK",
          "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DH_FRAGILE_A,
          "play_deadline_at": iso_days(200)}
    api.ok("POST", "/api/distribution/requests", c1, "提交 H-HK 易失许可 A 目标换台")
    api.ok("POST", f"/api/licenses/{LIC_DH_FRAGILE_A}/revoke", {
        "reason": "易失目标许可 A 被权利方撤销（普通撤销，无立即裁定）",
        "immediate_stop_ruling": False}, "撤销易失目标许可 lic-dh-fragile-a")
    c1_final = api.wait_request("DIST-DEMO-H-HK-KEEP",
                                lambda d: d["status"] == "terminated", attempts=20)
    r.check(c1_final["terminated_reason"] == "target_license_invalid"
            and c1_final["termination_detail"]["old_delist_ordered"] is False
            and c1_final["commands"] == [],
            "目标许可失效终止：未交办下架的合规旧版保留，无任何指令", c1_final["termination_detail"])
    agg = mock.aggregate(SHOW_HARBOR, "HK")
    r.check(any(l["platform_id"] == PLAT_YUNTING and l["playable"]
                and l["version_id"] == "ver-dh-old" for l in agg["playable"]),
            "模拟平台实际状态：H-HK 云栖旧版仍在播（不自动恢复/不下架）", agg["playable"])

    # C2：旧下架已交办（回执丢失）→ 终止后继续核对，确认下架，不自动恢复。
    c2 = {"id": "DIST-DEMO-H-TW-CHECK", "show_id": SHOW_HARBOR, "territory": "TW",
          "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DH_FRAGILE,
          "play_deadline_at": iso_days(200)}
    api.ok("POST", "/api/distribution/requests", c2, "提交 H-TW 易失许可目标换台")
    mock.control({"platform_id": PLAT_JIYU, "next_command_fault": "drop_response"},
                 "对吉雨 H-TW 旧下架注入回执丢失")
    adv_c2 = api.advance_request("DIST-DEMO-H-TW-CHECK")
    r.check(next(c for c in adv_c2["commands"] if c["kind"] == "delist")["state"] == "in_flight",
            "H-TW 旧下架已交办且回执不明", adv_c2["commands"])
    api.ok("POST", f"/api/licenses/{LIC_DH_FRAGILE_2}/revoke", {
        "reason": "易失目标许可在交接途中失效", "immediate_stop_ruling": False},
        "途中撤销易失目标许可")
    c2_final = api.wait_request("DIST-DEMO-H-TW-CHECK",
                                lambda d: d["status"] == "terminated"
                                and any(c["kind"] == "delist" and c["state"] == "confirmed"
                                        for c in d["commands"]), attempts=30)
    r.check(c2_final["termination_detail"]["old_delist_ordered"] is True,
            "终止记录：旧下架已交办，继续核对", c2_final["termination_detail"])
    r.check(not any(c["kind"] == "list" for c in c2_final["commands"]),
            "终止后从未交办目标上架，也不恢复旧版")
    agg = mock.aggregate(SHOW_HARBOR, "TW")
    r.check(all(not l["playable"] for l in agg["listings"]),
            "模拟平台实际状态：H-TW 旧版已确认不可播且未被恢复", agg["listings"])

    # C3：普通撤销；目标之后真的在合作方上线，迟到成功回执也不得把请求标成功。
    c3 = {"id": "DIST-DEMO-DC-CANCEL", "show_id": SHOW_CANCEL, "territory": "CN",
          "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DC_NEW,
          "play_deadline_at": iso_days(200)}
    api.ok("POST", "/api/distribution/requests", c3, "提交午夜调频 CN 换台")
    api.advance_request("DIST-DEMO-DC-CANCEL")
    c3_pending = api.wait_request(
        "DIST-DEMO-DC-CANCEL",
        lambda d: any(c["kind"] == "list" and c["state"] == "receipted" for c in d["commands"]),
        attempts=30)
    list_cmd = next(c for c in c3_pending["commands"] if c["kind"] == "list")
    cancelled = api.ok("POST", "/api/distribution/requests/DIST-DEMO-DC-CANCEL/cancel",
                       {"reason": "发行计划普通撤销：不要求撤下已在播版本"}, "普通撤销请求")
    r.check(cancelled["status"] == "cancelled", "请求状态=cancelled")
    mock.set_playable(PLAT_SHENGHUO, slot_key(SHOW_CANCEL, "CN"), True,
                      "撤销后合作方仍独立确认目标实际可播（操作不可回滚）")
    for _ in range(6):
        api.call("POST", "/api/distribution/advance", {})
        time.sleep(0.1)
    c3_after = api.get_request("DIST-DEMO-DC-CANCEL")
    r.check(c3_after["status"] == "cancelled",
            "迟到的目标可播事实/回执不会把已取消请求标为交接成功", c3_after["status"])
    r.check(not any(e["event_type"] == "handover_completed" for e in c3_after["events"]),
            "无 handover_completed 事件")
    list_after = next(c for c in c3_after["commands"] if c["command_id"] == list_cmd["command_id"])
    r.check(list_after["state"] == "confirmed", "已交办指令仍被核对到确认", list_after["state"])
    agg = mock.aggregate(SHOW_CANCEL, "CN")
    r.check([(l["platform_id"], l["playable"]) for l in agg["playable"]]
            == [(PLAT_SHENGHUO, True)],
            "模拟平台实际状态如实保留：声活目标在播（取消不撤销合作方操作）", agg["playable"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Distribution handover end-to-end demo")
    parser.add_argument("--base-url", default="http://127.0.0.1:8100")
    parser.add_argument("--mock-url", default="http://127.0.0.1:8101")
    parser.add_argument("--phase", choices=["phase1", "phase2", "all"], default="all")
    args = parser.parse_args()
    reporter = Reporter()
    api = Client(args.base_url, reporter)
    mock = MockClient(args.mock_url, reporter)
    try:
        if args.phase in ("phase1", "all"):
            phase1(api, mock, reporter)
        if args.phase in ("phase2", "all"):
            if args.phase == "all":
                # all 模式下 phase1 已在同一进程完成且未重启；直接继续即可。
                pass
            phase2(api, mock, reporter)
    except (RuntimeError, AssertionError) as exc:
        print(f"\nDEMO ABORTED: {exc}", file=sys.stderr)
        return 2
    print(f"\nTOTAL: {reporter.passes} passed, {reporter.failures} failed")
    return 1 if reporter.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
