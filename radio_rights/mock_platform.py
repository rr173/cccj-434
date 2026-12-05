"""本地模拟合作平台：独立维护指令日志与“实际可播状态”。

这是发行交接流程里的“合作方”替身，与发行服务（RadioService /
DistributionService）是两个独立状态边界：

- 平台收到的指令（list/delist）按 ``command_id`` 幂等记录并执行；
- 每个槽位 ``(platform_id, listing_key)`` 维护单调 ``generation`` 栅栏：
  迟到的旧指令（fence 更小）不会覆盖已经确认的新状态，也不能把已下架
  版本重新上架；
- ``playable``（实际可播）由平台侧独立提交（``POST .../listings/playable``），
  指令执行本身只改变发布/下架记录，不直接声称“可播”；
- 故障注入支持：平台离线（联络中断）、指令被拒、已执行但回执响应丢失、
  回执延迟执行、同一指令/回执重送。

HTTP 服务入口：``python -m radio_rights.mock_platform --port 8101 --seed-world``。
测试也可以直接持有 :class:`MockPlatformCore`，通过
``radio_rights.distribution.InProcessPlatformGateway`` 以进程内方式驱动同一套协议。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .distribution_seed import mock_world_seed_spec
from .util import iso_from_ms, now_ms


class MockPlatformError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class MockOffline(MockPlatformError):
    def __init__(self, platform_id: str):
        super().__init__(503, "MOCK_PLATFORM_OFFLINE",
                         f"mock platform {platform_id!r} is offline (contact lost)")


class MockDropResponse(Exception):
    """内部信号：指令已执行，但 HTTP 回执响应被丢弃（模拟回执丢失）。"""


def _brief_listing(listing: dict[str, Any]) -> dict[str, Any]:
    return {
        "platform_id": listing["platform_id"],
        "listing_key": listing["listing_key"],
        "show_id": listing.get("show_id"),
        "territory": listing.get("territory"),
        "version_id": listing.get("version_id"),
        "play_deadline_ms": listing.get("deadline_ms"),
        "play_deadline": iso_from_ms(listing.get("deadline_ms")),
        "playable": bool(listing.get("playable")),
        "generation": listing.get("generation", 0),
        "license_ids": list(listing.get("license_ids") or []),
        "updated_at_ms": listing.get("updated_at_ms"),
        "updated_at": iso_from_ms(listing.get("updated_at_ms")),
    }


class MockPlatformCore:
    """线程安全的模拟平台核心；所有状态只存在于本对象内（合作方侧）。"""

    def __init__(self, seed_world: bool = False):
        self._lock = threading.RLock()
        self.platforms: dict[str, dict[str, Any]] = {}
        self.listings: dict[tuple[str, str], dict[str, Any]] = {}
        self.commands: dict[tuple[str, str], dict[str, Any]] = {}
        # platform_id -> {"online": bool, "next_fault": str|None,
        #                 "command_faults": {command_id: {"behavior":..., "delay_ms":...}}}
        self.controls: dict[str, dict[str, Any]] = {}
        self.state_events: list[dict[str, Any]] = []
        self._timers: list[threading.Timer] = []
        if seed_world:
            self.seed_world()

    # ---------- setup / control ----------

    def register_platform(self, platform_id: str, name: str | None = None,
                          online: bool = True) -> dict[str, Any]:
        with self._lock:
            if platform_id not in self.platforms:
                self.platforms[platform_id] = {
                    "id": platform_id, "name": name or platform_id, "online": online,
                    "created_at_ms": now_ms(),
                }
                self.controls[platform_id] = {
                    "online": online, "next_fault": None, "next_fault_delay_ms": 0,
                    "command_faults": {},
                }
            return dict(self.platforms[platform_id])

    def seed_world(self) -> None:
        from .distribution_seed import PLATFORM_CATALOG
        for plat in PLATFORM_CATALOG:
            self.register_platform(plat["id"], plat["name"])
        for spec in mock_world_seed_spec():
            self.register_platform(spec["platform_id"])
            key = (spec["platform_id"], spec["listing_key"])
            self.listings[key] = {
                "platform_id": spec["platform_id"],
                "listing_key": spec["listing_key"],
                "show_id": spec["show_id"], "territory": spec["territory"],
                "version_id": spec["version_id"], "deadline_ms": spec["deadline_ms"],
                "playable": spec["playable"], "generation": spec["generation"],
                "license_ids": list(spec["license_ids"]),
                "updated_at_ms": now_ms(),
                "history": [{"at_ms": now_ms(), "kind": "seed",
                             "command_id": spec.get("command_id"),
                             "playable": spec["playable"]}],
            }
            cid = spec.get("command_id") or f"SEED-{uuid.uuid4().hex[:8]}"
            self.commands[(spec["platform_id"], cid)] = {
                "command_id": cid, "platform_id": spec["platform_id"],
                "kind": "list", "fence_seq": spec["generation"],
                "listing_key": spec["listing_key"], "request_id": None,
                "payload": {"seed": True}, "received_at_ms": now_ms(),
                "executed_at_ms": now_ms(), "status": "executed",
                "receipt": {
                    "receipt_id": f"RCPT-SEED-{cid}", "command_id": cid,
                    "platform_id": spec["platform_id"], "status": "executed",
                    "fence_seq": spec["generation"], "at_ms": now_ms(),
                    "listing": _brief_listing(self.listings[key]),
                },
            }

    def set_control(self, platform_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if platform_id not in self.platforms:
                raise MockPlatformError(404, "MOCK_PLATFORM_NOT_FOUND",
                                         f"unknown mock platform {platform_id!r}")
            ctrl = self.controls.setdefault(platform_id, {
                "online": True, "next_fault": None, "next_fault_delay_ms": 0,
                "command_faults": {}})
            if "online" in changes:
                ctrl["online"] = bool(changes["online"])
                self.platforms[platform_id]["online"] = bool(changes["online"])
            if changes.get("next_command_fault") is not None:
                ctrl["next_fault"] = str(changes["next_command_fault"])
                ctrl["next_fault_delay_ms"] = int(changes.get("delay_ms") or 0)
            if changes.get("command_id") and changes.get("behavior"):
                ctrl.setdefault("command_faults", {})[changes["command_id"]] = {
                    "behavior": str(changes["behavior"]),
                    "delay_ms": int(changes.get("delay_ms") or 0),
                }
            return {"platform_id": platform_id, "control": self._control_brief(platform_id)}

    def _control_brief(self, platform_id: str) -> dict[str, Any]:
        ctrl = self.controls.get(platform_id, {})
        return {
            "online": ctrl.get("online", True),
            "next_command_fault": ctrl.get("next_fault"),
            "next_fault_delay_ms": ctrl.get("next_fault_delay_ms", 0),
            "command_faults": dict(ctrl.get("command_faults", {})),
        }

    def platform_list(self) -> list[dict[str, Any]]:
        with self._lock:
            out = []
            for pid, plat in self.platforms.items():
                listings = [l for (p, _), l in self.listings.items() if p == pid]
                out.append({
                    **dict(plat),
                    "control": self._control_brief(pid),
                    "listing_count": len(listings),
                    "playable_count": sum(1 for l in listings if l["playable"]),
                })
            return out

    # ---------- actual playable state (independently submitted) ----------

    def set_playable(self, platform_id: str, listing_key: str, playable: bool,
                     note: str = "") -> dict[str, Any]:
        with self._lock:
            if platform_id not in self.platforms:
                raise MockPlatformError(404, "MOCK_PLATFORM_NOT_FOUND",
                                         f"unknown mock platform {platform_id!r}")
            key = (platform_id, listing_key)
            listing = self.listings.get(key)
            if listing is None:
                # 平台先收到了指令但尚未建立记录时，也允许平台侧先登记状态。
                listing = {
                    "platform_id": platform_id, "listing_key": listing_key,
                    "show_id": listing_key.split("::", 1)[0],
                    "territory": listing_key.split("::", 1)[1] if "::" in listing_key else "",
                    "version_id": None, "deadline_ms": None, "generation": 0,
                    "license_ids": [], "history": [],
                }
                self.listings[key] = listing
            listing["playable"] = bool(playable)
            listing["updated_at_ms"] = now_ms()
            listing.setdefault("history", []).append({
                "at_ms": listing["updated_at_ms"], "kind": "playable_state_submitted",
                "playable": bool(playable), "note": note,
            })
            event = {"at_ms": listing["updated_at_ms"], "platform_id": platform_id,
                     "listing_key": listing_key, "playable": bool(playable), "note": note}
            self.state_events.append(event)
            return _brief_listing(listing)

    def get_state(self, platform_id: str | None = None,
                  show_id: str | None = None, territory: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            out = []
            for (pid, key), listing in self.listings.items():
                if platform_id and pid != platform_id:
                    continue
                if show_id and listing.get("show_id") != show_id:
                    continue
                if territory and (listing.get("territory") or "").upper() != territory.upper():
                    continue
                out.append(_brief_listing(listing))
            return sorted(out, key=lambda x: (x["platform_id"], x["listing_key"]))

    def aggregate(self, show_id: str, territory: str) -> dict[str, Any]:
        listings = self.get_state(show_id=show_id, territory=territory)
        playable = [l for l in listings if l["playable"]]
        return {"show_id": show_id, "territory": territory.upper(),
                "listings": listings, "playable": playable,
                "exclusive_ok": len(playable) <= 1}

    # ---------- commands ----------

    def _fault_for(self, platform_id: str, command_id: str) -> dict[str, Any] | None:
        ctrl = self.controls.get(platform_id) or {}
        explicit = (ctrl.get("command_faults") or {}).get(command_id)
        if explicit:
            return {"behavior": explicit["behavior"], "delay_ms": int(explicit.get("delay_ms") or 0)}
        if ctrl.get("next_fault"):
            return {"behavior": ctrl["next_fault"],
                    "delay_ms": int(ctrl.get("next_fault_delay_ms") or 0),
                    "one_shot": True}
        return None

    def _consume_fault(self, platform_id: str, fault: dict[str, Any]) -> None:
        if fault.get("one_shot"):
            ctrl = self.controls.get(platform_id)
            if ctrl:
                ctrl["next_fault"] = None
                ctrl["next_fault_delay_ms"] = 0

    def post_command(self, platform_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """接收发行服务下发的指令，返回 HTTP 响应体形状的字典。

        可能抛出 :class:`MockOffline` / :class:`MockDropResponse`。
        """
        with self._lock:
            plat = self.platforms.get(platform_id)
            if plat is None:
                raise MockPlatformError(404, "MOCK_PLATFORM_NOT_FOUND",
                                         f"unknown mock platform {platform_id!r}")
            ctrl = self.controls.get(platform_id, {})
            if not ctrl.get("online", plat.get("online", True)):
                raise MockOffline(platform_id)

            cid = str(body.get("command_id") or "")
            if not cid:
                raise MockPlatformError(400, "MOCK_BAD_COMMAND", "command_id is required")
            existing = self.commands.get((platform_id, cid))
            if existing is not None:
                # 同一指令重送：幂等返回原指令与原回执（不重复执行）。
                return self._envelope(existing)

            rec = {
                "command_id": cid, "platform_id": platform_id,
                "request_id": body.get("request_id"), "ruling_id": body.get("ruling_id"),
                "kind": body.get("kind"), "fence_seq": int(body.get("fence_seq") or 0),
                "listing_key": body.get("listing_key"),
                "payload": body, "received_at_ms": now_ms(),
                "executed_at_ms": None, "status": "received", "receipt": None,
            }
            self.commands[(platform_id, cid)] = rec

            fault = self._fault_for(platform_id, cid)
            if fault is None:
                receipt = self._execute_locked(rec)
                return {"command_id": cid, "platform_id": platform_id,
                        "outcome": "receipt", "receipt": receipt}

            behavior = fault["behavior"]
            self._consume_fault(platform_id, fault)
            if behavior == "reject":
                receipt = self._make_receipt(rec, "rejected",
                                             reason="mock platform injected rejection")
                rec["status"] = "rejected"
                rec["receipt"] = receipt
                rec["executed_at_ms"] = now_ms()
                return {"command_id": cid, "platform_id": platform_id,
                        "outcome": "receipt", "receipt": receipt}
            if behavior == "drop_response":
                # 合作方已执行操作并落回执，但响应在网络上丢失。
                self._execute_locked(rec)
                raise MockDropResponse(cid)
            if behavior == "delay_execution":
                delay_ms = max(0, int(fault.get("delay_ms") or 300))
                timer = threading.Timer(delay_ms / 1000.0, self._execute_scheduled,
                                        args=(platform_id, cid))
                timer.daemon = True
                self._timers.append(timer)
                timer.start()
                return {"command_id": cid, "platform_id": platform_id,
                        "outcome": "pending", "accepted": True,
                        "execution_status": "pending", "delay_ms": delay_ms}
            raise MockPlatformError(400, "MOCK_UNKNOWN_FAULT", f"unknown fault {behavior!r}")

    def _execute_scheduled(self, platform_id: str, cid: str) -> None:
        with self._lock:
            rec = self.commands.get((platform_id, cid))
            if rec is None or rec["status"] != "received":
                return
            self._execute_locked(rec)

    def run_due(self) -> int:
        """立即执行所有仍在等待延迟的指令（测试用，避免真实 sleep 竞争）。"""
        done = 0
        with self._lock:
            for (pid, cid), rec in list(self.commands.items()):
                if rec["status"] == "received" and rec.get("receipt") is None:
                    self._execute_locked(rec)
                    done += 1
        return done

    def get_command(self, platform_id: str, command_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self.commands.get((platform_id, command_id))
            if rec is None:
                return None
            brief = {k: v for k, v in rec.items() if k != "payload"}
            brief["payload"] = rec.get("payload")
            return {"command": brief, "receipt": rec.get("receipt")}

    def _envelope(self, rec: dict[str, Any]) -> dict[str, Any]:
        if rec.get("receipt") is not None:
            return {"command_id": rec["command_id"], "platform_id": rec["platform_id"],
                    "outcome": "receipt", "receipt": rec["receipt"], "replayed": True}
        return {"command_id": rec["command_id"], "platform_id": rec["platform_id"],
                "outcome": "pending", "accepted": True,
                "execution_status": rec["status"], "replayed": True}

    def _make_receipt(self, rec: dict[str, Any], status: str, *, reason: str = "",
                      listing: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "receipt_id": f"RCPT-{uuid.uuid4().hex[:16]}",
            "command_id": rec["command_id"],
            "platform_id": rec["platform_id"],
            "request_id": rec.get("request_id"),
            "ruling_id": rec.get("ruling_id"),
            "kind": rec["kind"],
            "listing_key": rec["listing_key"],
            "fence_seq": rec["fence_seq"],
            "status": status,  # executed | rejected | stale
            "reason": reason,
            "at_ms": now_ms(),
            "at": iso_from_ms(now_ms()),
            "listing": _brief_listing(listing) if listing is not None else None,
        }

    def _execute_locked(self, rec: dict[str, Any]) -> dict[str, Any]:
        """在锁内执行指令；栅栏优先，其次按 list/delist 改变平台侧记录。"""
        pid = rec["platform_id"]
        key = rec["listing_key"]
        assert key
        listing = self.listings.get((pid, key))
        fence = int(rec["fence_seq"] or 0)
        applied = int(listing["generation"]) if listing else 0

        if listing is not None and fence < applied:
            receipt = self._make_receipt(
                rec, "stale",
                reason=(f"late command fence={fence} older than applied generation={applied}; "
                        "partner refuses to apply stale instruction"),
                listing=listing)
            rec["status"] = "stale"
            rec["receipt"] = receipt
            rec["executed_at_ms"] = now_ms()
            return receipt

        kind = rec["kind"]
        payload = rec.get("payload") or {}
        if kind == "list":
            deadline = payload.get("play_deadline_ms")
            if deadline is not None and int(deadline) <= now_ms():
                receipt = self._make_receipt(
                    rec, "rejected",
                    reason=f"play deadline {iso_from_ms(int(deadline))} already passed; "
                           "platform must not list an expired target",
                    listing=listing)
                rec["status"] = "rejected"
                rec["receipt"] = receipt
                rec["executed_at_ms"] = now_ms()
                return receipt
            if listing is None:
                listing = {
                    "platform_id": pid, "listing_key": key,
                    "show_id": payload.get("show_id"),
                    "territory": payload.get("territory"),
                    "version_id": payload.get("version_id"),
                    "deadline_ms": deadline,
                    "playable": False,  # 指令执行 ≠ 实际可播；可播状态须独立提交
                    "generation": fence,
                    "license_ids": list(payload.get("license_ids") or []),
                    "updated_at_ms": now_ms(), "history": [],
                }
                self.listings[(pid, key)] = listing
            else:
                listing.update({
                    "show_id": payload.get("show_id", listing.get("show_id")),
                    "territory": payload.get("territory", listing.get("territory")),
                    "version_id": payload.get("version_id", listing.get("version_id")),
                    "deadline_ms": deadline if deadline is not None else listing.get("deadline_ms"),
                    "license_ids": list(payload.get("license_ids") or listing.get("license_ids") or []),
                    "generation": max(applied, fence),
                    "playable": False,  # 新版本上架后需平台侧重新确认可播
                    "updated_at_ms": now_ms(),
                })
            listing.setdefault("history", []).append({
                "at_ms": listing["updated_at_ms"], "kind": "list_command_executed",
                "command_id": rec["command_id"], "fence": fence})
            receipt = self._make_receipt(rec, "executed", listing=listing)
        elif kind == "delist":
            if listing is None:
                listing = {
                    "platform_id": pid, "listing_key": key,
                    "show_id": payload.get("show_id"),
                    "territory": payload.get("territory"),
                    "version_id": payload.get("version_id"),
                    "deadline_ms": payload.get("play_deadline_ms"),
                    "playable": False, "generation": fence,
                    "license_ids": list(payload.get("license_ids") or []),
                    "updated_at_ms": now_ms(), "history": [],
                }
                self.listings[(pid, key)] = listing
            listing["playable"] = False
            listing["generation"] = max(applied, fence)
            listing["updated_at_ms"] = now_ms()
            listing.setdefault("history", []).append({
                "at_ms": listing["updated_at_ms"], "kind": "delist_command_executed",
                "command_id": rec["command_id"], "fence": fence})
            receipt = self._make_receipt(rec, "executed", listing=listing)
        else:
            raise MockPlatformError(400, "MOCK_BAD_KIND", f"unknown command kind {kind!r}")

        rec["status"] = "executed"
        rec["receipt"] = receipt
        rec["executed_at_ms"] = now_ms()
        return receipt


class MockPlatformHandler(BaseHTTPRequestHandler):
    core: MockPlatformCore | None = None
    server_version = "MockPlatform/1.0"

    def log_message(self, fmt: str, *args) -> None:  # quiet unless debugging
        print(f"[mock] {self.address_string()} - {fmt % args}")

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise MockPlatformError(400, "MOCK_BAD_BODY", "JSON body must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        assert self.core is not None
        parsed = urlparse(self.path)
        path = unquote(parsed.path.rstrip("/") or "/")
        q = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            if path == "/mock/health":
                self._send(200, {"ok": True, "service": "mock-platform", "time": iso_from_ms(now_ms())})
            elif path == "/mock/platforms":
                self._send(200, {"platforms": self.core.platform_list()})
            elif path == "/mock/aggregate":
                show_id = q.get("show_id")
                territory = q.get("territory")
                if not show_id or not territory:
                    raise MockPlatformError(400, "MOCK_BAD_QUERY", "show_id and territory required")
                self._send(200, self.core.aggregate(show_id, territory))
            elif path.startswith("/mock/platforms/") and path.endswith("/state"):
                parts = path.split("/")
                pid = parts[3]
                self._send(200, {"platform_id": pid, "listings": self.core.get_state(
                    pid, q.get("show_id"), q.get("territory"))})
            elif path.startswith("/mock/platforms/") and "/commands/" in path:
                parts = path.split("/")
                pid, cid = parts[3], parts[5]
                found = self.core.get_command(pid, cid)
                if found is None:
                    raise MockPlatformError(404, "MOCK_COMMAND_NOT_FOUND",
                                            f"command {cid!r} not on platform {pid!r}")
                self._send(200, found)
            else:
                raise MockPlatformError(404, "MOCK_NOT_FOUND", f"unknown mock route {path}")
        except MockPlatformError as exc:
            self._send(exc.status, {"error": {"code": exc.code, "message": exc.message,
                                              "details": exc.details}})
        except Exception as exc:  # pragma: no cover
            self._send(500, {"error": {"code": "MOCK_INTERNAL", "message": str(exc)}})

    def do_POST(self) -> None:  # noqa: N802
        assert self.core is not None
        parsed = urlparse(self.path)
        path = unquote(parsed.path.rstrip("/") or "/")
        try:
            body = self._read_json()
            if path == "/mock/platforms":
                plat = self.core.register_platform(
                    str(body.get("id") or ""), body.get("name"), bool(body.get("online", True)))
                self._send(201, plat)
            elif path == "/mock/control":
                pid = str(body.get("platform_id") or "")
                self._send(200, self.core.set_control(pid, body))
            elif path == "/mock/run-due":
                self._send(200, {"executed": self.core.run_due()})
            elif path.startswith("/mock/platforms/") and path.endswith("/commands"):
                pid = path.split("/")[3]
                try:
                    envelope = self.core.post_command(pid, body)
                except MockDropResponse:
                    # 指令已执行、回执已落盘，但响应被丢弃：直接关闭连接。
                    self.close_connection = True
                    try:
                        self.connection.shutdown(1)
                    except OSError:
                        pass
                    self.connection.close()
                    return
                status = 202 if envelope.get("outcome") == "pending" else 200
                self._send(status, envelope)
            elif path.startswith("/mock/platforms/") and path.endswith("/listings/playable"):
                pid = path.split("/")[3]
                listing = self.core.set_playable(
                    pid, str(body.get("listing_key") or ""),
                    bool(body.get("playable")), str(body.get("note") or ""))
                self._send(200, {"listing": listing})
            else:
                raise MockPlatformError(404, "MOCK_NOT_FOUND", f"unknown mock route {path}")
        except MockPlatformError as exc:
            self._send(exc.status, {"error": {"code": exc.code, "message": exc.message,
                                              "details": exc.details}})
        except json.JSONDecodeError as exc:
            self._send(400, {"error": {"code": "MOCK_INVALID_JSON", "message": str(exc)}})
        except Exception as exc:  # pragma: no cover
            self._send(500, {"error": {"code": "MOCK_INTERNAL", "message": str(exc)}})


def build_mock_server(host: str, port: int, core: MockPlatformCore | None = None,
                      seed_world: bool = True) -> ThreadingHTTPServer:
    core = core or MockPlatformCore(seed_world=seed_world)
    handler = type("BoundMockHandler", (MockPlatformHandler,), {"core": core})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Local mock partner platform for distribution handover")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8101)
    parser.add_argument("--seed-world", action=argparse.BooleanOptionalAction, default=True,
                        help="seed the predefined in-play listings (default: enabled; use --no-seed-world to disable)")
    args = parser.parse_args()
    server = build_mock_server(args.host, args.port, seed_world=args.seed_world)
    print(f"Mock partner platforms listening on http://{args.host}:{args.port} "
          f"(seed_world={args.seed_world})")
    print("Control: POST /mock/control  | State: GET /mock/platforms | Aggregate: "
          "GET /mock/aggregate?show_id=...&territory=...")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down mock platform")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
