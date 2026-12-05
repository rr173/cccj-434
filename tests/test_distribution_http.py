"""真实 HTTP 端到端测试：独立模拟平台进程 + 真实 HTTP 后端 + 后端重启续跑。

与 tests.test_distribution 的进程内网关互补：这里两个服务都走真实 TCP/HTTP，
故障（回执丢失/延迟/重送/离线）通过模拟平台控制接口注入，最终以模拟平台
独立维护的实际可播状态断言独家交接与裁定下架。

运行：
    python3 -m unittest tests.test_distribution_http -v
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radio_rights.distribution_seed import (
    PLATFORM_CATALOG, PLAT_JIYU, PLAT_SHENGHUO, PLAT_YUNTING,
    SHOW_CANCEL, SHOW_HARBOR, SHOW_RULING_DIST, LIC_DR_OLD,
    RULING_DIST_REF, VER_DC_NEW, VER_DR_NEW, VER_DH_NEW, slot_key)
from radio_rights.mock_platform import MockPlatformCore, build_mock_server
from radio_rights.seed import seed_database
from radio_rights.server import RadioHandler
from radio_rights.service import RadioService
from http.server import ThreadingHTTPServer


def iso_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


class HttpClient:
    def __init__(self, base_url: str, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, body=None):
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
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return exc.code, payload

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body or {})

    def wait_get(self, path, predicate, attempts: int = 100, interval: float = 0.1):
        last = None
        for _ in range(attempts):
            status, payload = self.get(path)
            last = payload
            if predicate(status, payload):
                return payload
            time.sleep(interval)
        raise AssertionError(f"condition not met for {path}; last={json.dumps(last, ensure_ascii=False)[:2000]}")

    def wait_advance(self, rid: str, predicate, attempts: int = 80):
        """反复调用单请求推进直到 predicate(detail) 为真。"""
        last = None
        for _ in range(attempts):
            self.post(f"/api/distribution/requests/{rid}/advance")
            _, detail = self.get(f"/api/distribution/requests/{rid}")
            last = detail
            if predicate(detail):
                return detail
            time.sleep(0.08)
        raise AssertionError(f"advance condition not met for {rid}; last={json.dumps(last, ensure_ascii=False)[:2000]}")


class DistributionHttpE2ETests(unittest.TestCase):
    api: HttpClient
    mock: HttpClient
    db: Path
    tmp: tempfile.TemporaryDirectory
    mock_server: ThreadingHTTPServer
    api_server: ThreadingHTTPServer
    api_port: int
    mock_port: int
    mock_core: MockPlatformCore
    _api_thread: threading.Thread
    _mock_thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "http-distribution.db"
        seed_database(cls.db, reset=True)

        cls.mock_core = MockPlatformCore(seed_world=True)
        cls.mock_server = build_mock_server("127.0.0.1", 0, core=cls.mock_core)
        cls.mock_port = cls.mock_server.server_address[1]
        cls._mock_thread = threading.Thread(target=cls.mock_server.serve_forever, daemon=True)
        cls._mock_thread.start()
        cls.mock = HttpClient(f"http://127.0.0.1:{cls.mock_port}")

        cls.api_server = cls._start_api_server(cls.db, port=0)
        cls.api_port = cls.api_server.server_address[1]
        cls.api = HttpClient(f"http://127.0.0.1:{cls.api_port}")
        cls.api.wait_get("/api/health", lambda s, p: s == 200 and p.get("ok") is True)

    @classmethod
    def _start_api_server(cls, db: Path, port: int) -> ThreadingHTTPServer:
        RadioHandler.service = RadioService(str(db))
        server = ThreadingHTTPServer(("127.0.0.1", port), RadioHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.api_server = server
        cls._api_thread = thread
        return server

    @classmethod
    def tearDownClass(cls) -> None:
        for server in (getattr(cls, "api_server", None), getattr(cls, "mock_server", None)):
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        cls.tmp.cleanup()

    def restart_api(self) -> None:
        """模拟发行后端进程重启：关闭 HTTP 服务，用同一 SQLite 文件新建服务。"""
        self.api_server.shutdown()
        self.api_server.server_close()
        self._api_thread.join(timeout=5)
        self.api_server = self._start_api_server(self.db, self.api_port)
        self.api = HttpClient(f"http://127.0.0.1:{self.api_port}")
        self.api.wait_get("/api/health", lambda s, p: s == 200 and p.get("ok") is True)

    def wait_ruling_resolved(self, ruling_id: str, attempts: int = 80) -> dict:
        last = None
        for _ in range(attempts):
            self.api.post(f"/api/distribution/rulings/{ruling_id}/advance")
            status, payload = self.api.get(f"/api/distribution/rulings/{ruling_id}")
            last = payload
            if status == 200 and payload.get("status") == "resolved":
                return payload
            time.sleep(0.08)
        raise AssertionError(f"ruling {ruling_id} did not resolve; last={json.dumps(last, ensure_ascii=False)[:2000]}")

    def mock_aggregate(self, show: str, territory: str) -> dict:
        status, payload = self.mock.get(
            f"/mock/aggregate?show_id={show}&territory={territory}")
        self.assertEqual(200, status, payload)
        return payload

    def test_01_health_and_unknown_route(self) -> None:
        status, payload = self.api.get("/api/health")
        self.assertEqual(200, status)
        self.assertTrue(payload["ok"])
        status, payload = self.api.get("/api/distribution/unknown")
        self.assertEqual(404, status)
        self.assertEqual("NOT_FOUND", payload["error"]["code"])
        status, payload = self.api.call("POST", "/api/distribution/requests", {"id": 123})
        self.assertEqual(400, status)

    def test_02_exclusive_handover_faults_restart_and_receipt_resend(self) -> None:
        # 注册三个模拟平台端点（覆盖种子里的默认 8101 地址为临时端口）。
        for plat in PLATFORM_CATALOG:
            status, payload = self.api.post("/api/distribution/platforms", {
                "id": plat["id"], "name": plat["name"],
                "base_url": f"http://127.0.0.1:{self.mock_port}", "note": "http test"})
            self.assertEqual(201, status, payload)
        status, platforms = self.api.get("/api/distribution/platforms")
        self.assertEqual(200, status)
        self.assertTrue(all(p["live"]["reachable"] for p in platforms["platforms"]),
                        platforms)

        body = {
            "id": "DIST-HTTP-A", "show_id": SHOW_HARBOR, "territory": "CN",
            "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DH_NEW,
            "play_deadline_at": iso_days(300), "reason": "HTTP 端到端换台",
        }
        status, req = self.api.post("/api/distribution/requests", body)
        self.assertEqual(201, status, req)
        self.assertEqual("handover", req["kind"])
        self.assertEqual(PLAT_YUNTING, req["current_platform_id"])
        self.assertEqual(["lic-dh-new-1", "lic-dh-new-2"], req["adopted_license_ids"])

        # 同号同参重送 → 200 原请求；同号改参数 → 409；同槽位第二请求 → 409；
        # 目标等于当前平台 → 409。
        status, replay = self.api.post("/api/distribution/requests", dict(body))
        self.assertEqual(200, status)
        self.assertEqual("DIST-HTTP-A", replay["id"])
        status, reused = self.api.post("/api/distribution/requests",
                                       {**body, "target_platform_id": PLAT_JIYU})
        self.assertEqual(409, status)
        self.assertEqual("REQUEST_ID_REUSED", reused["error"]["code"])
        status, active = self.api.post("/api/distribution/requests",
                                       {**body, "id": "DIST-HTTP-A-2"})
        self.assertEqual(409, status)
        self.assertEqual("ACTIVE_DISTRIBUTION_EXISTS", active["error"]["code"])
        status, same = self.api.post("/api/distribution/requests",
                                     {**body, "id": "DIST-HTTP-SAME",
                                      "target_platform_id": PLAT_YUNTING})
        self.assertEqual(409, status)
        self.assertEqual("TARGET_SAME_AS_CURRENT", same["error"]["code"])

        # 注入“旧下架已执行但回执丢失”，然后推进一次。
        status, ctrl = self.mock.post("/mock/control", {
            "platform_id": PLAT_YUNTING, "next_command_fault": "drop_response"})
        self.assertEqual(200, status, ctrl)
        status, advanced = self.api.post("/api/distribution/requests/DIST-HTTP-A/advance")
        self.assertEqual(200, status, advanced)
        old_cmd = next(c for c in advanced["commands"] if c["kind"] == "delist")
        self.assertEqual("in_flight", old_cmd["state"])
        # 模拟平台实际状态已经是不可播（合作方操作独立于服务事务）。
        agg = self.mock_aggregate(SHOW_HARBOR, "CN")
        old_listing = next(l for l in agg["listings"] if l["platform_id"] == PLAT_YUNTING)
        self.assertFalse(old_listing["playable"])

        # —— 后端进程重启：同一 SQLite，请求与指令原样可查 ——
        self.restart_api()
        status, persisted = self.api.get("/api/distribution/requests/DIST-HTTP-A")
        self.assertEqual(200, status)
        self.assertEqual("in_progress", persisted["status"])
        self.assertEqual("in_flight",
                         next(c for c in persisted["commands"] if c["kind"] == "delist")["state"])

        # 重启后经接口继续：轮询取回丢失回执 → 旧下架确认 → 交办目标上架（回执待可播）。
        detail = self.api.wait_advance(
            "DIST-HTTP-A",
            lambda d: any(c["kind"] == "list" and c["state"] in ("receipted", "confirmed")
                          for c in d["commands"]))
        old_cmd = next(c for c in detail["commands"] if c["kind"] == "delist")
        self.assertEqual("confirmed", old_cmd["state"])
        list_cmd = next(c for c in detail["commands"] if c["kind"] == "list")
        self.assertEqual("receipted", list_cmd["state"])

        # 平台独立提交目标实际可播；回执重送两次（幂等）。
        key = slot_key(SHOW_HARBOR, "CN")
        status, _ = self.mock.post(
            f"/mock/platforms/{PLAT_SHENGHUO}/listings/playable",
            {"listing_key": key, "playable": True, "note": "HTTP 测试：媒体管线开播"})
        self.assertEqual(200, status)
        status, cmd_resp = self.mock.get(
            f"/mock/platforms/{PLAT_SHENGHUO}/commands/{list_cmd['command_id']}")
        self.assertEqual(200, status, cmd_resp)
        receipt = cmd_resp["receipt"]
        for _ in range(2):
            status, ingested = self.api.post("/api/distribution/receipts",
                                             {"platform_id": PLAT_SHENGHUO, "receipt": receipt})
            self.assertEqual(200, status, ingested)

        final = self.api.wait_advance(
            "DIST-HTTP-A", lambda d: d["status"] == "completed", attempts=60)
        self.assertEqual("completed", final["status"])
        self.assertEqual([], final["pending_verification"])
        agg = self.mock_aggregate(SHOW_HARBOR, "CN")
        self.assertEqual(1, len(agg["playable"]))
        self.assertEqual((PLAT_SHENGHUO, VER_DH_NEW),
                         (agg["playable"][0]["platform_id"], agg["playable"][0]["version_id"]))

    def test_03_immediate_ruling_tracking_and_continue_over_http(self) -> None:
        # R-CN 换台：先推进一次完成旧下架（目标上架留待裁定后继续）。
        body_cn = {
            "id": "DIST-HTTP-DR-CN", "show_id": SHOW_RULING_DIST, "territory": "CN",
            "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DR_NEW,
            "play_deadline_at": iso_days(150),
        }
        status, req = self.api.post("/api/distribution/requests", body_cn)
        self.assertEqual(201, status, req)
        status, advanced = self.api.post(
            "/api/distribution/requests/DIST-HTTP-DR-CN/advance")
        self.assertEqual(200, status, advanced)
        self.assertEqual("confirmed",
                         next(c for c in advanced["commands"] if c["kind"] == "delist")["state"])
        self.assertFalse(any(c["kind"] == "list" for c in advanced["commands"]))

        # R-TW 首次上线使用被裁定许可的旧版，注入回执丢失 → 结果不明的上架。
        body_tw = {
            "id": "DIST-HTTP-DR-TW", "show_id": SHOW_RULING_DIST, "territory": "TW",
            "target_platform_id": PLAT_JIYU, "version_id": "ver-dr-old",
            "play_deadline_at": iso_days(150),
        }
        status, req_tw = self.api.post("/api/distribution/requests", body_tw)
        self.assertEqual(201, status, req_tw)
        self.mock.post("/mock/control", {
            "platform_id": PLAT_JIYU, "next_command_fault": "drop_response"})
        status, adv_tw = self.api.post(
            "/api/distribution/requests/DIST-HTTP-DR-TW/advance")
        self.assertEqual(200, status, adv_tw)
        self.assertEqual("in_flight",
                         next(c for c in adv_tw["commands"] if c["kind"] == "list")["state"])

        # 对 lic-dr-old 附立即停止裁定撤销：撤销接口自动建立并推进裁定追踪案。
        self.mock.post("/mock/control", {
            "platform_id": PLAT_JIYU, "next_command_fault": "drop_response"})
        status, revoke = self.api.post("/api/licenses/lic-dr-old/revoke", {
            "reason": "HTTP 端到端：立即停止裁定",
            "immediate_stop_ruling": True,
            "ruling_reference": RULING_DIST_REF,
        })
        self.assertEqual(200, status, revoke)
        ruling = revoke.get("distribution_ruling")
        self.assertIsNotNone(ruling, revoke)
        ruling_id = ruling["id"]
        target_keys = {(t["platform_id"], t["listing_key"]) for t in ruling["targets"]}
        self.assertIn((PLAT_JIYU, slot_key(SHOW_RULING_DIST, "HK")), target_keys)
        self.assertIn((PLAT_JIYU, slot_key(SHOW_RULING_DIST, "TW")), target_keys)

        # 经裁定推进接口收敛到 resolved（含丢失回执的轮询恢复）。
        resolved = self.wait_ruling_resolved(ruling_id)
        self.assertTrue(all(t["target_state"] == "confirmed_down"
                            for t in resolved["targets"]), resolved)
        for territory in ("CN", "HK", "TW"):
            agg = self.mock_aggregate(SHOW_RULING_DIST, territory)
            self.assertEqual([], agg["playable"], (territory, agg["listings"]))

        # 迟到的旧栅栏指令在模拟平台侧即被拒绝。
        status, stale = self.mock.post("/mock/platforms/plat-yunting/commands", {
            "command_id": "CMD-HTTP-LATE-RCN", "platform_id": PLAT_YUNTING,
            "kind": "list", "fence_seq": 0,
            "listing_key": slot_key(SHOW_RULING_DIST, "CN"),
            "show_id": SHOW_RULING_DIST, "territory": "CN", "version_id": "ver-dr-old",
            "play_deadline_ms": int(time.time() * 1000) + 150 * 86400000,
            "license_ids": [LIC_DR_OLD]})
        self.assertEqual(200, status, stale)
        self.assertEqual("stale", stale["receipt"]["status"])

        # 服务端栅栏：伪造 TW 旧上架的迟到成功回执 → superseded，不翻案。
        tw_detail = self.api.get("/api/distribution/requests/DIST-HTTP-DR-TW")[1]
        tw_list = next(c for c in tw_detail["commands"] if c["kind"] == "list")
        forged = {"receipt_id": "RCPT-HTTP-LATE", "command_id": tw_list["command_id"],
                  "platform_id": PLAT_JIYU, "status": "executed",
                  "fence_seq": tw_list["fence_seq"], "at_ms": int(time.time() * 1000),
                  "listing": {"playable": True}}
        status, ingested = self.api.post("/api/distribution/receipts", forged)
        self.assertEqual(200, status, ingested)
        self.assertEqual("superseded", ingested["command"]["state"])
        self.assertTrue(ingested["command"]["stale_ignored"])
        status, ruling_after = self.api.get(f"/api/distribution/rulings/{ruling_id}")
        self.assertEqual("resolved", ruling_after["status"])

        # TW 首次上线因目标许可被裁定撤销而终止（已交办指令继续核对，不恢复）。
        tw_final = self.api.wait_advance(
            "DIST-HTTP-DR-TW",
            lambda d: d["status"] == "terminated", attempts=40)
        self.assertEqual("target_license_invalid", tw_final["terminated_reason"])

        # R-CN 仍符合许可的目标继续交接，平台提交可播后完成。
        cn_detail = self.api.wait_advance(
            "DIST-HTTP-DR-CN",
            lambda d: any(c["kind"] == "list" and c["state"] == "receipted"
                          for c in d["commands"]), attempts=40)
        self.mock.post(f"/mock/platforms/{PLAT_SHENGHUO}/listings/playable",
                       {"listing_key": slot_key(SHOW_RULING_DIST, "CN"), "playable": True})
        cn_done = self.api.wait_advance(
            "DIST-HTTP-DR-CN",
            lambda d: d["status"] == "completed", attempts=60)
        self.assertEqual("completed", cn_done["status"], cn_done.get("terminated_reason"))
        agg = self.mock_aggregate(SHOW_RULING_DIST, "CN")
        self.assertEqual([(PLAT_SHENGHUO, VER_DR_NEW)],
                         [(l["platform_id"], l["version_id"]) for l in agg["playable"]])

    def test_04_cancel_over_http_late_live_receipt_not_success(self) -> None:
        body = {
            "id": "DIST-HTTP-CANCEL", "show_id": SHOW_CANCEL, "territory": "CN",
            "target_platform_id": PLAT_SHENGHUO, "version_id": VER_DC_NEW,
            "play_deadline_at": iso_days(200),
        }
        status, req = self.api.post("/api/distribution/requests", body)
        self.assertEqual(201, status, req)
        # 两轮推进：旧下架确认、目标上架回执到达（尚未提交可播）。
        self.api.post("/api/distribution/requests/DIST-HTTP-CANCEL/advance")
        detail = self.api.wait_advance(
            "DIST-HTTP-CANCEL",
            lambda d: any(c["kind"] == "list" and c["state"] == "receipted"
                          for c in d["commands"]))
        list_cmd = next(c for c in detail["commands"] if c["kind"] == "list")

        status, cancelled = self.api.post(
            "/api/distribution/requests/DIST-HTTP-CANCEL/cancel",
            {"reason": "HTTP 测试：普通撤销"})
        self.assertEqual(200, status, cancelled)
        self.assertEqual("cancelled", cancelled["status"])

        # 合作方之后独立把目标变为可播；服务继续核对指令但请求永不完成。
        self.mock.post(f"/mock/platforms/{PLAT_SHENGHUO}/listings/playable",
                       {"listing_key": slot_key(SHOW_CANCEL, "CN"), "playable": True})
        for _ in range(5):
            self.api.post("/api/distribution/advance")
            time.sleep(0.05)
        status, after = self.api.get("/api/distribution/requests/DIST-HTTP-CANCEL")
        self.assertEqual(200, status)
        self.assertEqual("cancelled", after["status"])
        self.assertFalse(any(e["event_type"] == "handover_completed" for e in after["events"]))
        list_after = next(c for c in after["commands"] if c["command_id"] == list_cmd["command_id"])
        self.assertEqual("confirmed", list_after["state"])
        agg = self.mock_aggregate(SHOW_CANCEL, "CN")
        self.assertEqual([PLAT_SHENGHUO], [l["platform_id"] for l in agg["playable"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
