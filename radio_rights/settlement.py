"""销售分账协议与按期关账账单（不接真实付款渠道，只出具付款清单）。

规则摘要：

- 分账协议按剧目登记，适用成交时刻区间为 [effective_from, effective_to)
  （含起点、不含终点）；各许可的整数万分比合计不得超过 10000。
  协议可补签或更正，登记时刻由服务记录。
- 对某笔订单，以成交时刻落在适用区间、且关账截止前最后登记的协议为准；
  同一时刻登记的取后受理（seq 更大）的协议。
- 分账只计成交时实际用到的许可（按单计一次），归该许可的权利团队；
  未分出的比例归剧目制作团队。换版或撤销许可不重分销售款。
- 净额 = 订单金额 − 截止前已标记为处理完成的退款；应退未支付的款暂不扣。
- 先按团队合并比例，再按净额分到整数分：先向下取整，余分按小数余数
  从大到小分配，余数相同按团队编号字典序。
- 关账截止不得晚于当前时间，且须晚于上一张账单；采用服务记录的成交、
  协议登记及退款处理时刻，等于截止的事实留给后一期（严格小于才计入）。
- 每张账单按订单列各团队累计应得与此前累计已入账的差额，注明协议版本、
  成交许可和参与计算的退款记录；按团队和币种汇总后先抵扣此前未抵完的
  负额，只对正净额列付款清单，其余负额结转。
- 账单一经生成即冻结：原截止重送返回同一张；重启后可查历史账单并继续结算。
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from .errors import ConflictError, NotFoundError, ValidationError
from .util import iso_from_ms, now_ms, parse_time

FULL_BASIS_POINTS = 10000


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def allocate_shares(net_cents: int, team_basis_points: dict[str, int]) -> dict[str, int]:
    """按整数万分比把净额分到整数分。

    先向下取整；余分按小数余数从大到小各补 1 分，余数相同按团队编号
    字典序。比例为 0 的团队不参与余分分配。
    """
    positive = {str(team): int(bp) for team, bp in team_basis_points.items() if bp and int(bp) > 0}
    if not positive or net_cents <= 0:
        return {team: 0 for team in positive}
    floors = {team: (net_cents * bp) // FULL_BASIS_POINTS for team, bp in positive.items()}
    remainder = net_cents - sum(floors.values())
    ranked = sorted(
        positive,
        key=lambda team: (-((net_cents * positive[team]) % FULL_BASIS_POINTS), team),
    )
    result = dict(floors)
    for team in ranked[:remainder]:
        result[team] += 1
    return result


# ---------- 分账协议 ----------


def _normalize_items(payload: dict[str, Any]) -> dict[str, int]:
    raw_items = payload.get("items")
    if raw_items is None and isinstance(payload.get("shares"), dict):
        raw_items = [{"license_id": lid, "basis_points": bp}
                     for lid, bp in payload["shares"].items()]
    if not isinstance(raw_items, list) or not raw_items:
        raise ValidationError("items must be a non-empty list of {license_id, basis_points}")
    merged: dict[str, int] = {}
    for index, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            raise ValidationError(f"agreement item #{index} must be an object")
        license_id = raw.get("license_id")
        if not license_id or not isinstance(license_id, str):
            raise ValidationError(f"agreement item #{index} requires license_id")
        basis_points = raw.get("basis_points", raw.get("bps"))
        if isinstance(basis_points, bool) or not isinstance(basis_points, int):
            raise ValidationError(f"agreement item #{index} basis_points must be an integer")
        if basis_points < 0:
            raise ValidationError("basis_points must be non-negative")
        if license_id in merged:
            raise ValidationError(f"duplicate license_id {license_id!r} in agreement items")
        merged[license_id] = basis_points
    total = sum(merged.values())
    if total > FULL_BASIS_POINTS:
        raise ValidationError(
            f"basis_points total {total} exceeds {FULL_BASIS_POINTS}",
            {"total_basis_points": total, "max_basis_points": FULL_BASIS_POINTS})
    return merged


def register_agreement(conn, show_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """登记（含补签/更正）一份分账协议；登记时刻由服务记录。须在事务内调用。"""
    if not isinstance(payload, dict):
        raise ValidationError("request body must be a JSON object")
    if conn.execute("SELECT 1 FROM shows WHERE id=?", (show_id,)).fetchone() is None:
        raise NotFoundError("show", show_id)
    effective_from = parse_time(payload.get("effective_from", payload.get("effective_from_ms")))
    effective_to = parse_time(payload.get("effective_to", payload.get("effective_to_ms")))
    if effective_from is None or effective_to is None:
        raise ValidationError("effective_from and effective_to are required")
    if effective_to <= effective_from:
        raise ValidationError(
            "effective_to must be later than effective_from "
            "(the interval includes its start and excludes its end)")
    items = _normalize_items(payload)
    for license_id in items:
        if conn.execute("SELECT 1 FROM licenses WHERE id=?", (license_id,)).fetchone() is None:
            raise NotFoundError("license", license_id)

    agreement_id = str(payload.get("id") or _new_id("agr"))
    if conn.execute("SELECT 1 FROM share_agreements WHERE id=?",
                    (agreement_id,)).fetchone() is not None:
        raise ConflictError(f"share agreement id {agreement_id} already exists")
    registered_at = now_ms()
    seq = int(conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS s FROM share_agreements").fetchone()["s"]) + 1
    version_no = int(conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) AS v FROM share_agreements WHERE show_id=?",
        (show_id,)).fetchone()["v"]) + 1
    conn.execute(
        """INSERT INTO share_agreements
           (id, show_id, version_no, effective_from_ms, effective_to_ms,
            registered_at_ms, seq, note)
           VALUES (?,?,?,?,?,?,?,?)""",
        (agreement_id, show_id, version_no, effective_from, effective_to,
         registered_at, seq, str(payload.get("note") or "")))
    for license_id, basis_points in items.items():
        conn.execute(
            "INSERT INTO share_agreement_items (agreement_id, license_id, basis_points) "
            "VALUES (?,?,?)",
            (agreement_id, license_id, basis_points))
    return get_agreement(conn, agreement_id)


def _agreement_detail(conn, row) -> dict[str, Any]:
    items = [dict(r) for r in conn.execute(
        """SELECT ai.license_id, ai.basis_points, l.right_holder_id, l.title AS license_title
           FROM share_agreement_items ai JOIN licenses l ON l.id = ai.license_id
           WHERE ai.agreement_id=? ORDER BY ai.license_id""", (row["id"],))]
    total = sum(item["basis_points"] for item in items)
    return {
        "id": row["id"],
        "show_id": row["show_id"],
        "version_no": row["version_no"],
        "seq": row["seq"],
        "effective_from_ms": row["effective_from_ms"],
        "effective_from": iso_from_ms(row["effective_from_ms"]),
        "effective_to_ms": row["effective_to_ms"],
        "effective_to": iso_from_ms(row["effective_to_ms"]),
        "registered_at_ms": row["registered_at_ms"],
        "registered_at": iso_from_ms(row["registered_at_ms"]),
        "note": row["note"],
        "items": items,
        "total_basis_points": total,
        "unallocated_basis_points": FULL_BASIS_POINTS - total,
        "unallocated_to": "show production team",
    }


def get_agreement(conn, agreement_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM share_agreements WHERE id=?", (agreement_id,)).fetchone()
    if row is None:
        raise NotFoundError("share_agreement", agreement_id)
    return _agreement_detail(conn, row)


def list_agreements(conn, show_id: str) -> list[dict[str, Any]]:
    return [_agreement_detail(conn, row) for row in conn.execute(
        "SELECT * FROM share_agreements WHERE show_id=? ORDER BY seq", (show_id,))]


# ---------- 关账账单 ----------


def close_bill(conn, cutoff_ms: int) -> tuple[dict[str, Any], bool]:
    """以 cutoff_ms 关账，返回 (账单文档, 是否新生成)。须在 BEGIN IMMEDIATE 事务内调用。

    同一截止重送返回已冻结的同一张账单；截止必须晚于上一张账单且不晚于当前时间。
    """
    now = now_ms()
    if cutoff_ms > now:
        raise ValidationError("cutoff must not be later than the current time", {
            "cutoff": iso_from_ms(cutoff_ms), "now": iso_from_ms(now)})
    existing = conn.execute(
        "SELECT payload_json FROM settlement_bills WHERE cutoff_ms=?", (cutoff_ms,)).fetchone()
    if existing is not None:
        return json.loads(existing["payload_json"]), False
    last = conn.execute(
        "SELECT * FROM settlement_bills ORDER BY cutoff_ms DESC LIMIT 1").fetchone()
    if last is not None and cutoff_ms <= last["cutoff_ms"]:
        raise ConflictError("cutoff must be later than the previous settlement bill's cutoff", {
            "previous_bill_id": last["id"],
            "previous_cutoff_ms": last["cutoff_ms"],
            "previous_cutoff": iso_from_ms(last["cutoff_ms"]),
        })

    teams = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM teams")}
    shows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM shows")}
    licenses = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, right_holder_id, title FROM licenses")}
    agreements = [dict(r) for r in conn.execute(
        "SELECT * FROM share_agreements WHERE registered_at_ms < ? ORDER BY seq", (cutoff_ms,))]
    agreements_by_show: dict[str, list[dict[str, Any]]] = {}
    for agreement in agreements:
        agreements_by_show.setdefault(agreement["show_id"], []).append(agreement)
    agreement_items: dict[str, dict[str, int]] = {}
    for agreement in agreements:
        agreement_items[agreement["id"]] = {
            r["license_id"]: int(r["basis_points"]) for r in conn.execute(
                "SELECT license_id, basis_points FROM share_agreement_items WHERE agreement_id=?",
                (agreement["id"],))}

    created_details: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
            "SELECT order_id, detail_json FROM order_version_events WHERE event_type='created'"):
        created_details[r["order_id"]] = json.loads(r["detail_json"] or "{}")
    refunds_by_order: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute(
            """SELECT * FROM order_version_events
               WHERE event_type='refund_processed' AND created_at_ms < ?
               ORDER BY created_at_ms, rowid""", (cutoff_ms,)):
        refunds_by_order.setdefault(r["order_id"], []).append(dict(r))

    booked: dict[tuple[str, str], int] = {}
    for r in conn.execute(
            "SELECT order_id, team_id, SUM(delta_cents) AS s FROM settlement_bill_lines "
            "GROUP BY order_id, team_id"):
        booked[(r["order_id"], r["team_id"])] = int(r["s"])
    balances: dict[tuple[str, str], int] = {}
    for r in conn.execute(
            "SELECT team_id, currency, SUM(period_delta_cents - payable_cents) AS b "
            "FROM settlement_bill_totals GROUP BY team_id, currency"):
        balances[(r["team_id"], r["currency"])] = int(r["b"])

    orders = [dict(r) for r in conn.execute(
        "SELECT * FROM orders WHERE created_at_ms < ? ORDER BY created_at_ms, id", (cutoff_ms,))]

    order_sections: list[dict[str, Any]] = []
    pending_orders: list[dict[str, Any]] = []
    period_deltas: dict[tuple[str, str], int] = {}
    db_lines: list[dict[str, Any]] = []

    for order in orders:
        show = shows.get(order["show_id"]) or {}
        candidates = [a for a in agreements_by_show.get(order["show_id"], [])
                      if a["effective_from_ms"] <= order["created_at_ms"] < a["effective_to_ms"]]
        if not candidates:
            pending_orders.append({
                "order_id": order["id"],
                "show_id": order["show_id"],
                "show_title": show.get("title"),
                "territory": order["territory"],
                "buyer_name": order["buyer_name"],
                "deal_at_ms": order["created_at_ms"],
                "deal_at": iso_from_ms(order["created_at_ms"]),
                "price_cents": int(order["price_cents"]),
                "currency": order["currency"],
                "reason": "NO_APPLICABLE_AGREEMENT",
                "message": "成交时刻没有关账截止前已登记的适用分账协议；协议补齐后纳入后续账单",
            })
            continue
        agreement = max(candidates, key=lambda a: (a["registered_at_ms"], a["seq"]))
        items = agreement_items[agreement["id"]]

        detail = created_details.get(order["id"]) or {}
        license_ids = [str(lid) for lid in (detail.get("license_ids") or [])]
        if not license_ids:
            license_ids = [r["license_id"] for r in conn.execute(
                "SELECT DISTINCT license_id FROM order_license_slots "
                "WHERE order_id=? AND reserved_at_ms <= ? ORDER BY license_id",
                (order["id"], order["created_at_ms"]))]

        refund_events = refunds_by_order.get(order["id"], [])
        refunded = int(order["refund_amount_cents"]) if refund_events else 0
        net = int(order["price_cents"]) - refunded

        team_bp: dict[str, int] = {}
        deal_licenses = []
        for license_id in license_ids:
            lic = licenses.get(license_id) or {}
            holder = lic.get("right_holder_id")
            basis_points = int(items.get(license_id, 0))
            deal_licenses.append({
                "license_id": license_id,
                "license_title": lic.get("title"),
                "right_holder_id": holder,
                "right_holder_name": teams.get(holder),
                "basis_points": basis_points,
            })
            if holder and basis_points > 0:
                team_bp[holder] = team_bp.get(holder, 0) + basis_points
        production_team = show.get("owner_team_id")
        if production_team:
            team_bp[production_team] = team_bp.get(production_team, 0) + (
                FULL_BASIS_POINTS - sum(team_bp.values()))
        entitlements = allocate_shares(net, team_bp)

        order_booked = {team: cents for (oid, team), cents in booked.items()
                        if oid == order["id"]}
        lines = []
        for team_id in sorted(set(entitlements) | set(order_booked)):
            entitlement = int(entitlements.get(team_id, 0))
            booked_before = int(order_booked.get(team_id, 0))
            delta = entitlement - booked_before
            if entitlement == 0 and delta == 0:
                continue
            lines.append({
                "team_id": team_id,
                "team_name": teams.get(team_id),
                "basis_points": int(team_bp.get(team_id, 0)),
                "entitlement_cents": entitlement,
                "booked_before_cents": booked_before,
                "delta_cents": delta,
            })
        if not lines:
            continue
        for line in lines:
            key = (line["team_id"], order["currency"])
            period_deltas[key] = period_deltas.get(key, 0) + line["delta_cents"]
            db_lines.append({
                "order_id": order["id"], "team_id": line["team_id"],
                "currency": order["currency"], "basis_points": line["basis_points"],
                "entitlement_cents": line["entitlement_cents"],
                "booked_before_cents": line["booked_before_cents"],
                "delta_cents": line["delta_cents"],
            })
        order_sections.append({
            "order_id": order["id"],
            "show_id": order["show_id"],
            "show_title": show.get("title"),
            "territory": order["territory"],
            "buyer_name": order["buyer_name"],
            "order_status": order["status"],
            "deal_at_ms": order["created_at_ms"],
            "deal_at": iso_from_ms(order["created_at_ms"]),
            "price_cents": int(order["price_cents"]),
            "currency": order["currency"],
            "agreement": {
                "id": agreement["id"],
                "version_no": agreement["version_no"],
                "seq": agreement["seq"],
                "registered_at_ms": agreement["registered_at_ms"],
                "registered_at": iso_from_ms(agreement["registered_at_ms"]),
                "effective_from_ms": agreement["effective_from_ms"],
                "effective_from": iso_from_ms(agreement["effective_from_ms"]),
                "effective_to_ms": agreement["effective_to_ms"],
                "effective_to": iso_from_ms(agreement["effective_to_ms"]),
            },
            "deal_licenses": deal_licenses,
            "production_team_id": production_team,
            "refunds": [{
                "event_id": event["id"],
                "reference": (json.loads(event["detail_json"] or "{}") or {}).get("reference"),
                "processed_at_ms": event["created_at_ms"],
                "processed_at": iso_from_ms(event["created_at_ms"]),
                "amount_cents": refunded,
            } for event in refund_events],
            "refunded_cents": refunded,
            "net_cents": net,
            "lines": lines,
        })

    totals = []
    total_keys = set(period_deltas) | {key for key, balance in balances.items() if balance != 0}
    for team_id, currency in sorted(total_keys):
        period = int(period_deltas.get((team_id, currency), 0))
        carried_in = int(balances.get((team_id, currency), 0))
        net_total = period + carried_in
        payable = net_total if net_total > 0 else 0
        carried_out = net_total if net_total < 0 else 0
        totals.append({
            "team_id": team_id,
            "team_name": teams.get(team_id),
            "currency": currency,
            "period_delta_cents": period,
            "carried_in_cents": carried_in,
            "net_cents": net_total,
            "payable_cents": payable,
            "carried_out_cents": carried_out,
        })
    payment_list = [{
        "team_id": t["team_id"], "team_name": t["team_name"],
        "currency": t["currency"], "amount_cents": t["payable_cents"],
    } for t in totals if t["payable_cents"] > 0]
    carry_forward = [{
        "team_id": t["team_id"], "team_name": t["team_name"],
        "currency": t["currency"], "amount_cents": t["carried_out_cents"],
    } for t in totals if t["carried_out_cents"] < 0]

    seq = (int(last["seq"]) if last else 0) + 1
    bill_id = f"BILL-{seq:04d}"
    bill = {
        "id": bill_id,
        "seq": seq,
        "cutoff_ms": cutoff_ms,
        "cutoff": iso_from_ms(cutoff_ms),
        "created_at_ms": now,
        "created_at": iso_from_ms(now),
        "previous_bill": ({
            "id": last["id"],
            "seq": int(last["seq"]),
            "cutoff_ms": last["cutoff_ms"],
            "cutoff": iso_from_ms(last["cutoff_ms"]),
        } if last else None),
        "inclusion_rule": ("采用服务记录的成交、协议登记及退款处理时刻；严格早于截止的事实计入本期，"
                           "等于或晚于截止的事实留给后一期"),
        "orders": order_sections,
        "pending_orders": pending_orders,
        "totals": totals,
        "payment_list": payment_list,
        "carry_forward": carry_forward,
    }
    conn.execute(
        "INSERT INTO settlement_bills (id, seq, cutoff_ms, created_at_ms, payload_json) "
        "VALUES (?,?,?,?,?)",
        (bill_id, seq, cutoff_ms, now,
         json.dumps(bill, ensure_ascii=False, separators=(",", ":"))))
    for line in db_lines:
        conn.execute(
            """INSERT INTO settlement_bill_lines
               (bill_id, order_id, team_id, currency, basis_points,
                entitlement_cents, booked_before_cents, delta_cents)
               VALUES (?,?,?,?,?,?,?,?)""",
            (bill_id, line["order_id"], line["team_id"], line["currency"], line["basis_points"],
             line["entitlement_cents"], line["booked_before_cents"], line["delta_cents"]))
    for total in totals:
        conn.execute(
            """INSERT INTO settlement_bill_totals
               (bill_id, team_id, currency, period_delta_cents, carried_in_cents,
                net_cents, payable_cents, carried_out_cents)
               VALUES (?,?,?,?,?,?,?,?)""",
            (bill_id, total["team_id"], total["currency"], total["period_delta_cents"],
             total["carried_in_cents"], total["net_cents"], total["payable_cents"],
             total["carried_out_cents"]))
    return bill, True


def list_bills(conn) -> list[dict[str, Any]]:
    bills = []
    for row in conn.execute("SELECT payload_json FROM settlement_bills ORDER BY seq"):
        payload = json.loads(row["payload_json"])
        bills.append({
            "id": payload["id"],
            "seq": payload["seq"],
            "cutoff_ms": payload["cutoff_ms"],
            "cutoff": payload["cutoff"],
            "created_at": payload["created_at"],
            "orders_count": len(payload["orders"]),
            "pending_count": len(payload["pending_orders"]),
            "payment_list": payload["payment_list"],
            "carry_forward": payload["carry_forward"],
        })
    return bills


def get_bill(conn, bill_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT payload_json FROM settlement_bills WHERE id=?", (bill_id,)).fetchone()
    if row is None:
        raise NotFoundError("settlement_bill", bill_id)
    return json.loads(row["payload_json"])
