"""可恢复的跨平台独家发行交接服务。

编排模型（所有进度都持久化在主 SQLite，可随时经接口继续）：

    受理（复用现有剪辑合规判定，记录每一层实际采用的许可）
      → 发现槽位 (剧目,地区) 的平台实际可播状态，判定 handover/first_launch
      → 先核实目标授权（受理时 + 每次推进时重新核实）
      → 交办旧平台下架（delist 指令，带单调栅栏）
      → 等待“回执 + 平台独立提交的实际不可播状态”双确认
      → 重新核实目标授权 → 交办目标上架（list 指令，记录实际采用许可）
      → 等待目标“回执 + 实际可播”双确认 + 全槽位独家校验
      → completed

恢复与防护：

- 指令按 ``command_id`` 幂等；发送结果不明时只记录 ``in_flight``，下次推进
  先轮询平台指令回执，必要时用同一 command_id 重发；
- 每条指令带按 ``(platform, listing_key)`` 单调的 ``fence_seq``；迟到的旧指令/
  旧回执在服务端和模拟平台两侧都会被栅栏拦截，不能推翻已确认下架或把已取消
  目标标为成功；
- 发行交接不写 ``order_license_slots``，不占用收听订单的许可名额；
- 普通撤销只终结请求，不主动撤已在播版本；已交办指令继续核对；
- 目标许可失效导致终止时：未交办旧下架则合规旧版保留；已交办则继续核对、
  不自动恢复；
- 立即停止裁定建跟踪案，枚举使用该许可的实际在播版本与结果不明的上架指令，
  逐一下架并核对到不可播且旧指令不能重新上架。
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from typing import Any

from .errors import ApiError, ConflictError, NotFoundError, RightsViolationError, ValidationError
from .evaluation import evaluate_payload
from .mock_platform import MockPlatformCore, MockDropResponse, MockOffline, MockPlatformError
from .service import new_id, normalize_version_payload
from .storage import connect, init_schema
from .util import iso_from_ms, normalize_territory, now_ms, parse_time

SLOT_KEY = "{show_id}::{territory}"

OPEN_COMMAND_STATES = {"planned", "in_flight", "awaiting_receipt", "receipted"}
TERMINAL_REQUEST_STATUSES = {"completed", "cancelled", "terminated"}
LICENSE_INVALID_CODES = {
    "LICENSE_REVOKED", "LICENSE_EXPIRED_BEFORE_ORDER_END",
    "LICENSE_NOT_YET_EFFECTIVE", "LICENSE_TIME_NOT_COVERED",
}


# ---------- JSON helpers ----------

def _dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False,
                       separators=(",", ":"), default=str)


def _loads(value: Any, default: Any = None) -> Any:
    if value is None or value == "":
        return default if default is not None else {}
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def slot_key(show_id: str, territory: str) -> str:
    return f"{show_id}::{normalize_territory(territory)}"


# ---------- Platform gateways (HTTP partner protocol / in-process test adapter) ----------

class PlatformTransportError(Exception):
    """与模拟平台之间的联络失败（离线、连接断开、回执响应丢失）。"""


class PlatformProtocolError(PlatformTransportError):
    pass


class PlatformGateway:
    def post_command(self, base_url: str, platform_id: str, command: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def get_command(self, base_url: str, platform_id: str, command_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def get_state(self, base_url: str, platform_id: str | None = None,
                  show_id: str | None = None, territory: str | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError

    def aggregate(self, base_url: str, show_id: str, territory: str) -> dict[str, Any]:
        raise NotImplementedError


class HttpPlatformGateway(PlatformGateway):
    """通过 HTTP 调用独立运行的本地模拟平台进程。"""

    def __init__(self, timeout: float = 6.0):
        self.timeout = timeout

    def _request(self, method: str, url: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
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
            if exc.code == 404:
                return 404, payload
            if exc.code in (502, 503, 504):
                raise PlatformTransportError(f"mock platform unavailable (HTTP {exc.code})") from exc
            raise PlatformProtocolError(f"mock platform returned HTTP {exc.code}: {raw[:300]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PlatformTransportError(f"cannot reach mock platform {url}: {exc}") from exc

    @staticmethod
    def _root(base_url: str) -> str:
        return base_url.rstrip("/")

    def post_command(self, base_url: str, platform_id: str, command: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._root(base_url)}/mock/platforms/{platform_id}/commands"
        status, payload = self._request("POST", url, command)
        if status >= 400:
            raise PlatformProtocolError(f"command rejected with HTTP {status}: {payload}")
        return payload

    def get_command(self, base_url: str, platform_id: str, command_id: str) -> dict[str, Any] | None:
        url = f"{self._root(base_url)}/mock/platforms/{platform_id}/commands/{command_id}"
        status, payload = self._request("GET", url)
        return None if status == 404 else payload

    def get_state(self, base_url: str, platform_id: str | None = None,
                  show_id: str | None = None, territory: str | None = None) -> list[dict[str, Any]]:
        params = []
        if show_id:
            params.append(f"show_id={urllib.parse.quote(show_id)}")
        if territory:
            params.append(f"territory={urllib.parse.quote(territory)}")
        query = ("?" + "&".join(params)) if params else ""
        if platform_id:
            url = f"{self._root(base_url)}/mock/platforms/{platform_id}/state{query}"
            _, payload = self._request("GET", url)
            return payload.get("listings", [])
        url = f"{self._root(base_url)}/mock/platforms{query}"
        _, payload = self._request("GET", url)
        return payload.get("platforms", [])

    def aggregate(self, base_url: str, show_id: str, territory: str) -> dict[str, Any]:
        url = (f"{self._root(base_url)}/mock/aggregate?show_id={urllib.parse.quote(show_id)}"
               f"&territory={urllib.parse.quote(territory)}")
        _, payload = self._request("GET", url)
        return payload


class InProcessPlatformGateway(PlatformGateway):
    """直接驱动 MockPlatformCore；用于快速、确定性的服务层测试。"""

    def __init__(self, core: MockPlatformCore):
        self.core = core

    def post_command(self, base_url: str, platform_id: str, command: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.core.post_command(platform_id, command)
        except MockDropResponse as exc:
            raise PlatformTransportError(
                f"simulated lost receipt after execution of {command.get('command_id')}") from exc
        except MockOffline as exc:
            raise PlatformTransportError(str(exc)) from exc
        except MockPlatformError as exc:
            if exc.status >= 500:
                raise PlatformTransportError(exc.message) from exc
            raise PlatformProtocolError(exc.message) from exc

    def get_command(self, base_url: str, platform_id: str, command_id: str) -> dict[str, Any] | None:
        return self.core.get_command(platform_id, command_id)

    def get_state(self, base_url: str, platform_id: str | None = None,
                  show_id: str | None = None, territory: str | None = None) -> list[dict[str, Any]]:
        return self.core.get_state(platform_id, show_id, territory)

    def aggregate(self, base_url: str, show_id: str, territory: str) -> dict[str, Any]:
        return self.core.aggregate(show_id, territory)


# ---------- Service ----------

class DistributionService:
    def __init__(self, db_path: str | Any, gateway: PlatformGateway | None = None,
                 clock: Any = None):
        self.db_path = str(db_path)
        init_schema(self.db_path)
        self.gateway = gateway or HttpPlatformGateway()
        self._clock = clock or now_ms

    def _now(self) -> int:
        return int(self._clock())

    def conn(self):
        return connect(self.db_path)

    @contextmanager
    def _transaction(self):
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------- platform registry ----------

    def register_platform(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("request body must be a JSON object")
        pid = str(payload.get("id") or "").strip()
        base_url = str(payload.get("base_url") or "").strip().rstrip("/")
        name = str(payload.get("name") or pid).strip()
        if not pid:
            raise ValidationError("platform id is required")
        if not base_url:
            raise ValidationError("platform base_url is required")
        now = self._now()
        with self._transaction() as conn:
            exists = conn.execute("SELECT 1 FROM distribution_platforms WHERE id=?", (pid,)).fetchone()
            if exists:
                conn.execute(
                    "UPDATE distribution_platforms SET name=?, base_url=?, enabled=1, note=? WHERE id=?",
                    (name, base_url, str(payload.get("note") or ""), pid))
            else:
                conn.execute(
                    """INSERT INTO distribution_platforms
                       (id,name,base_url,enabled,created_at_ms,note) VALUES(?,?,?,1,?,?)""",
                    (pid, name, base_url, now, str(payload.get("note") or "")))
        return self.get_platform(pid)

    def _platform_rows(self, conn) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM distribution_platforms ORDER BY created_at_ms, id")]

    def get_platform(self, platform_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_platforms WHERE id=?", (platform_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_platform", platform_id)
            plat = dict(row)
        finally:
            conn.close()
        plat["live"] = self._platform_live(plat)
        return plat

    def list_platforms(self, live: bool = True) -> dict[str, Any]:
        conn = self.conn()
        try:
            rows = self._platform_rows(conn)
        finally:
            conn.close()
        platforms = []
        for plat in rows:
            plat["enabled"] = bool(plat["enabled"])
            plat["created_at"] = iso_from_ms(plat["created_at_ms"])
            if live:
                plat["live"] = self._platform_live(plat)
            platforms.append(plat)
        return {"platforms": platforms}

    def _platform_live(self, plat: dict[str, Any]) -> dict[str, Any]:
        try:
            listings = self.gateway.get_state(plat["base_url"], plat["id"])
            return {"reachable": True, "listings": listings,
                    "playable_count": sum(1 for l in listings if l.get("playable"))}
        except PlatformTransportError as exc:
            return {"reachable": False, "error": str(exc), "listings": []}

    def _base_url(self, conn, platform_id: str) -> str:
        row = conn.execute("SELECT base_url FROM distribution_platforms WHERE id=?",
                           (platform_id,)).fetchone()
        if row is None:
            raise NotFoundError("distribution_platform", platform_id)
        return row["base_url"]

    def _read_slot_live(self, show_id: str, territory: str) -> dict[str, Any]:
        """读取所有已登记平台在该槽位的实际状态；联络失败逐平台记录。"""
        conn = self.conn()
        try:
            platforms = [p for p in self._platform_rows(conn) if p["enabled"]]
        finally:
            conn.close()
        listings: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for plat in platforms:
            try:
                rows = self.gateway.get_state(plat["base_url"], plat["id"], show_id, territory)
                listings.extend(rows)
            except PlatformTransportError as exc:
                errors.append({"platform_id": plat["id"], "error": str(exc)})
        playable = [l for l in listings if l.get("playable")]
        return {"show_id": show_id, "territory": normalize_territory(territory),
                "listings": listings, "playable": playable, "errors": errors,
                "exclusive_ok": len(playable) <= 1}

    # ---------- compliance / adopted licenses ----------

    def _license_snapshot_conn(self, conn, license_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
        if row is None:
            raise NotFoundError("license", license_id)
        lic = dict(row)
        lic["territories"] = [r["territory_code"] for r in conn.execute(
            "SELECT territory_code FROM license_territories WHERE license_id=? ORDER BY territory_code",
            (license_id,))]
        lic["valid_from"] = iso_from_ms(lic["valid_from_ms"])
        lic["valid_to"] = iso_from_ms(lic["valid_to_ms"])
        lic["revoked_at"] = iso_from_ms(lic.get("revoked_at_ms"))
        lic["immediate_stop_ruling"] = bool(lic["immediate_stop_ruling"])
        return lic

    def _build_adopted(self, conn, report: dict[str, Any]) -> list[dict[str, Any]]:
        adopted: list[dict[str, Any]] = []
        for segment in report.get("segments", []):
            for item in segment.get("items", []):
                license_id = item.get("auto_license_id")
                if not license_id:
                    raise RightsViolationError(report)
                adopted.append({
                    "segment_position": segment.get("position"),
                    "item_ref": item.get("item_ref"),
                    "item_id": item.get("item_id"),
                    "clip_id": item.get("clip_id"),
                    "source_start_ms": item.get("source_start_ms"),
                    "source_end_ms": item.get("source_end_ms"),
                    "license_id": license_id,
                    "license": self._license_snapshot_conn(conn, license_id),
                })
        return adopted

    def _recheck_target(self, conn, req: dict[str, Any], now: int) -> dict[str, Any]:
        version_payload = self._version_payload_conn(conn, req["version_id"])
        report = evaluate_payload(conn, version_payload, req["territory"], now,
                                  req["play_deadline_ms"])
        return report

    @staticmethod
    def _version_payload_conn(conn, version_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
        if row is None:
            raise NotFoundError("version", version_id)
        detail = dict(row)
        segments = []
        for srow in conn.execute(
                "SELECT * FROM version_segments WHERE version_id=? ORDER BY position", (version_id,)):
            segment = dict(srow)
            segment["items"] = [dict(i) for i in conn.execute(
                "SELECT * FROM version_segment_items WHERE segment_id=? ORDER BY layer, rowid",
                (segment["id"],))]
            segments.append(segment)
        detail["segments"] = segments
        return normalize_version_payload(detail)

    # ---------- events ----------

    def _add_event(self, conn, *, request_id: str | None = None, ruling_id: str | None = None,
                   at_ms: int, event_type: str, message: str = "", detail: dict[str, Any] | None = None) -> None:
        conn.execute(
            """INSERT INTO distribution_events
               (id,request_id,ruling_id,at_ms,event_type,message,detail_json)
               VALUES(?,?,?,?,?,?,?)""",
            (new_id("dev"), request_id, ruling_id, at_ms, event_type, message, _dumps(detail or {})))

    def _events_for(self, conn, *, request_id: str | None = None,
                    ruling_id: str | None = None) -> list[dict[str, Any]]:
        if request_id:
            rows = conn.execute(
                "SELECT * FROM distribution_events WHERE request_id=? ORDER BY at_ms, rowid",
                (request_id,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM distribution_events WHERE ruling_id=? ORDER BY at_ms, rowid",
                (ruling_id,)).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["at"] = iso_from_ms(event["at_ms"])
            event["detail"] = _loads(event.pop("detail_json", "{}"))
            events.append(event)
        return events

    # ---------- submit ----------

    @staticmethod
    def _idempotency_hash(show_id: str, territory: str, target_platform_id: str,
                          version_id: str, deadline_ms: int) -> str:
        canonical = _dumps({
            "show_id": show_id, "territory": territory,
            "target_platform_id": target_platform_id, "version_id": version_id,
            "play_deadline_ms": int(deadline_ms),
        })
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def submit_request(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if not isinstance(payload, dict):
            raise ValidationError("request body must be a JSON object")
        request_id = str(payload.get("id") or "").strip()
        if not request_id:
            raise ValidationError("distribution request id (编号) is required")
        show_id = str(payload.get("show_id") or "").strip()
        target_pid = str(payload.get("target_platform_id") or "").strip()
        version_id = str(payload.get("version_id") or "").strip()
        if not show_id or not target_pid or not version_id:
            raise ValidationError("show_id, territory, target_platform_id, version_id are required")
        territory = normalize_territory(payload.get("territory"))
        deadline = parse_time(payload.get("play_deadline_at",
                              payload.get("play_deadline_ms", payload.get("play_deadline"))))
        if deadline is None:
            raise ValidationError("play_deadline_at (播放截止时刻) is required")
        deadline = int(deadline)
        now = self._now()
        if deadline <= now:
            raise ValidationError(
                "play deadline is already reached; a target beyond the distribution deadline "
                "cannot be listed")
        reason = str(payload.get("reason") or "")
        idem_hash = self._idempotency_hash(show_id, territory, target_pid, version_id, deadline)

        conn = self.conn()
        try:
            existing = conn.execute("SELECT * FROM distribution_requests WHERE id=?",
                                    (request_id,)).fetchone()
            if existing is not None:
                if existing["idempotency_hash"] != idem_hash:
                    raise ApiError(
                        409, "REQUEST_ID_REUSED",
                        f"request id {request_id!r} was already submitted with different parameters; "
                        "same id may only replay the original request",
                        {"existing": self._request_summary_row(dict(existing))})
                return self.get_request(request_id), False
            show = conn.execute("SELECT id FROM shows WHERE id=?", (show_id,)).fetchone()
            if show is None:
                raise NotFoundError("show", show_id)
            platform = conn.execute("SELECT * FROM distribution_platforms WHERE id=?",
                                    (target_pid,)).fetchone()
            if platform is None:
                raise NotFoundError("distribution_platform", target_pid)
            if not platform["enabled"]:
                raise ValidationError(f"platform {target_pid!r} is disabled")
            version = conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
            if version is None:
                raise NotFoundError("version", version_id)
            if version["show_id"] != show_id:
                raise ValidationError("version does not belong to show_id")
            version_payload = self._version_payload_conn(conn, version_id)
            report = evaluate_payload(conn, version_payload, territory, now, deadline)
            if not report["ok"]:
                raise RightsViolationError(report)
            adopted = self._build_adopted(conn, report)
        finally:
            conn.close()

        # 合作方侧实际可播状态独立读取（不在数据库事务内调用外部平台）。
        slot = self._read_slot_live(show_id, territory)
        if slot["errors"]:
            raise ApiError(503, "PLATFORM_UNREACHABLE",
                           "one or more partner platforms could not be contacted while "
                           "determining the current exclusive platform; retry the same request",
                           {"errors": slot["errors"]})
        playable = slot["playable"]
        if len(playable) > 1:
            raise ApiError(
                409, "EXCLUSIVITY_VIOLATION",
                f"show {show_id} in {territory} is currently playable on more than one platform; "
                "exclusive distribution allows at most one",
                {"playable": playable})
        if playable:
            current = playable[0]
            current_pid = current["platform_id"]
            current_key = current["listing_key"]
            current_licenses = list(current.get("license_ids") or [])
            kind = "handover"
            if current_pid == target_pid:
                raise ApiError(
                    409, "TARGET_SAME_AS_CURRENT",
                    f"target platform {target_pid} is already the platform actually playing "
                    f"this show in {territory}; a switch target must differ from the current platform",
                    {"current_platform_id": current_pid, "listing": current})
        else:
            current_pid = None
            current_key = slot_key(show_id, territory)
            current_licenses = []
            kind = "first_launch"

        replayed = False
        try:
            with self._transaction() as conn:
                race = conn.execute("SELECT idempotency_hash FROM distribution_requests WHERE id=?",
                                    (request_id,)).fetchone()
                if race is not None:
                    if race["idempotency_hash"] != idem_hash:
                        raise ApiError(409, "REQUEST_ID_REUSED",
                                       f"request id {request_id!r} is used with different parameters")
                    replayed = True
                else:
                    active = conn.execute(
                        """SELECT id FROM distribution_requests
                           WHERE show_id=? AND territory=? AND status='in_progress'""",
                        (show_id, territory)).fetchone()
                    if active is not None:
                        raise ApiError(
                            409, "ACTIVE_DISTRIBUTION_EXISTS",
                            f"an unfinished distribution request {active['id']!r} already exists for "
                            f"{show_id}/{territory}; finish or cancel it before accepting another",
                            {"active_request_id": active["id"]})
                    conn.execute(
                        """INSERT INTO distribution_requests
                           (id,idempotency_hash,show_id,territory,target_platform_id,version_id,
                            play_deadline_ms,reason,kind,status,phase,current_platform_id,
                            current_listing_key,current_license_ids_json,compliance_report_json,
                            adopted_licenses_json,last_recheck_json,cancel_reason,terminated_reason,
                            termination_detail_json,created_at_ms,updated_at_ms,finished_at_ms)
                           VALUES(?,?,?,?,?,?,?,?,?, 'in_progress', ?, ?,?,?,?,?,?, '','','{}', ?,?,NULL)""",
                        (request_id, idem_hash, show_id, territory, target_pid, version_id, deadline,
                         reason, kind, "submitted", current_pid, current_key, _dumps(current_licenses),
                         _dumps(report), _dumps(adopted), _dumps({"ok": True, "at_ms": now}), now, now))
                    self._add_event(
                        conn, request_id=request_id, at_ms=now, event_type="submitted",
                        message=("受理首次上线" if kind == "first_launch" else "受理跨平台换台"),
                        detail={"kind": kind, "current_platform_id": current_pid,
                                "current_listing_key": current_key,
                                "target_platform_id": target_pid, "version_id": version_id,
                                "play_deadline_ms": deadline,
                                "adopted_license_ids": [a["license_id"] for a in adopted],
                                "current_license_ids": current_licenses,
                                "compliance_ok": True})
        except ApiError:
            raise
        except Exception as exc:
            if type(exc).__name__ == "IntegrityError":
                raise ApiError(409, "ACTIVE_DISTRIBUTION_EXISTS",
                               "another active distribution request for this show+territory "
                               "was accepted concurrently") from exc
            raise
        return self.get_request(request_id), not replayed

    # ---------- assembly / reads ----------

    def _request_summary_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"id": row["id"], "status": row["status"], "phase": row["phase"],
                "show_id": row["show_id"], "territory": row["territory"],
                "target_platform_id": row["target_platform_id"]}

    def list_requests(self) -> dict[str, Any]:
        conn = self.conn()
        try:
            rows = conn.execute(
                "SELECT * FROM distribution_requests ORDER BY created_at_ms DESC, id DESC").fetchall()
            result = []
            for row in rows:
                req = dict(row)
                open_n = conn.execute(
                    "SELECT COUNT(*) AS n FROM distribution_commands WHERE request_id=? "
                    "AND state NOT IN ('confirmed','superseded')", (req["id"],)).fetchone()["n"]
                result.append({
                    "id": req["id"], "kind": req["kind"], "status": req["status"],
                    "phase": req["phase"], "show_id": req["show_id"],
                    "territory": req["territory"],
                    "current_platform_id": req["current_platform_id"],
                    "target_platform_id": req["target_platform_id"],
                    "version_id": req["version_id"],
                    "play_deadline": iso_from_ms(req["play_deadline_ms"]),
                    "play_deadline_ms": req["play_deadline_ms"],
                    "open_command_count": open_n,
                    "created_at": iso_from_ms(req["created_at_ms"]),
                    "updated_at": iso_from_ms(req["updated_at_ms"]),
                    "finished_at": iso_from_ms(req["finished_at_ms"]),
                    "terminated_reason": req["terminated_reason"],
                    "cancel_reason": req["cancel_reason"],
                })
            return {"requests": result}
        finally:
            conn.close()

    def _serialize_command(self, row) -> dict[str, Any]:
        cmd = dict(row)
        cmd["attempt_no"] = int(cmd["attempt_no"])
        cmd["attempts"] = int(cmd["attempts"])
        cmd["stale_ignored"] = bool(cmd["stale_ignored"])
        cmd["payload"] = _loads(cmd.pop("payload_json", "{}"))
        cmd["license_ids"] = _loads(cmd.pop("license_ids_json", "[]"))
        receipt = _loads(cmd.pop("receipt_json", "{}"))
        cmd["receipt"] = receipt if receipt else None
        for src, dst in (("created_at_ms", "created_at"),
                         ("dispatched_at_ms", "dispatched_at"),
                         ("receipt_at_ms", "receipt_at"),
                         ("confirmed_at_ms", "confirmed_at"),
                         ("updated_at_ms", "updated_at")):
            cmd[dst] = iso_from_ms(cmd.get(src)) if cmd.get(src) else None
        cmd["expected_playable"] = True if cmd["kind"] == "list" else False
        return cmd

    def get_request(self, request_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_requests WHERE id=?",
                               (request_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_request", request_id)
            req = dict(row)
            commands = [self._serialize_command(r) for r in conn.execute(
                "SELECT * FROM distribution_commands WHERE request_id=? ORDER BY attempt_no, created_at_ms, rowid",
                (request_id,)).fetchall()]
            events = self._events_for(conn, request_id=request_id)
            platforms = {p["id"]: p for p in self._platform_rows(conn)}
        finally:
            conn.close()

        adopted = _loads(req.pop("adopted_licenses_json", "[]"))
        report = _loads(req.pop("compliance_report_json", "{}"))
        recheck = _loads(req.pop("last_recheck_json", "{}"))
        termination_detail = _loads(req.pop("termination_detail_json", "{}"))
        current_licenses = _loads(req.pop("current_license_ids_json", "[]"))
        req["created_at"] = iso_from_ms(req["created_at_ms"])
        req["updated_at"] = iso_from_ms(req["updated_at_ms"])
        req["finished_at"] = iso_from_ms(req["finished_at_ms"])
        req["play_deadline"] = iso_from_ms(req["play_deadline_ms"])
        req["adopted_licenses"] = adopted
        req["adopted_license_ids"] = sorted({a["license_id"] for a in adopted})
        req["current_license_ids"] = current_licenses
        req["compliance_report_summary"] = {
            "ok": report.get("ok"), "territory": report.get("territory"),
            "violations": report.get("violations", []),
            "required_coverage": report.get("required_coverage", []),
            "as_of": report.get("as_of"), "rights_deadline": report.get("rights_deadline"),
        }
        req["last_recheck"] = recheck
        req["termination_detail"] = termination_detail
        req["commands"] = commands
        req["events"] = events
        req["platforms"] = {pid: {"name": p["name"], "base_url": p["base_url"],
                                  "enabled": bool(p["enabled"])} for pid, p in platforms.items()}

        # 实际已确认的上下架事实（以服务端确认时刻为准）。
        confirmations = []
        for cmd in commands:
            if cmd["state"] == "confirmed":
                confirmations.append({
                    "stage": ("target_list" if cmd["kind"] == "list"
                              else "old_delist" if cmd["request_id"] == request_id else "ruling_delist"),
                    "command_id": cmd["command_id"], "platform_id": cmd["platform_id"],
                    "listing_key": cmd["listing_key"], "kind": cmd["kind"],
                    "fence_seq": cmd["fence_seq"], "confirmed_at": cmd["confirmed_at"],
                    "observed_listing": (cmd.get("receipt") or {}).get("listing"),
                })
        req["confirmations"] = confirmations

        pending = []
        for cmd in commands:
            if cmd["state"] in OPEN_COMMAND_STATES or cmd["state"] in ("rejected", "superseded"):
                pending.append({
                    "command_id": cmd["command_id"], "platform_id": cmd["platform_id"],
                    "listing_key": cmd["listing_key"], "kind": cmd["kind"],
                    "state": cmd["state"], "attempts": cmd["attempts"],
                    "last_error": cmd["last_error"], "stale_ignored": cmd["stale_ignored"],
                    "updated_at": cmd["updated_at"],
                    "needs": ("poll_receipt" if cmd["state"] in ("in_flight", "awaiting_receipt",
                                                                 "receipted")
                              else "dispatch" if cmd["state"] == "planned"
                              else "new_attempt" if cmd["state"] == "rejected"
                              else "none"),
                })
        req["pending_verification"] = pending

        live = self._read_slot_live(req["show_id"], req["territory"])
        req["live_slot_state"] = live
        req["exclusivity"] = {
            "playable_count": len(live["playable"]),
            "playable": [{"platform_id": l["platform_id"], "listing_key": l["listing_key"],
                          "version_id": l.get("version_id"),
                          "license_ids": l.get("license_ids", [])} for l in live["playable"]],
            "ok": live["exclusive_ok"],
            "platform_errors": live["errors"],
        }
        return req

    # ---------- command dispatch / receipt application ----------

    def _find_command_row(self, conn, db_id: str):
        return conn.execute("SELECT * FROM distribution_commands WHERE id=?", (db_id,)).fetchone()

    def _insert_command(self, *, scope_request_id: str | None, scope_ruling_id: str | None,
                        platform_id: str, listing_key: str, kind: str, payload: dict[str, Any],
                        license_ids: list[str], attempt_no: int) -> dict[str, Any]:
        now = self._now()
        if scope_request_id:
            # 一个请求只有一个旧下架目标与一个目标上架，阶段+尝试号即可唯一。
            command_id = f"CMD-{scope_request_id}-{kind.upper()}-A{attempt_no}"
        else:
            # 裁定案可能同时对多个平台/槽位下发下架，command_id 必须含槽位指纹。
            key_fingerprint = hashlib.sha1(
                f"{platform_id}\x1f{listing_key}".encode("utf-8")).hexdigest()[:8]
            command_id = (f"CMD-{scope_ruling_id}-{kind.upper()}-"
                          f"{platform_id}-{key_fingerprint}-A{attempt_no}")
        with self._transaction() as conn:
            fence = int(conn.execute(
                "SELECT COALESCE(MAX(fence_seq),0)+1 AS f FROM distribution_commands "
                "WHERE platform_id=? AND listing_key=?", (platform_id, listing_key)).fetchone()["f"])
            payload = dict(payload)
            payload.update({"command_id": command_id, "fence_seq": fence,
                            "platform_id": platform_id, "listing_key": listing_key,
                            "kind": kind, "issued_at_ms": now,
                            "license_ids": list(license_ids)})
            db_id = new_id("dcmd")
            conn.execute(
                """INSERT INTO distribution_commands
                   (id,command_id,request_id,ruling_id,platform_id,listing_key,kind,fence_seq,
                    attempt_no,payload_json,license_ids_json,state,attempts,last_error,receipt_json,
                    receipt_status,stale_ignored,created_at_ms,dispatched_at_ms,receipt_at_ms,
                    confirmed_at_ms,updated_at_ms)
                   VALUES(?,?,?,?,?,?,?,?,?, ?,?,'planned',0,'','{}','',0,?,NULL,NULL,NULL,?)""",
                (db_id, command_id, scope_request_id, scope_ruling_id, platform_id, listing_key,
                 kind, fence, attempt_no, _dumps(payload), _dumps(license_ids), now, now))
            row = conn.execute("SELECT * FROM distribution_commands WHERE id=?", (db_id,)).fetchone()
            return self._serialize_command(row)

    def _latest_stage_command(self, conn, *, request_id: str | None = None,
                              ruling_id: str | None = None, platform_id: str,
                              listing_key: str, kind: str) -> dict[str, Any] | None:
        sql = ("SELECT * FROM distribution_commands WHERE platform_id=? AND listing_key=? AND kind=?")
        params: list[Any] = [platform_id, listing_key, kind]
        if request_id is not None:
            sql += " AND request_id=?"
            params.append(request_id)
        if ruling_id is not None:
            sql += " AND ruling_id=?"
            params.append(ruling_id)
        sql += " ORDER BY attempt_no DESC, created_at_ms DESC, rowid DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return self._serialize_command(row) if row else None

    def _update_command_state(self, db_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at_ms"] = self._now()
        sets = ", ".join(f"{k}=?" for k in fields)
        values = list(fields.values()) + [db_id]
        with self._transaction() as conn:
            conn.execute(f"UPDATE distribution_commands SET {sets} WHERE id=?", values)

    def _observe_command(self, cmd: dict[str, Any]) -> None:
        """轮询平台回执；若无回执则（幂等）重发指令。结果落库。"""
        conn = self.conn()
        try:
            base_url = self._base_url(conn, cmd["platform_id"])
        finally:
            conn.close()
        try:
            polled = self.gateway.get_command(base_url, cmd["platform_id"], cmd["command_id"])
        except PlatformTransportError as exc:
            self._update_command_state(cmd["id"], state="in_flight", last_error=str(exc),
                                       attempts=cmd["attempts"] + 1)
            return
        if polled and polled.get("receipt"):
            self._apply_receipt(cmd, polled["receipt"], source="poll")
            return
        # 平台没有回执（延迟执行中或指令从未到达）：用同一 command_id 幂等下发。
        self._dispatch_command(cmd, base_url)

    def _dispatch_command(self, cmd: dict[str, Any], base_url: str | None = None) -> None:
        if base_url is None:
            conn = self.conn()
            try:
                base_url = self._base_url(conn, cmd["platform_id"])
            finally:
                conn.close()
        now = self._now()
        self._update_command_state(cmd["id"], state="in_flight", dispatched_at_ms=now,
                                    attempts=cmd["attempts"] + 1, last_error="")
        try:
            envelope = self.gateway.post_command(base_url, cmd["platform_id"], cmd["payload"])
        except PlatformTransportError as exc:
            # 可能是离线/未发出，也可能是已执行但回执响应丢失——下一轮轮询区分。
            self._update_command_state(cmd["id"], state="in_flight", last_error=str(exc))
            return
        except PlatformProtocolError as exc:
            self._update_command_state(cmd["id"], state="in_flight", last_error=str(exc))
            return
        if envelope.get("outcome") == "pending":
            self._update_command_state(cmd["id"], state="awaiting_receipt",
                                       receipt_json=_dumps({"pending": True,
                                                            "at_ms": now}),
                                       receipt_status="pending")
            return
        receipt = envelope.get("receipt")
        if receipt:
            self._apply_receipt(cmd, receipt, source="response")

    def _is_stale_receipt(self, conn, cmd: dict[str, Any], receipt: dict[str, Any]) -> bool:
        """服务端栅栏：同槽位已有更高 fence 的指令拿到执行回执，则本回执是旧指令。"""
        if str(receipt.get("status")) == "stale":
            return True
        row = conn.execute(
            """SELECT MAX(fence_seq) AS max_fence FROM distribution_commands
               WHERE platform_id=? AND listing_key=? AND fence_seq>?
                 AND receipt_status IN ('executed','stale')""",
            (cmd["platform_id"], cmd["listing_key"], int(cmd["fence_seq"]))).fetchone()
        return bool(row and row["max_fence"] is not None)

    def _apply_receipt(self, cmd: dict[str, Any], receipt: dict[str, Any],
                       source: str = "poll") -> dict[str, Any]:
        now = self._now()
        receipt = dict(receipt)
        receipt["applied_source"] = source
        with self._transaction() as conn:
            fresh = conn.execute("SELECT * FROM distribution_commands WHERE id=?",
                                 (cmd["id"],)).fetchone()
            if fresh is None:
                raise NotFoundError("distribution_command", cmd["id"])
            fresh = dict(fresh)
            old_receipt = _loads(fresh.get("receipt_json", "{}"))
            if old_receipt.get("receipt_id") and old_receipt.get("receipt_id") == receipt.get("receipt_id"):
                return self._serialize_command(fresh)
            stale = self._is_stale_receipt(conn, self._serialize_command(fresh), receipt)
            if stale:
                conn.execute(
                    """UPDATE distribution_commands SET state='superseded', receipt_json=?,
                       receipt_status='stale', stale_ignored=1, receipt_at_ms=?, updated_at_ms=?
                       WHERE id=?""",
                    (_dumps(receipt), now, now, cmd["id"]))
                scope = fresh["request_id"] or fresh["ruling_id"]
                self._add_event(
                    conn, request_id=fresh["request_id"], ruling_id=fresh["ruling_id"],
                    at_ms=now, event_type="stale_receipt_ignored",
                    message=(f"迟到的旧回执 {receipt.get('command_id')}（fence={fresh['fence_seq']}）"
                             "被栅栏拦截，不改变已确认状态"),
                    detail={"command_id": fresh["command_id"], "fence_seq": fresh["fence_seq"],
                            "newer_fence_exists": True, "source": source, "scope": scope})
                return self._serialize_command(
                    conn.execute("SELECT * FROM distribution_commands WHERE id=?",
                                 (cmd["id"],)).fetchone())
            status = str(receipt.get("status") or "executed")
            if status == "rejected":
                conn.execute(
                    """UPDATE distribution_commands SET state='rejected', receipt_json=?,
                       receipt_status='rejected', receipt_at_ms=?, updated_at_ms=? WHERE id=?""",
                    (_dumps(receipt), now, now, cmd["id"]))
                self._add_event(
                    conn, request_id=fresh["request_id"], ruling_id=fresh["ruling_id"],
                    at_ms=now, event_type="command_rejected",
                    message=f"平台拒绝指令 {fresh['command_id']}: {receipt.get('reason','')}",
                    detail={"command_id": fresh["command_id"], "reason": receipt.get("reason"),
                            "source": source})
                return self._serialize_command(
                    conn.execute("SELECT * FROM distribution_commands WHERE id=?",
                                 (cmd["id"],)).fetchone())
            # executed：先落 receipted，再用平台独立提交的实际可播状态决定 confirmed。
            conn.execute(
                """UPDATE distribution_commands SET state='receipted', receipt_json=?,
                   receipt_status='executed', receipt_at_ms=?, updated_at_ms=? WHERE id=?""",
                (_dumps(receipt), now, now, cmd["id"]))
            self._add_event(
                conn, request_id=fresh["request_id"], ruling_id=fresh["ruling_id"],
                at_ms=now, event_type="receipt_received",
                message=f"收到平台回执 {fresh['command_id']}（{status}，来源 {source}）",
                detail={"command_id": fresh["command_id"], "source": source,
                        "listing": receipt.get("listing")})
            updated = self._serialize_command(
                conn.execute("SELECT * FROM distribution_commands WHERE id=?",
                             (cmd["id"],)).fetchone())

        self._confirm_from_actual_state(updated, receipt)
        return self.get_command_dict(cmd["id"])

    def get_command_dict(self, db_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_commands WHERE id=?", (db_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_command", db_id)
            return self._serialize_command(row)
        finally:
            conn.close()

    def _confirm_from_actual_state(self, cmd: dict[str, Any], receipt: dict[str, Any]) -> None:
        """回执之外，再核对平台独立提交的 playable 实际状态。"""
        expected_playable = cmd["kind"] == "list"
        conn = self.conn()
        try:
            base_url = self._base_url(conn, cmd["platform_id"])
        finally:
            conn.close()
        try:
            listings = self.gateway.get_state(base_url, cmd["platform_id"],
                                              None, None)
        except PlatformTransportError as exc:
            self._update_command_state(cmd["id"], last_error=f"state verify failed: {exc}")
            return
        listing = next((l for l in listings if l["listing_key"] == cmd["listing_key"]), None)
        observed_playable = bool(listing and listing.get("playable"))
        matches = (observed_playable == expected_playable)
        if not matches:
            self._update_command_state(
                cmd["id"],
                last_error=(f"receipt says executed but actual playable={observed_playable} "
                            f"expected {expected_playable}; awaiting independent state submission"))
            return
        now = self._now()
        with self._transaction() as conn:
            conn.execute(
                "UPDATE distribution_commands SET state='confirmed', confirmed_at_ms=?, "
                "last_error='', updated_at_ms=? WHERE id=?", (now, now, cmd["id"]))
            self._add_event(
                conn, request_id=cmd.get("request_id"), ruling_id=cmd.get("ruling_id"),
                at_ms=now, event_type="command_confirmed",
                message=(f"{'上架' if expected_playable else '下架'}已由平台实际状态确认："
                         f"{cmd['command_id']} playable={observed_playable}"),
                detail={"command_id": cmd["command_id"], "expected_playable": expected_playable,
                        "observed": listing, "receipt_id": receipt.get("receipt_id")})

    def ingest_receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收合作方回执的回调/人工重送信封（也可直接重送 mock 回执 JSON）。"""
        if not isinstance(payload, dict):
            raise ValidationError("receipt body must be an object")
        receipt = payload.get("receipt") if isinstance(payload.get("receipt"), dict) else payload
        command_id = str(receipt.get("command_id") or payload.get("command_id") or "").strip()
        if not command_id:
            raise ValidationError("receipt requires command_id")
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_commands WHERE command_id=?",
                               (command_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_command", command_id)
            cmd = self._serialize_command(row)
        finally:
            conn.close()
        applied = self._apply_receipt(cmd, receipt, source="ingest")
        return {"command": applied, "request": (
            self.get_request(applied["request_id"]) if applied.get("request_id") else None),
            "ruling": (self.get_ruling(applied["ruling_id"]) if applied.get("ruling_id") else None)}

    # ---------- reconciliation sweep ----------

    def _get_command_by_command_id(self, command_id: str) -> dict[str, Any] | None:
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_commands WHERE command_id=?",
                               (command_id,)).fetchone()
            return self._serialize_command(row) if row else None
        finally:
            conn.close()

    def _reconcile_command(self, cmd: dict[str, Any]) -> None:
        if cmd["state"] in ("confirmed", "superseded", "rejected"):
            return
        if cmd["state"] == "receipted":
            # 回执已收到，但平台独立提交的 playable 状态可能刚刚才到位：重新核对。
            self._confirm_from_actual_state(cmd, cmd.get("receipt") or {})
            return
        self._observe_command(cmd)

    def reconcile_all_commands(self) -> dict[str, int]:
        conn = self.conn()
        try:
            rows = conn.execute(
                "SELECT * FROM distribution_commands WHERE state IN ('planned','in_flight',"
                "'awaiting_receipt','receipted') ORDER BY created_at_ms").fetchall()
            cmds = [self._serialize_command(r) for r in rows]
        finally:
            conn.close()
        for cmd in cmds:
            self._reconcile_command(cmd)
        return {"reconciled": len(cmds)}

    def _reconcile_request_commands(self, request_id: str) -> None:
        conn = self.conn()
        try:
            rows = conn.execute(
                "SELECT * FROM distribution_commands WHERE request_id=? AND state IN "
                "('planned','in_flight','awaiting_receipt','receipted') ORDER BY created_at_ms",
                (request_id,)).fetchall()
            cmds = [self._serialize_command(r) for r in rows]
        finally:
            conn.close()
        for cmd in cmds:
            self._reconcile_command(cmd)

    # ---------- request lifecycle / drive ----------

    def cancel_request(self, request_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        reason = str(payload.get("reason") or "发行请求普通撤销")
        now = self._now()
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM distribution_requests WHERE id=?",
                               (request_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_request", request_id)
            req = dict(row)
            if req["status"] != "in_progress":
                raise ConflictError(
                    f"request {request_id} is already {req['status']}; cancellation only applies "
                    "to in-progress requests")
            conn.execute(
                """UPDATE distribution_requests SET status='cancelled', phase='cancelled',
                   cancel_reason=?, updated_at_ms=?, finished_at_ms=? WHERE id=?""",
                (reason, now, now, request_id))
            self._add_event(
                conn, request_id=request_id, at_ms=now, event_type="request_cancelled",
                message="普通撤销发行请求：不要求撤下已在播版本；已交办指令继续核对，迟到回执不得转为成功",
                detail={"reason": reason,
                        "policy": "ordinary_cancel_keeps_playing_versions_and_reconciles_commands"})
        return self.get_request(request_id)

    def _terminate_request(self, conn, req: dict[str, Any], reason_code: str,
                           report: dict[str, Any] | None, now: int) -> None:
        old_cmd = None
        old_ordered = False
        if req["kind"] == "handover" and req.get("current_platform_id"):
            old_cmd = self._latest_stage_command(
                conn, request_id=req["id"], platform_id=req["current_platform_id"],
                listing_key=req["current_listing_key"], kind="delist")
            old_ordered = old_cmd is not None
        codes = []
        if report is not None:
            codes = sorted({v.get("code") for v in report.get("violations", []) if v.get("code")})
        detail = {
            "reason_code": reason_code,
            "violation_codes": codes,
            "old_delist_ordered": old_ordered,
            "old_delist_command_id": (old_cmd or {}).get("command_id"),
            "old_version_policy": (
                "takedown_not_ordered_compliant_old_version_may_remain_playing"
                if not old_ordered else
                "takedown_already_ordered_continue_verification_no_automatic_restore"),
        }
        conn.execute(
            """UPDATE distribution_requests SET status='terminated', phase=?, terminated_reason=?,
               termination_detail_json=?, updated_at_ms=?, finished_at_ms=? WHERE id=?""",
            (f"terminated:{reason_code}", reason_code, _dumps(detail), now, now, req["id"]))
        self._add_event(
            conn, request_id=req["id"], at_ms=now, event_type="request_terminated",
            message=(f"交接因 {reason_code} 终止；"
                     + ("旧版下架尚未交办，合规旧版保留" if not old_ordered
                        else "旧版下架已交办，继续核对且不自动恢复")),
            detail=detail)

    def advance_request(self, request_id: str) -> dict[str, Any]:
        """执行一次推进：核对在途指令 → 重新核实目标授权 → 推进下一阶段。"""
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_requests WHERE id=?",
                               (request_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_request", request_id)
            req = dict(row)
        finally:
            conn.close()

        # 1) 无论请求是否已终结，都先核对其在途指令（撤销/终止后仍要核实）。
        self._reconcile_request_commands(request_id)

        if req["status"] != "in_progress":
            return self.get_request(request_id)

        now = self._now()
        conn = self.conn()
        try:
            req = dict(conn.execute("SELECT * FROM distribution_requests WHERE id=?",
                                    (request_id,)).fetchone())
            # 2) 截止时刻护栏：超过发行截止的目标不能上线。
            if now >= int(req["play_deadline_ms"]):
                self._terminate_request(conn, req, "play_deadline_exceeded", None, now)
                conn.commit()
                return self.get_request(request_id)
            # 3) 目标授权重新核实（沿用同一套合规规则）。
            report = self._recheck_target(conn, req, now)
            recheck_summary = {"at_ms": now, "at": iso_from_ms(now), "ok": report["ok"],
                                "violation_codes": sorted({v.get("code") for v in report.get("violations", [])})}
            conn.execute("UPDATE distribution_requests SET last_recheck_json=?, updated_at_ms=? WHERE id=?",
                         (_dumps(recheck_summary), now, request_id))
            if not report["ok"]:
                codes = recheck_summary["violation_codes"]
                reason = ("target_license_invalid"
                          if any(c in LICENSE_INVALID_CODES for c in codes)
                          else "target_compliance_lost")
                self._terminate_request(conn, req, reason, report, now)
                conn.commit()
                return self.get_request(request_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        # 4) 阶段推进（外部平台调用在事务外）。
        self._progress_stage(request_id)
        return self.get_request(request_id)

    def _progress_stage(self, request_id: str) -> None:
        conn = self.conn()
        try:
            req = dict(conn.execute("SELECT * FROM distribution_requests WHERE id=?",
                                    (request_id,)).fetchone())
            if req["status"] != "in_progress":
                return
            now = self._now()
            show_id, territory = req["show_id"], req["territory"]
            target_key = slot_key(show_id, territory)

            if req["kind"] == "handover" and req.get("current_platform_id"):
                cur_pid = req["current_platform_id"]
                cur_key = req["current_listing_key"] or target_key
                old_cmd = self._latest_stage_command(
                    conn, request_id=request_id, platform_id=cur_pid,
                    listing_key=cur_key, kind="delist")
                if old_cmd is None or old_cmd["state"] == "rejected":
                    attempt = (old_cmd["attempt_no"] + 1) if old_cmd else 1
                    payload = {
                        "show_id": show_id, "territory": territory,
                        "version_id": req["version_id"],
                        "play_deadline_ms": int(req["play_deadline_ms"]),
                        "reason": req["reason"] or "distribution handover: delist old exclusive version",
                        "stage": "old_delist",
                    }
                    cmd = self._insert_command(
                        scope_request_id=request_id, scope_ruling_id=None,
                        platform_id=cur_pid, listing_key=cur_key, kind="delist",
                        payload=payload,
                        license_ids=_loads(req["current_license_ids_json"], []),
                        attempt_no=attempt)
                    # 数据库意图已持久化；外部平台调用在连接事务之外进行。
                    self._dispatch_command(cmd)
                    self._set_phase(request_id, "old_delist_pending")
                    return
                if old_cmd["state"] != "confirmed":
                    self._set_phase(request_id, "old_delist_pending")
                    return
                # 旧版已确认下架 → 进入目标上架阶段。

            list_cmd = self._latest_stage_command(
                conn, request_id=request_id, platform_id=req["target_platform_id"],
                listing_key=target_key, kind="list")
            if list_cmd is None or list_cmd["state"] == "rejected":
                attempt = (list_cmd["attempt_no"] + 1) if list_cmd else 1
                adopted = _loads(req["adopted_licenses_json"], [])
                license_ids = sorted({a["license_id"] for a in adopted})
                payload = {
                    "show_id": show_id, "territory": territory,
                    "version_id": req["version_id"],
                    "play_deadline_ms": int(req["play_deadline_ms"]),
                    "reason": req["reason"] or "distribution handover/first launch: list target edit",
                    "stage": "target_list",
                    "adopted_licenses": adopted,
                    "reverified_at_ms": now,
                }
                cmd = self._insert_command(
                    scope_request_id=request_id, scope_ruling_id=None,
                    platform_id=req["target_platform_id"], listing_key=target_key, kind="list",
                    payload=payload, license_ids=license_ids, attempt_no=attempt)
                # 交办上架时，实际采用的许可已固化在指令 payload 与请求 adopted_licenses 中。
                self._dispatch_command(cmd)
                self._set_phase(request_id, "target_list_pending")
                return

            if list_cmd["state"] != "confirmed":
                self._set_phase(request_id, "target_list_pending")
                return

            # 目标指令已确认（回执+实际可播）；完成前再做一次全槽位独家核对。
            live = self._read_slot_live(show_id, territory)
            target_hit = any(l["platform_id"] == req["target_platform_id"]
                             and l["listing_key"] == target_key and l.get("playable")
                             for l in live["playable"])
            old_hit = False
            if req["kind"] == "handover" and req.get("current_platform_id"):
                old_key = req["current_listing_key"] or target_key
                old_hit = any(l["platform_id"] == req["current_platform_id"]
                              and l["listing_key"] == old_key and l.get("playable")
                              for l in live["playable"])
            if target_hit and not old_hit and len(live["playable"]) == 1 and not live["errors"]:
                self._complete_request(request_id, list_cmd)
            else:
                self._set_phase(request_id, "target_list_pending")
        finally:
            conn.close()

    def _set_phase(self, request_id: str, phase: str) -> None:
        with self._transaction() as conn:
            req = conn.execute("SELECT phase FROM distribution_requests WHERE id=?",
                               (request_id,)).fetchone()
            if req and req["phase"] != phase:
                conn.execute("UPDATE distribution_requests SET phase=?, updated_at_ms=? WHERE id=?",
                             (phase, self._now(), request_id))

    def _complete_request(self, request_id: str, list_cmd: dict[str, Any]) -> None:
        now = self._now()
        with self._transaction() as conn:
            conn.execute(
                "UPDATE distribution_requests SET status='completed', phase='completed', "
                "updated_at_ms=?, finished_at_ms=? WHERE id=?", (now, now, request_id))
            self._add_event(
                conn, request_id=request_id, at_ms=now, event_type="handover_completed",
                message="目标平台实际可播且旧平台确认下架，独家交接完成",
                detail={"target_list_command": list_cmd["command_id"],
                        "confirmed_at": list_cmd.get("confirmed_at")})

    # ---------- immediate-stop rulings ----------

    def register_ruling_from_revocation(self, license_id: str, payload: dict[str, Any] | None = None,
                                        license_row: dict[str, Any] | None = None) -> dict[str, Any]:
        """许可被附立即停止裁定撤销后，建立发行侧追踪案并枚举目标。"""
        payload = payload or {}
        now = self._now()
        with self._transaction() as conn:
            lic = license_row
            if lic is None:
                row = conn.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
                if row is None:
                    raise NotFoundError("license", license_id)
                lic = dict(row)
            existing = conn.execute(
                "SELECT * FROM distribution_rulings WHERE license_id=? ORDER BY created_at_ms DESC LIMIT 1",
                (license_id,)).fetchone()
            if existing is not None:
                ruling_id = existing["id"]
            else:
                ruling_id = new_id("drl")
                conn.execute(
                    """INSERT INTO distribution_rulings
                       (id,license_id,ruling_reference,reason,status,created_at_ms,resolved_at_ms,
                        summary_json)
                       VALUES(?,?,?,?,'active',?,NULL,'{}')""",
                    (ruling_id, license_id,
                     str(payload.get("ruling_reference") or lic.get("ruling_reference") or ""),
                     str(payload.get("reason") or lic.get("revocation_reason") or "immediate stop ruling"),
                     now))
                self._add_event(conn, ruling_id=ruling_id, at_ms=now,
                                event_type="ruling_registered",
                                message=f"立即停止裁定 {lic.get('ruling_reference','')} 触发发行追踪",
                                detail={"license_id": license_id})
        self._discover_ruling_targets(ruling_id, license_id)
        return self.get_ruling(ruling_id)

    def register_ruling(self, payload: dict[str, Any]) -> dict[str, Any]:
        license_id = str(payload.get("license_id") or "").strip()
        if not license_id:
            raise ValidationError("license_id is required")
        conn = self.conn()
        try:
            lic = conn.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
            if lic is None:
                raise NotFoundError("license", license_id)
            if not lic["immediate_stop_ruling"] or lic["status"] != "revoked":
                raise ValidationError(
                    "ruling tracking requires a license revoked with immediate_stop_ruling=true; "
                    "call POST /api/licenses/{id}/revoke first")
        finally:
            conn.close()
        return self.register_ruling_from_revocation(
            license_id, {"ruling_reference": payload.get("ruling_reference"),
                         "reason": payload.get("reason")}, dict(lic))

    def _discover_ruling_targets(self, ruling_id: str, license_id: str) -> dict[str, int]:
        """枚举：使用该许可的实际在播版本 + 已交办但结果不明的上架指令。"""
        conn = self.conn()
        try:
            ruling = conn.execute("SELECT * FROM distribution_rulings WHERE id=?",
                                  (ruling_id,)).fetchone()
            if ruling is None:
                raise NotFoundError("distribution_ruling", ruling_id)
            platforms = [p for p in self._platform_rows(conn) if p["enabled"]]
        finally:
            conn.close()

        found: dict[tuple[str, str, str], dict[str, Any]] = {}

        def add(pid: str, key: str, *, show_id: str, territory: str, version_id: str,
                lic_ids: list[str], source_command_id: str, source_kind: str) -> None:
            if license_id not in lic_ids:
                return
            merge_key = (pid, key, source_command_id or "")
            if merge_key in found:
                return
            found[merge_key] = {
                "platform_id": pid, "listing_key": key, "show_id": show_id,
                "territory": territory, "version_id": version_id or "",
                "license_ids": sorted(set(lic_ids) | {license_id}),
                "source_command_id": source_command_id, "source_kind": source_kind,
            }

        # 1) 合作方实际状态中仍在播（playable=true）且使用该许可的版本。
        for plat in platforms:
            try:
                listings = self.gateway.get_state(plat["base_url"], plat["id"])
            except PlatformTransportError:
                continue
            for listing in listings:
                if not listing.get("playable"):
                    continue
                add(plat["id"], listing["listing_key"],
                    show_id=listing.get("show_id") or listing["listing_key"].split("::", 1)[0],
                    territory=listing.get("territory") or "",
                    version_id=listing.get("version_id") or "",
                    lic_ids=list(listing.get("license_ids") or []),
                    source_command_id="", source_kind="playable_listing")

        # 2) 我们已交办、引用该许可的 list 指令（含结果不明/回执未确认）。
        conn = self.conn()
        try:
            cmd_rows = conn.execute(
                "SELECT * FROM distribution_commands WHERE kind='list' ORDER BY created_at_ms").fetchall()
            for row in cmd_rows:
                cmd = self._serialize_command(row)
                lic_ids = list(cmd.get("license_ids") or [])
                payload_lic = [a.get("license_id") for a in
                               (cmd.get("payload") or {}).get("adopted_licenses", [])]
                lic_ids = sorted(set(lic_ids) | set(payload_lic))
                if license_id not in lic_ids:
                    continue
                if cmd["state"] in ("confirmed", "superseded"):
                    continue
                payload = cmd.get("payload") or {}
                add(cmd["platform_id"], cmd["listing_key"],
                    show_id=payload.get("show_id") or cmd["listing_key"].split("::", 1)[0],
                    territory=payload.get("territory") or "",
                    version_id=payload.get("version_id") or "",
                    lic_ids=lic_ids, source_command_id=cmd["command_id"],
                    source_kind="unknown_list_command")

            now = self._now()
            inserted = 0
            for target in found.values():
                exists = conn.execute(
                    """SELECT 1 FROM distribution_ruling_targets
                       WHERE ruling_id=? AND platform_id=? AND listing_key=? AND source_command_id=?""",
                    (ruling_id, target["platform_id"], target["listing_key"],
                     target["source_command_id"])).fetchone()
                if exists:
                    continue
                conn.execute(
                    """INSERT INTO distribution_ruling_targets
                       (id,ruling_id,platform_id,listing_key,show_id,territory,version_id,
                        license_ids_json,source_command_id,source_kind,target_state,
                        delist_command_db_id,detail_json,updated_at_ms)
                       VALUES(?,?,?,?,?,?,?,?,?,?,'tracking',NULL,'{}',?)""",
                    (new_id("drt"), ruling_id, target["platform_id"], target["listing_key"],
                     target["show_id"], target["territory"], target["version_id"],
                     _dumps(target["license_ids"]), target["source_command_id"],
                     target["source_kind"], now))
                inserted += 1
            conn.commit()
        finally:
            conn.close()
        return {"discovered": len(found), "inserted": inserted}

    def advance_ruling(self, ruling_id: str) -> dict[str, Any]:
        """推进裁定追踪案：为每个目标交办/核对下架，直到全部确认不可播。"""
        conn = self.conn()
        try:
            ruling = conn.execute("SELECT * FROM distribution_rulings WHERE id=?",
                                  (ruling_id,)).fetchone()
            if ruling is None:
                raise NotFoundError("distribution_ruling", ruling_id)
            targets = [dict(r) for r in conn.execute(
                "SELECT * FROM distribution_ruling_targets WHERE ruling_id=? ORDER BY id",
                (ruling_id,)).fetchall()]
        finally:
            conn.close()

        # 先核对与本案相关的全部在途指令（含来源上架指令与已交办下架）。
        self.reconcile_all_commands()

        for target in targets:
            self._advance_ruling_target(ruling_id, target)

        # 重新发现（可能有新出现的不明上架指令）并评估结案。
        self._discover_ruling_targets(ruling_id, ruling["license_id"])
        return self._maybe_resolve_ruling(ruling_id)

    def _advance_ruling_target(self, ruling_id: str, target_row: dict[str, Any]) -> None:
        target_id = target_row["id"]
        pid = target_row["platform_id"]
        key = target_row["listing_key"]

        # 先核对来源不明的上架指令：其迟到回执受栅栏保护，不会重新上架。
        if target_row.get("source_command_id"):
            source_cmd = self._get_command_by_command_id(target_row["source_command_id"])
            if source_cmd is not None and source_cmd["state"] in OPEN_COMMAND_STATES:
                self._reconcile_command(source_cmd)

        conn = self.conn()
        try:
            target = dict(conn.execute("SELECT * FROM distribution_ruling_targets WHERE id=?",
                                       (target_id,)).fetchone())
            delist_cmd = self._latest_stage_command(
                conn, ruling_id=ruling_id, platform_id=pid, listing_key=key, kind="delist")
            ruling_row = conn.execute(
                "SELECT license_id,ruling_reference FROM distribution_rulings WHERE id=?",
                (ruling_id,)).fetchone()
            license_id = ruling_row["license_id"]
            ruling_ref = ruling_row["ruling_reference"]
        finally:
            conn.close()

        if delist_cmd is None or delist_cmd["state"] == "rejected":
            attempt = (delist_cmd["attempt_no"] + 1) if delist_cmd else 1
            lic_ids = _loads(target["license_ids_json"], [])
            payload = {
                "show_id": target["show_id"], "territory": target["territory"],
                "version_id": target["version_id"],
                "reason": f"immediate stop ruling {ruling_ref or ruling_id}",
                "stage": "ruling_delist", "ruling_id": ruling_id,
                "license_id": license_id, "ruling_reference": ruling_ref,
            }
            cmd = self._insert_command(
                scope_request_id=None, scope_ruling_id=ruling_id,
                platform_id=pid, listing_key=key, kind="delist", payload=payload,
                license_ids=lic_ids, attempt_no=attempt)
            self._dispatch_command(cmd)
            with self._transaction() as c2:
                c2.execute(
                    "UPDATE distribution_ruling_targets SET delist_command_db_id=?, "
                    "target_state='delist_ordered', updated_at_ms=? WHERE id=?",
                    (cmd["id"], self._now(), target_id))
            return

        if delist_cmd["state"] in OPEN_COMMAND_STATES:
            self._reconcile_command(delist_cmd)
        delist = self.get_command_dict(delist_cmd["id"])

        source_known = True
        if target["source_command_id"]:
            src = self._get_command_by_command_id(target["source_command_id"])
            # receipted/confirmed/rejected/superseded 都说明上架指令已有结论；
            # 只有 planned/in_flight/awaiting_receipt 仍属“结果不明”。
            if src is not None and src["state"] in ("planned", "in_flight", "awaiting_receipt"):
                source_known = False

        if delist["state"] == "confirmed" and source_known:
            new_state = "confirmed_down"
        elif delist["state"] == "superseded":
            new_state = "confirmed_down"
        elif delist["state"] in ("receipted", "in_flight", "awaiting_receipt", "planned"):
            new_state = "reconciling"
        else:
            new_state = target["target_state"]
        with self._transaction() as conn:
            conn.execute(
                "UPDATE distribution_ruling_targets SET target_state=?, updated_at_ms=? WHERE id=?",
                (new_state, self._now(), target_id))

    def _maybe_resolve_ruling(self, ruling_id: str) -> dict[str, Any]:
        ruling = self.get_ruling(ruling_id)
        if ruling["status"] == "active" and ruling["targets"] and all(
                t["target_state"] == "confirmed_down" for t in ruling["targets"]):
            with self._transaction() as conn:
                conn.execute(
                    "UPDATE distribution_rulings SET status='resolved', resolved_at_ms=?, "
                    "summary_json=? WHERE id=?",
                    (self._now(), _dumps({
                        "target_count": len(ruling["targets"]),
                        "all_confirmed_not_playable": True}), ruling_id))
                self._add_event(conn, ruling_id=ruling_id, at_ms=self._now(),
                                event_type="ruling_resolved",
                                message="裁定追踪完成：相关在播版本均确认不可播，旧指令不能重新上架",
                                detail={"targets": [t["id"] for t in ruling["targets"]]})
        return self.get_ruling(ruling_id)

    def get_ruling(self, ruling_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            row = conn.execute("SELECT * FROM distribution_rulings WHERE id=?",
                               (ruling_id,)).fetchone()
            if row is None:
                raise NotFoundError("distribution_ruling", ruling_id)
            ruling = dict(row)
            ruling["created_at"] = iso_from_ms(ruling["created_at_ms"])
            ruling["resolved_at"] = iso_from_ms(ruling["resolved_at_ms"])
            ruling["summary"] = _loads(ruling.pop("summary_json", "{}"))
            license_row = conn.execute("SELECT id,title,status,immediate_stop_ruling,ruling_reference "
                                       "FROM licenses WHERE id=?", (ruling["license_id"],)).fetchone()
            ruling["license"] = dict(license_row) if license_row else None
            targets = []
            for trow in conn.execute(
                    "SELECT * FROM distribution_ruling_targets WHERE ruling_id=? ORDER BY id",
                    (ruling_id,)).fetchall():
                t = dict(trow)
                t["license_ids"] = _loads(t.pop("license_ids_json", "[]"))
                t["detail"] = _loads(t.pop("detail_json", "{}"))
                t["updated_at"] = iso_from_ms(t["updated_at_ms"])
                if t.get("delist_command_db_id"):
                    crow = conn.execute("SELECT * FROM distribution_commands WHERE id=?",
                                         (t["delist_command_db_id"],)).fetchone()
                    t["delist_command"] = self._serialize_command(crow) if crow else None
                else:
                    t["delist_command"] = None
                if t["source_command_id"]:
                    srow = conn.execute("SELECT * FROM distribution_commands WHERE command_id=?",
                                         (t["source_command_id"],)).fetchone()
                    t["source_command"] = self._serialize_command(srow) if srow else None
                else:
                    t["source_command"] = None
                # 平台实际状态快照（尽力读取）。
                t["live_listing"] = None
                targets.append(t)
            ruling["targets"] = targets
            ruling["events"] = self._events_for(conn, ruling_id=ruling_id)
        finally:
            conn.close()
        # 批量读取各平台实际状态，附加到裁定目标（尽力而为，平台不可达时留空）。
        platform_live: dict[str, list[dict[str, Any]]] = {}
        for t in ruling["targets"]:
            pid = t["platform_id"]
            if pid not in platform_live:
                plat = self.get_platform(pid)
                platform_live[pid] = plat.get("live", {}).get("listings", []) if plat.get("live", {}).get("reachable") else []
            t["live_listing"] = next(
                (l for l in platform_live[pid] if l["listing_key"] == t["listing_key"]), None)
        return ruling

    def list_rulings(self) -> dict[str, Any]:
        conn = self.conn()
        try:
            rows = conn.execute("SELECT id FROM distribution_rulings ORDER BY created_at_ms DESC").fetchall()
            ids = [r["id"] for r in rows]
        finally:
            conn.close()
        return {"rulings": [self.get_ruling(rid) for rid in ids]}

    # ---------- global drive ----------

    def advance_all(self) -> dict[str, Any]:
        """推进所有未结束请求与所有未结案裁定（一个收敛步骤）。"""
        sweep = self.reconcile_all_commands()
        conn = self.conn()
        try:
            req_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM distribution_requests WHERE status='in_progress' ORDER BY created_at_ms")]
            ruling_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM distribution_rulings WHERE status='active' ORDER BY created_at_ms")]
        finally:
            conn.close()
        requests = []
        for rid in req_ids:
            detail = self.advance_request(rid)
            requests.append({"id": rid, "status": detail["status"], "phase": detail["phase"]})
        rulings = []
        for rid in ruling_ids:
            detail = self.advance_ruling(rid)
            rulings.append({"id": rid, "status": detail["status"],
                            "targets": [{"platform_id": t["platform_id"],
                                         "listing_key": t["listing_key"],
                                         "state": t["target_state"]} for t in detail["targets"]]})
        return {"reconciled_commands": sweep["reconciled"], "requests": requests, "rulings": rulings}
