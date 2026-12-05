"""Application service: persistence, order lifecycle, slot planning, refunds."""
from __future__ import annotations

import math
import uuid
from pathlib import Path
from typing import Any

from .errors import ApiError, CapacityError, ConflictError, NotFoundError, RightsViolationError, ValidationError
from .evaluation import evaluate_payload
from . import settlement
from .storage import connect
from .util import (
    iso_from_ms,
    normalize_territory,
    now_ms,
    parse_duration,
    parse_time,
)

DAY_MS = 24 * 60 * 60 * 1000


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _optional_duration(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return parse_duration(value)


def normalize_version_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("request body must be a JSON object")
    show_id = payload.get("show_id")
    if not show_id or not isinstance(show_id, str):
        raise ValidationError("show_id is required")
    raw_segments = payload.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        raise ValidationError("segments must be a non-empty list")

    segments: list[dict[str, Any]] = []
    for index, raw_segment in enumerate(raw_segments, start=1):
        if not isinstance(raw_segment, dict):
            raise ValidationError(f"segment #{index} must be an object")
        raw_items = raw_segment.get("items") or []
        if not isinstance(raw_items, list):
            raise ValidationError(f"segment #{index} items must be a list")
        items: list[dict[str, Any]] = []
        for layer, raw_item in enumerate(raw_items):
            if not isinstance(raw_item, dict):
                raise ValidationError(f"segment #{index} item #{layer + 1} must be an object")
            clip_id = raw_item.get("clip_id")
            if not clip_id:
                raise ValidationError(f"segment #{index} item #{layer + 1} requires clip_id")
            start = raw_item.get("source_start_ms", raw_item.get("source_start"))
            end = raw_item.get("source_end_ms", raw_item.get("source_end"))
            if start is None or end is None:
                raise ValidationError(f"segment #{index} item #{layer + 1} requires source start/end")
            items.append({
                "id": raw_item.get("id"),
                "clip_id": str(clip_id),
                "source_start_ms": parse_duration(start),
                "source_end_ms": parse_duration(end),
                "layer": int(raw_item.get("layer", layer)),
                "selected_license_id": raw_item.get("selected_license_id") or raw_item.get("license_id"),
            })
        segments.append({
            "position": int(raw_segment.get("position", index)),
            "attribution": str(raw_segment.get("attribution") or ""),
            "final_start_ms": _optional_duration(raw_segment.get("final_start_ms", raw_segment.get("final_start"))),
            "final_end_ms": _optional_duration(raw_segment.get("final_end_ms", raw_segment.get("final_end"))),
            "note": str(raw_segment.get("note") or ""),
            "items": items,
        })
    return {
        "id": payload.get("id"),
        "show_id": str(show_id),
        "title": str(payload.get("title") or "未命名成品版本"),
        "status": str(payload.get("status") or "published"),
        "source_note": str(payload.get("source_note") or ""),
        "segments": segments,
    }


class RadioService:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._distribution = None
        self._merge = None

    @property
    def distribution(self):
        """跨平台发行交接编排服务（懒加载，复用同一 SQLite 数据库）。"""
        if self._distribution is None:
            from .distribution import DistributionService
            self._distribution = DistributionService(self.db_path)
        return self._distribution

    @property
    def merge(self):
        """并行剪辑合稿工作区服务（懒加载，复用同一 SQLite 数据库）。"""
        if self._merge is None:
            from .merge import MergeService
            self._merge = MergeService(self.db_path)
        return self._merge

    def conn(self):
        return connect(self.db_path)

    # ---------- reads / assembly ----------

    def health(self) -> dict[str, Any]:
        conn = self.conn()
        try:
            version = conn.execute("SELECT COUNT(*) AS n FROM versions").fetchone()["n"]
            orders = conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"]
            return {"ok": True, "time": iso_from_ms(now_ms()), "db": self.db_path,
                    "versions": version, "orders": orders}
        finally:
            conn.close()

    def _license_detail_conn(self, conn, license_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
        if row is None:
            raise NotFoundError("license", license_id)
        lic = dict(row)
        lic["territories"] = [r["territory_code"] for r in conn.execute(
            "SELECT territory_code FROM license_territories WHERE license_id=? ORDER BY territory_code",
            (license_id,))]
        lic["scopes"] = [dict(r) for r in conn.execute(
            "SELECT * FROM license_scopes WHERE license_id=? ORDER BY start_ms", (license_id,))]
        lic["right_holder"] = dict(conn.execute("SELECT * FROM teams WHERE id=?", (lic["right_holder_id"],)).fetchone())
        lic["credit_required"] = bool(lic["credit_required"])
        lic["immediate_stop_ruling"] = bool(lic["immediate_stop_ruling"])
        lic["valid_from"] = iso_from_ms(lic["valid_from_ms"])
        lic["valid_to"] = iso_from_ms(lic["valid_to_ms"])
        lic["created_at"] = iso_from_ms(lic["created_at_ms"])
        lic["revoked_at"] = iso_from_ms(lic.get("revoked_at_ms"))
        return lic

    def list_licenses(self) -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            return [self._license_detail_conn(conn, r["id"]) for r in
                    conn.execute("SELECT id FROM licenses ORDER BY created_at_ms, id")]
        finally:
            conn.close()

    def get_license(self, license_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            return self._license_detail_conn(conn, license_id)
        finally:
            conn.close()

    def _version_detail_conn(self, conn, version_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
        if row is None:
            raise NotFoundError("version", version_id)
        version = dict(row)
        version["created_at"] = iso_from_ms(version["created_at_ms"])
        show = conn.execute("SELECT id,title FROM shows WHERE id=?", (version["show_id"],)).fetchone()
        version["show"] = dict(show) if show else None
        segments: list[dict[str, Any]] = []
        for srow in conn.execute("SELECT * FROM version_segments WHERE version_id=? ORDER BY position", (version_id,)):
            segment = dict(srow)
            items = []
            for irow in conn.execute(
                    "SELECT * FROM version_segment_items WHERE segment_id=? ORDER BY layer, rowid",
                    (segment["id"],)):
                item = dict(irow)
                clip = conn.execute(
                    "SELECT id,recording_id,title,start_ms,end_ms FROM clips WHERE id=?",
                    (item["clip_id"],)).fetchone()
                item["clip"] = dict(clip) if clip else None
                items.append(item)
            segment["items"] = items
            segments.append(segment)
        version["segments"] = segments
        return version

    def get_version(self, version_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            return self._version_detail_conn(conn, version_id)
        finally:
            conn.close()

    def list_versions(self, show_id: str | None = None) -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            sql = """SELECT v.*, s.title AS show_title,
                     (SELECT COUNT(*) FROM version_segments gs WHERE gs.version_id=v.id) AS segment_count
                     FROM versions v JOIN shows s ON s.id=v.show_id"""
            params: tuple = ()
            if show_id:
                sql += " WHERE v.show_id=?"
                params = (show_id,)
            sql += " ORDER BY v.created_at_ms, v.id"
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def _version_payload_conn(self, conn, version_id: str) -> dict[str, Any]:
        detail = self._version_detail_conn(conn, version_id)
        return normalize_version_payload({
            "id": detail["id"], "show_id": detail["show_id"], "title": detail["title"],
            "status": detail["status"], "source_note": detail.get("source_note", ""),
            "segments": detail["segments"],
        })

    def list_shows(self) -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            shows = []
            for row in conn.execute("SELECT * FROM shows ORDER BY id"):
                show = dict(row)
                show["required_intervals"] = [dict(r) for r in conn.execute(
                    "SELECT * FROM required_intervals WHERE show_id=? ORDER BY scene_code, round_no",
                    (show["id"],))]
                shows.append(show)
            return shows
        finally:
            conn.close()

    def catalog(self) -> dict[str, Any]:
        conn = self.conn()
        try:
            teams = [dict(r) for r in conn.execute("SELECT * FROM teams ORDER BY id")]
            shows = self.list_shows()
            recordings = []
            for row in conn.execute("SELECT * FROM recordings ORDER BY id"):
                rec = dict(row)
                rec["clips"] = []
                for crow in conn.execute("SELECT * FROM clips WHERE recording_id=? ORDER BY start_ms", (rec["id"],)):
                    clip = dict(crow)
                    clip["performers"] = [dict(p) for p in conn.execute(
                        "SELECT performer_id,performer_name FROM clip_performers WHERE clip_id=? ORDER BY performer_id",
                        (clip["id"],))]
                    rec["clips"].append(clip)
                recordings.append(rec)
            licenses = [self._license_detail_conn(conn, r["id"]) for r in
                        conn.execute("SELECT id FROM licenses ORDER BY id")]
            versions = [self._version_detail_conn(conn, r["id"]) for r in
                        conn.execute("SELECT id FROM versions ORDER BY created_at_ms, id")]
            return {"teams": teams, "shows": shows, "recordings": recordings,
                    "licenses": licenses, "versions": versions}
        finally:
            conn.close()

    # ---------- preview and version authoring ----------

    def preview(self, payload: dict[str, Any], territory: str,
               expires_at: Any = None, as_of: Any = None) -> dict[str, Any]:
        normalized = normalize_version_payload(payload)
        conn = self.conn()
        try:
            return evaluate_payload(
                conn, normalized, territory,
                as_of=parse_time(as_of, now_ms()),
                deadline=parse_time(expires_at, parse_time(as_of, now_ms())),
            )
        finally:
            conn.close()

    def preview_version(self, version_id: str, territory: str,
                        expires_at: Any = None, as_of: Any = None) -> dict[str, Any]:
        conn = self.conn()
        try:
            payload = self._version_payload_conn(conn, version_id)
            return evaluate_payload(
                conn, payload, territory,
                as_of=parse_time(as_of, now_ms()),
                deadline=parse_time(expires_at, parse_time(as_of, now_ms())),
            )
        finally:
            conn.close()

    def create_version(self, payload: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_version_payload(payload)
        if normalized["status"] not in {"draft", "published", "archived"}:
            raise ValidationError("status must be draft, published, or archived")
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                show = conn.execute("SELECT id FROM shows WHERE id=?", (normalized["show_id"],)).fetchone()
                if show is None:
                    raise NotFoundError("show", normalized["show_id"])
                version_id = normalized.get("id") or new_id("ver")
                if conn.execute("SELECT 1 FROM versions WHERE id=?", (version_id,)).fetchone():
                    raise ConflictError(f"version id {version_id} already exists")
                conn.execute(
                    "INSERT INTO versions(id,show_id,title,status,created_at_ms,source_note) VALUES(?,?,?,?,?,?)",
                    (version_id, normalized["show_id"], normalized["title"], normalized["status"],
                     now_ms(), normalized["source_note"]))
                for segment in normalized["segments"]:
                    segment_id = new_id("seg")
                    conn.execute(
                        """INSERT INTO version_segments
                           (id,version_id,position,attribution,final_start_ms,final_end_ms,note)
                           VALUES(?,?,?,?,?,?,?)""",
                        (segment_id, version_id, segment["position"], segment["attribution"],
                         segment["final_start_ms"], segment["final_end_ms"], segment["note"]))
                    for item in segment["items"]:
                        conn.execute(
                            """INSERT INTO version_segment_items
                               (id,segment_id,clip_id,source_start_ms,source_end_ms,layer,selected_license_id)
                               VALUES(?,?,?,?,?,?,?)""",
                            (new_id("item"), segment_id, item["clip_id"], item["source_start_ms"],
                             item["source_end_ms"], item["layer"], item["selected_license_id"]))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_version(version_id)
        finally:
            conn.close()

    # ---------- capacity planning ----------

    def _capacity_counts(self, conn, now: int) -> dict[str, int]:
        rows = conn.execute(
            """SELECT s.license_id AS license_id, COUNT(*) AS n
               FROM order_license_slots s
               JOIN orders o ON o.id = s.order_id
               WHERE s.state = 'held' AND o.status = 'active'
                 AND o.committed_expires_at_ms > ?
               GROUP BY s.license_id""", (now,)).fetchall()
        return {r["license_id"]: int(r["n"]) for r in rows}

    def _plan_assignment(self, conn, report: dict[str, Any], now: int,
                         held_ids: set[str]) -> dict[str, str]:
        """Choose one covering license per item while sharing one slot per order/license.

        Already-held licenses for the switching order are preferred and consume no
        new capacity.  A new license is accepted only when its current held count is
        below its cap.  The call runs inside BEGIN IMMEDIATE.
        """
        counts = self._capacity_counts(conn, now)
        limits = {r["id"]: r["max_active_orders"] for r in conn.execute("SELECT id,max_active_orders FROM licenses")}
        item_choices: list[tuple[str, list[str], str | None]] = []
        for segment in report["segments"]:
            for item in segment["items"]:
                candidates = list(item.get("usable_license_ids") or [])
                if not candidates:
                    raise RightsViolationError(report)
                preferred = item.get("preferred_license_id")
                candidates.sort(key=lambda lid: (
                    0 if lid == preferred else 1,
                    0 if lid in held_ids else 1,
                    lid,
                ))
                item_choices.append((item["item_ref"], candidates, preferred))

        assignment: dict[str, str] = {}

        def dfs(index: int, chosen: set[str]) -> dict[str, str] | None:
            if index == len(item_choices):
                return dict(assignment)
            ref, candidates, _ = item_choices[index]
            for license_id in candidates:
                is_retained = license_id in held_ids
                is_new_shared = license_id in chosen and not is_retained
                if not is_retained and not is_new_shared:
                    limit = limits.get(license_id)
                    if limit is not None and counts.get(license_id, 0) >= int(limit):
                        continue
                assignment[ref] = license_id
                found = dfs(index + 1, chosen | {license_id})
                if found is not None:
                    return found
                assignment.pop(ref, None)
            return None

        planned = dfs(0, set())
        if planned is None:
            conflicts = []
            for ref, candidates, _ in item_choices:
                for license_id in candidates:
                    if license_id in held_ids:
                        continue
                    limit = limits.get(license_id)
                    if limit is not None and counts.get(license_id, 0) >= int(limit):
                        conflicts.append({
                            "item_ref": ref, "license_id": license_id,
                            "limit": int(limit), "active_count": counts.get(license_id, 0),
                        })
            raise CapacityError({
                "message": "没有可同时满足全部叠层片段且不超许可上限的名额组合",
                "conflicts": conflicts,
                "held_license_ids": sorted(held_ids),
                "counts": counts,
            })
        return planned

    def _insert_slot(self, conn, order_id: str, license_id: str, now: int) -> None:
        conn.execute(
            """INSERT INTO order_license_slots
               (id,order_id,license_id,state,reserved_at_ms,released_at_ms)
               VALUES(?,?,?,'held',?,NULL)
               ON CONFLICT(order_id,license_id) DO UPDATE SET
                 state='held', released_at_ms=NULL, reserved_at_ms=excluded.reserved_at_ms""",
            (new_id("slot"), order_id, license_id, now))

    def _add_event(self, conn, order_id: str, event_type: str, now: int,
                   from_version: str | None = None, to_version: str | None = None,
                   reason: str = "", detail: dict[str, Any] | None = None) -> None:
        conn.execute(
            """INSERT INTO order_version_events
               (id,order_id,event_type,from_version_id,to_version_id,created_at_ms,reason,detail_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (new_id("evt"), order_id, event_type, from_version, to_version, now, reason,
             json_dumps(detail or {})))

    # ---------- orders ----------

    def create_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("request body must be a JSON object")
        show_id = payload.get("show_id")
        version_id = payload.get("version_id")
        buyer = str(payload.get("buyer_name") or "").strip()
        territory = normalize_territory(payload.get("territory"))
        expires = parse_time(payload.get("committed_expires_at"))
        if not show_id or not version_id:
            raise ValidationError("show_id, version_id, territory, buyer_name and committed_expires_at are required")
        if not buyer:
            raise ValidationError("buyer_name is required")
        if expires is None:
            raise ValidationError("committed_expires_at is required")
        price = int(payload.get("price_cents", 0) or 0)
        if price < 0:
            raise ValidationError("price_cents must be non-negative")
        currency = str(payload.get("currency") or "CNY").upper()
        order_id = payload.get("id") or new_id("ord")

        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = now_ms()
                if expires <= now:
                    raise ValidationError("committed_expires_at must be in the future")
                if conn.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone():
                    raise ConflictError(f"order id {order_id} already exists")
                version = self._version_detail_conn(conn, version_id)
                if version["show_id"] != show_id:
                    raise ValidationError("version does not belong to show_id")
                version_payload = self._version_payload_conn(conn, version_id)
                report = evaluate_payload(conn, version_payload, territory, now, expires)
                if not report["ok"]:
                    raise RightsViolationError(report)
                assignment = self._plan_assignment(conn, report, now, set())
                target_licenses = sorted(set(assignment.values()))

                conn.execute(
                    """INSERT INTO orders
                       (id,show_id,version_id,territory,buyer_name,created_at_ms,committed_expires_at_ms,
                        price_cents,currency,status,refund_status)
                       VALUES(?,?,?,?,?,?,?,?,?, 'active','none')""",
                    (order_id, show_id, version_id, territory, buyer, now, expires, price, currency))
                for license_id in target_licenses:
                    self._insert_slot(conn, order_id, license_id, now)
                self._add_event(conn, order_id, "created", now, None, version_id,
                                str(payload.get("reason") or "订单创建并锁定收听名额"),
                                {"assignment": assignment, "license_ids": target_licenses,
                                 "committed_expires_at": iso_from_ms(expires)})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_order(order_id)
        finally:
            conn.close()

    def switch_version(self, order_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        version_id = payload.get("version_id")
        if not version_id:
            raise ValidationError("version_id is required")
        reason = str(payload.get("reason") or "已售订单切换剪辑版本")
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = now_ms()
                order_row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                if order_row is None:
                    raise NotFoundError("order", order_id)
                order = dict(order_row)
                if order["status"] != "active":
                    raise ConflictError("stopped orders cannot switch versions; create a new order if needed")
                if order["committed_expires_at_ms"] <= now:
                    raise ConflictError("order commitment has expired")
                target = self._version_detail_conn(conn, version_id)
                if target["show_id"] != order["show_id"]:
                    raise ValidationError("target version does not belong to this order's show")

                version_payload = self._version_payload_conn(conn, version_id)
                report = evaluate_payload(conn, version_payload, order["territory"], now,
                                          order["committed_expires_at_ms"])
                if not report["ok"]:
                    raise RightsViolationError(report)

                held_rows = conn.execute(
                    "SELECT license_id FROM order_license_slots WHERE order_id=? AND state='held'",
                    (order_id,)).fetchall()
                held_ids = {r["license_id"] for r in held_rows}
                assignment = self._plan_assignment(conn, report, now, held_ids)
                target_ids = set(assignment.values())

                retained = sorted(held_ids & target_ids)
                reserved = sorted(target_ids - held_ids)
                released = sorted(held_ids - target_ids)
                for license_id in target_ids:
                    if license_id not in held_ids:
                        self._insert_slot(conn, order_id, license_id, now)
                for license_id in released:
                    conn.execute(
                        "UPDATE order_license_slots SET state='released', released_at_ms=? "
                        "WHERE order_id=? AND license_id=?", (now, order_id, license_id))
                conn.execute("UPDATE orders SET version_id=? WHERE id=?", (version_id, order_id))
                self._add_event(conn, order_id, "switched", now, order["version_id"], version_id, reason, {
                    "assignment": assignment, "retained_license_ids": retained,
                    "reserved_license_ids": reserved, "released_license_ids": released,
                    "capacity_rule": "同一订单继续使用的许可沿用原名额；新许可在同一事务内检查并占用空位",
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_order(order_id)
        finally:
            conn.close()

    def stop_order(self, order_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        reason = str(payload.get("reason") or "订单明确停止")
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = now_ms()
                order_row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                if order_row is None:
                    raise NotFoundError("order", order_id)
                order = dict(order_row)
                if order["status"] == "stopped":
                    raise ConflictError("order is already stopped")
                stopped_at = parse_time(payload.get("stopped_at"), now)
                total_days = max(1, math.ceil((order["committed_expires_at_ms"] - order["created_at_ms"]) / DAY_MS))
                remaining_days = max(0, min(total_days,
                                            (order["committed_expires_at_ms"] - stopped_at) // DAY_MS))
                refund_amount = int(order["price_cents"]) * remaining_days // total_days
                conn.execute(
                    """UPDATE orders SET status='stopped', stopped_at_ms=?, stop_reason=?,
                       refund_status='due', refund_amount_cents=?, refund_remaining_days=?,
                       refund_total_days=?, refund_calculated_at_ms=? WHERE id=?""",
                    (stopped_at, reason, refund_amount, remaining_days, total_days, now, order_id))
                conn.execute(
                    "UPDATE order_license_slots SET state='released', released_at_ms=? "
                    "WHERE order_id=? AND state='held'", (now, order_id))
                self._add_event(conn, order_id, "stopped", now, order["version_id"], None, reason, {
                    "stopped_at": iso_from_ms(stopped_at),
                    "committed_expires_at": iso_from_ms(order["committed_expires_at_ms"]),
                    "refund_total_days": total_days,
                    "refund_remaining_days": remaining_days,
                    "refund_amount_cents": refund_amount,
                    "refund_formula": "floor(price_cents * complete_remaining_24h_days / term_days)",
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_order(order_id)
        finally:
            conn.close()

    def process_refund(self, order_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        reference = str(payload.get("reference") or new_id("ref"))
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = now_ms()
                order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                if order is None:
                    raise NotFoundError("order", order_id)
                if order["refund_status"] != "due":
                    raise ConflictError(f"refund status is {order['refund_status']}; only due refunds can be processed")
                conn.execute("UPDATE orders SET refund_status='processed' WHERE id=?", (order_id,))
                self._add_event(conn, order_id, "refund_processed", now, None, None,
                                f"退款已处理：{reference}", {"reference": reference})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_order(order_id)
        finally:
            conn.close()

    def _order_detail_conn(self, conn, order_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            return None
        order = dict(row)
        order["created_at"] = iso_from_ms(order["created_at_ms"])
        order["committed_expires_at"] = iso_from_ms(order["committed_expires_at_ms"])
        order["stopped_at"] = iso_from_ms(order["stopped_at_ms"])
        order["refund_calculated_at"] = iso_from_ms(order["refund_calculated_at_ms"])
        order["refund"] = {
            "status": order["refund_status"],
            "amount_cents": order["refund_amount_cents"],
            "currency": order["currency"],
            "remaining_days": order["refund_remaining_days"],
            "total_days": order["refund_total_days"],
            "calculated_at": order["refund_calculated_at"],
        }
        order["current_version"] = self._version_detail_conn(conn, order["version_id"])
        slots = []
        for srow in conn.execute(
                """SELECT s.*, l.title AS license_title, l.max_active_orders, l.status AS license_status,
                          l.immediate_stop_ruling
                   FROM order_license_slots s JOIN licenses l ON l.id=s.license_id
                   WHERE s.order_id=? ORDER BY s.reserved_at_ms""", (order_id,)):
            slot = dict(srow)
            slot["reserved_at"] = iso_from_ms(slot["reserved_at_ms"])
            slot["released_at"] = iso_from_ms(slot["released_at_ms"])
            slots.append(slot)
        order["license_slots"] = slots
        events = []
        for erow in conn.execute(
                "SELECT * FROM order_version_events WHERE order_id=? ORDER BY created_at_ms, rowid", (order_id,)):
            event = dict(erow)
            event["created_at"] = iso_from_ms(event["created_at_ms"])
            event["detail"] = json_loads(event.pop("detail_json", "{}"))
            events.append(event)
        order["events"] = events
        return order

    def get_order(self, order_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            order = self._order_detail_conn(conn, order_id)
            if order is None:
                raise NotFoundError("order", order_id)
            return order
        finally:
            conn.close()

    def list_orders(self) -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM orders ORDER BY created_at_ms DESC, id DESC")]
            return [self._order_detail_conn(conn, oid) for oid in ids]
        finally:
            conn.close()

    # ---------- revocation ----------

    def revoke_license(self, license_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = now_ms()
                lic_row = conn.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
                if lic_row is None:
                    raise NotFoundError("license", license_id)
                if lic_row["status"] == "revoked":
                    raise ConflictError("license is already revoked")
                revoked_at = parse_time(payload.get("revoked_at"), now)
                immediate = bool(payload.get("immediate_stop_ruling", payload.get("immediate", False)))
                reason = str(payload.get("reason") or "片段许可撤销")
                ruling_ref = str(payload.get("ruling_reference") or payload.get("ruling_ref") or "")
                conn.execute(
                    """UPDATE licenses SET status='revoked', revoked_at_ms=?, revocation_reason=?,
                       immediate_stop_ruling=?, ruling_reference=? WHERE id=?""",
                    (revoked_at, reason, 1 if immediate else 0, ruling_ref, license_id))

                affected_rows = conn.execute(
                    """SELECT DISTINCT o.id AS order_id FROM orders o
                       JOIN order_license_slots s ON s.order_id=o.id
                       WHERE s.license_id=? AND s.state='held' ORDER BY o.created_at_ms""",
                    (license_id,)).fetchall()
                affected = []
                for row in affected_rows:
                    oid = row["order_id"]
                    self._add_event(conn, oid, "license_revoked", now, None, None, reason, {
                        "license_id": license_id, "immediate_stop_ruling": immediate,
                        "ruling_reference": ruling_ref, "revoked_at": iso_from_ms(revoked_at),
                    })
                    order = self._order_detail_conn(conn, oid)
                    compliance = None
                    if immediate:
                        vpayload = self._version_payload_conn(conn, order["version_id"])
                        compliance = evaluate_payload(
                            conn, vpayload, order["territory"], now, order["committed_expires_at_ms"])
                    affected.append({
                        "order_id": oid,
                        "territory": order["territory"],
                        "status": order["status"],
                        "current_version_id": order["version_id"],
                        "current_version_title": order["current_version"]["title"],
                        "current_version_compliant": None if compliance is None else compliance["ok"],
                        "compliance_report": compliance,
                        "required_action": ("switch_to_compliant_version_or_stop_and_refund"
                                            if immediate and compliance and not compliance["ok"] else None),
                    })
                license_detail = self._license_detail_conn(conn, license_id)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return {
                "license": license_detail,
                "revocation": {
                    "revoked_at": iso_from_ms(revoked_at),
                    "reason": reason,
                    "immediate_stop_ruling": immediate,
                    "ruling_reference": ruling_ref,
                    "policy": ("New orders cannot use this license. Existing orders may remain on the old edit "
                               "for an ordinary revocation; under an immediate-stop ruling they must switch to a "
                               "still-compliant version or stop and receive the calculated remaining-day refund."),
                },
                "affected_orders": affected,
            }
        finally:
            conn.close()

    # ---------- revenue sharing & settlement bills ----------

    def register_share_agreement(self, show_id: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                agreement = settlement.register_agreement(conn, show_id, payload or {})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return agreement
        finally:
            conn.close()

    def list_share_agreements(self, show_id: str) -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            if conn.execute("SELECT 1 FROM shows WHERE id=?", (show_id,)).fetchone() is None:
                raise NotFoundError("show", show_id)
            return settlement.list_agreements(conn, show_id)
        finally:
            conn.close()

    def get_share_agreement(self, agreement_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            return settlement.get_agreement(conn, agreement_id)
        finally:
            conn.close()

    def close_settlement(self, payload: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        """关账出具付款清单；返回 (账单, 是否新生成)。同一截止重送返回同一张。"""
        payload = payload or {}
        cutoff = parse_time(payload.get("cutoff", payload.get("cutoff_at", payload.get("cutoff_ms"))))
        if cutoff is None:
            raise ValidationError("cutoff is required")
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                bill, created = settlement.close_bill(conn, int(cutoff))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return bill, created
        finally:
            conn.close()

    def list_settlement_bills(self) -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            return settlement.list_bills(conn)
        finally:
            conn.close()

    def get_settlement_bill(self, bill_id: str) -> dict[str, Any]:
        conn = self.conn()
        try:
            return settlement.get_bill(conn, bill_id)
        finally:
            conn.close()

    # ---------- merge workspace ----------

    def list_merge_workspaces(self, show_id: str | None = None) -> list[dict[str, Any]]:
        return self.merge.list_workspaces(show_id)

    def create_merge_workspace(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.merge.create_workspace(payload)

    def get_merge_workspace(self, workspace_id: str) -> dict[str, Any]:
        return self.merge.get_workspace(workspace_id)

    def list_merge_drafts(self, workspace_id: str) -> list[dict[str, Any]]:
        return self.merge.list_drafts(workspace_id)

    def get_merge_draft(self, workspace_id: str, ref: str | None = None) -> dict[str, Any]:
        return self.merge.get_draft(workspace_id, ref)

    def list_merge_proposals(self, workspace_id: str) -> list[dict[str, Any]]:
        return self.merge.list_proposals(workspace_id)

    def submit_merge_proposal(self, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.merge.submit_proposal(workspace_id, payload)

    def get_merge_proposal(self, workspace_id: str, proposal_id: str) -> dict[str, Any]:
        return self.merge.get_proposal(workspace_id, proposal_id)

    def approve_merge_proposal(self, workspace_id: str, proposal_id: str,
                               payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.merge.approve_proposal(workspace_id, proposal_id, payload or {})

    def withdraw_merge_proposal(self, workspace_id: str, proposal_id: str,
                                payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.merge.withdraw_proposal(workspace_id, proposal_id, payload or {})

    def merge_proposal(self, workspace_id: str, proposal_id: str) -> dict[str, Any]:
        return self.merge.merge_proposal(workspace_id, proposal_id)

    def merge_delivery_status(self, workspace_id: str) -> dict[str, Any]:
        return self.merge.get_delivery_status(workspace_id)

    def plan_merge_delivery(self, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.merge.plan_delivery(workspace_id, payload)

    def deliver_merge_workspace(self, workspace_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.merge.deliver(workspace_id, payload)

    def list_merge_deliveries(self, workspace_id: str) -> list[dict[str, Any]]:
        return self.merge.list_deliveries(workspace_id)


def json_dumps(value: Any) -> str:
    import json
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_loads(value: str) -> Any:
    import json
    return json.loads(value or "{}")
