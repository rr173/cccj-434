"""Explainable compliance evaluation for a finished version draft.

A version is a list of segments.  Each segment has one attribution string and
one or more layered source items.  Every item must be inside its registered
clip, every used source range must be inside a license scope, the license must
be effective for the requested instant/order term and territory, and the
segment attribution must satisfy the license credit requirement.  All
indispensable show intervals/rounds must be covered by original source ranges
or a formally registered replacement recording.
"""
from __future__ import annotations

from typing import Any

from .errors import NotFoundError, ValidationError
from .util import duration_label, iso_from_ms, normalize_territory, parse_duration, parse_time


def _coerce_item_times(item: dict[str, Any]) -> tuple[int, int]:
    start = item.get("source_start_ms", item.get("source_start"))
    end = item.get("source_end_ms", item.get("source_end"))
    if isinstance(start, str) and not start.isdigit():
        start_ms = parse_duration(start)
    else:
        start_ms = parse_duration(start) if start is not None else None
    if isinstance(end, str) and not end.isdigit():
        end_ms = parse_duration(end)
    else:
        end_ms = parse_duration(end) if end is not None else None
    if start_ms is None or end_ms is None:
        raise ValidationError("each item requires source_start_ms and source_end_ms")
    return int(start_ms), int(end_ms)


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged: list[list[int]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(a, b) for a, b in merged]


def _license_brief(license_row: dict[str, Any]) -> dict[str, Any]:
    return {
        "license_id": license_row["id"],
        "title": license_row["title"],
        "right_holder_id": license_row["right_holder_id"],
        "territories": license_row["territories"],
        "valid_from": iso_from_ms(license_row["valid_from_ms"]),
        "valid_to": iso_from_ms(license_row["valid_to_ms"]),
        "status": license_row["status"],
        "revoked_at": iso_from_ms(license_row.get("revoked_at_ms")),
        "immediate_stop_ruling": bool(license_row.get("immediate_stop_ruling")),
        "ruling_reference": license_row.get("ruling_reference", ""),
        "max_active_orders": license_row.get("max_active_orders"),
        "credit_text": license_row.get("credit_text", ""),
    }


def _evaluate_item(
    item: dict[str, Any],
    item_ref: str,
    clips: dict[str, dict[str, Any]],
    licenses: dict[str, dict[str, Any]],
    territory: str,
    as_of: int,
    deadline: int,
    attribution: str,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "item_ref": item_ref,
        "item_id": item.get("id"),
        "clip_id": item.get("clip_id"),
        "source_start_ms": None,
        "source_end_ms": None,
        "source_start_label": None,
        "source_end_label": None,
        "structure_ok": False,
        "usable_license_ids": [],
        "auto_license_id": None,
        "preferred_license_id": item.get("selected_license_id"),
        "performers": [],
        "diagnostics": [],
    }

    try:
        start, end = _coerce_item_times(item)
    except ValidationError as exc:
        report["diagnostics"].append({"severity": "error", "code": "INVALID_SOURCE_RANGE", "message": exc.message})
        return report
    report["source_start_ms"] = start
    report["source_end_ms"] = end
    report["source_start_label"] = duration_label(start)
    report["source_end_label"] = duration_label(end)

    clip_id = item.get("clip_id")
    clip = clips.get(clip_id) if clip_id else None
    if clip is None:
        report["diagnostics"].append({
            "severity": "error", "code": "CLIP_NOT_FOUND",
            "message": f"引用的片段 {clip_id!r} 不存在或不属于该演出",
        })
        return report

    report["clip_title"] = clip["title"]
    report["recording_id"] = clip["recording_id"]
    report["recording_title"] = clip["recording_title"]
    report["recording_kind"] = clip["recording_kind"]
    report["performers"] = clip.get("performers", [])

    if start < 0 or end <= start:
        report["diagnostics"].append({"severity": "error", "code": "INVALID_SOURCE_RANGE",
                                     "message": f"源时间范围无效：{duration_label(start)}..{duration_label(end)}"})
        return report
    if start < clip["start_ms"] or end > clip["end_ms"]:
        report["diagnostics"].append({
            "severity": "error", "code": "SOURCE_RANGE_OUTSIDE_CLIP",
            "message": (f"使用范围 {duration_label(start)}..{duration_label(end)} 超出片段 "
                        f"{clip['title']} 的登记范围 {duration_label(clip['start_ms'])}.."
                        f"{duration_label(clip['end_ms'])}"),
            "clip_range": [clip["start_ms"], clip["end_ms"]],
        })
        return report
    report["structure_ok"] = True

    scope_matches: list[dict[str, Any]] = []
    for license_id, lic in licenses.items():
        matching_scopes = [
            scope for scope in lic["scopes"]
            if scope["recording_id"] == clip["recording_id"]
            and scope["start_ms"] <= start and end <= scope["end_ms"]
        ]
        if not matching_scopes:
            continue
        scope_matches.append(lic)
        territory_ok = "*" in lic["territories"] or territory in lic["territories"]
        time_ok = lic["valid_from_ms"] <= as_of and lic["valid_to_ms"] >= deadline
        revoked = lic["status"] == "revoked"
        credit_ok = (not lic["credit_required"]) or (not lic["credit_text"]) or lic["credit_text"] in attribution

        if territory_ok and time_ok and not revoked and credit_ok:
            report["usable_license_ids"].append(license_id)
            continue

        license_brief = _license_brief(lic)
        if revoked:
            report["diagnostics"].append({
                "severity": "error", "code": "LICENSE_REVOKED",
                "message": f"许可 {lic['id']}（{lic['title']}）已撤销"
                           + ("，并附有立即停止的正式裁定" if lic["immediate_stop_ruling"] else "（普通撤销）"),
                "license": license_brief,
            })
        if not time_ok:
            if lic["valid_from_ms"] > as_of:
                code, message = "LICENSE_NOT_YET_EFFECTIVE", f"许可 {lic['id']} 尚未生效（{iso_from_ms(lic['valid_from_ms'])}）"
            elif lic["valid_to_ms"] < deadline:
                code, message = "LICENSE_EXPIRED_BEFORE_ORDER_END", (
                    f"许可 {lic['id']} 到期 {iso_from_ms(lic['valid_to_ms'])} 早于订单承诺到期 "
                    f"{iso_from_ms(deadline)}")
            else:
                code, message = "LICENSE_TIME_NOT_COVERED", f"许可 {lic['id']} 不覆盖要求时刻"
            report["diagnostics"].append({"severity": "error", "code": code, "message": message,
                                          "license": license_brief})
        if not territory_ok:
            report["diagnostics"].append({
                "severity": "error", "code": "TERRITORY_NOT_LICENSED",
                "message": f"许可 {lic['id']} 覆盖源段但不覆盖地域 {territory}；已授权地域：{', '.join(lic['territories'])}",
                "license": license_brief,
            })
        if not credit_ok:
            report["diagnostics"].append({
                "severity": "error", "code": "ATTRIBUTION_CREDIT_MISSING",
                "message": f"许可 {lic['id']} 要求署名包含 {lic['credit_text']!r}，但当前段署名未包含",
                "required_credit": lic["credit_text"], "license": license_brief,
            })

    if not scope_matches:
        recording_scopes = [
            {"license_id": lic["id"], "start_ms": s["start_ms"], "end_ms": s["end_ms"]}
            for lic in licenses.values() for s in lic["scopes"]
            if s["recording_id"] == clip["recording_id"]
        ]
        report["diagnostics"].append({
            "severity": "error", "code": "SOURCE_RANGE_NOT_COVERED_BY_LICENSE",
            "message": (f"没有任何许可覆盖 {clip['recording_title']} 的源范围 "
                        f"{duration_label(start)}..{duration_label(end)}"),
            "available_scopes": recording_scopes,
        })

    if report["usable_license_ids"]:
        # Alternative licenses can still be useful explanation, but they are not
        # blocking when at least one fully satisfying license exists.
        for diagnostic in report["diagnostics"]:
            if diagnostic.get("severity") == "error":
                diagnostic["severity"] = "info"
                diagnostic["non_blocking"] = True

    preferred = report["preferred_license_id"]
    usable = report["usable_license_ids"]
    if preferred in usable:
        report["auto_license_id"] = preferred
    elif usable:
        report["auto_license_id"] = sorted(usable)[0]
    return report


def evaluate_payload(
    conn: Any,
    payload: dict[str, Any],
    territory: str,
    as_of: int | None = None,
    deadline: int | None = None,
) -> dict[str, Any]:
    """Evaluate a normalized version payload against the database."""
    as_of = as_of if as_of is not None else int(__import__("time").time() * 1000)
    deadline = deadline if deadline is not None else as_of
    territory = normalize_territory(territory)
    show_id = payload.get("show_id")
    if not show_id:
        raise ValidationError("version payload requires show_id")
    show = conn.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone()
    if show is None:
        raise NotFoundError("show", str(show_id))
    show = dict(show)

    required = [dict(r) for r in conn.execute(
        "SELECT * FROM required_intervals WHERE show_id=? ORDER BY scene_code, round_no", (show_id,))]

    clips: dict[str, dict[str, Any]] = {}
    clip_rows = conn.execute(
        """SELECT c.*, r.show_id AS recording_show_id, r.title AS recording_title,
                  r.kind AS recording_kind, r.right_holder_id,
                  r.replaces_interval_id, r.registration_ref
           FROM clips c JOIN recordings r ON r.id = c.recording_id""").fetchall()
    for row in clip_rows:
        clip = dict(row)
        clip["performers"] = [dict(p) for p in conn.execute(
            "SELECT performer_id, performer_name FROM clip_performers WHERE clip_id=? ORDER BY performer_id",
            (clip["id"],))]
        clips[clip["id"]] = clip

    licenses: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM licenses"):
        lic = dict(row)
        lic["territories"] = [r["territory_code"] for r in conn.execute(
            "SELECT territory_code FROM license_territories WHERE license_id=? ORDER BY territory_code",
            (lic["id"],))]
        lic["scopes"] = [dict(r) for r in conn.execute(
            "SELECT * FROM license_scopes WHERE license_id=? ORDER BY start_ms", (lic["id"],))]
        licenses[lic["id"]] = lic

    segment_reports: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    original_ranges: list[tuple[int, int, str]] = []
    replacement_claims: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []

    raw_segments = payload.get("segments") or []
    if not raw_segments:
        violations.append({"code": "EMPTY_VERSION", "message": "成品版本至少需要一个片段"})

    for index, segment in enumerate(raw_segments, start=1):
        position = segment.get("position", index)
        segment_ref = f"segment-{position}"
        attribution = str(segment.get("attribution") or "")
        segment_violations: list[dict[str, Any]] = []
        if not attribution.strip():
            segment_violations.append({
                "code": "MISSING_ATTRIBUTION", "segment_position": position,
                "message": f"第 {position} 段缺少署名；成品的每一段都必须提供署名",
            })

        items = segment.get("items") or []
        item_reports: list[dict[str, Any]] = []
        if not items:
            segment_violations.append({"code": "EMPTY_SEGMENT", "segment_position": position,
                                       "message": f"第 {position} 段没有任何剪辑片段"})
        for layer, item in enumerate(items):
            item_ref = item.get("id") or f"{segment_ref}-item-{layer + 1}"
            item_report = _evaluate_item(item, item_ref, clips, licenses, territory,
                                          as_of, deadline, attribution)
            item_reports.append(item_report)
            for diag in item_report["diagnostics"]:
                if diag["severity"] == "error" and not item_report["usable_license_ids"]:
                    segment_violations.append({
                        "code": diag["code"], "segment_position": position,
                        "item_ref": item_ref, "clip_id": item_report.get("clip_id"),
                        "message": f"第 {position} 段（{item_report.get('clip_title') or item_report.get('clip_id')}）：{diag['message']}",
                        "details": diag,
                    })

            clip = clips.get(item.get("clip_id"))
            if clip is not None and item_report["structure_ok"]:
                start = item_report["source_start_ms"]
                end = item_report["source_end_ms"]
                if clip["recording_kind"] == "original" and clip["recording_show_id"] == show_id:
                    original_ranges.append((start, end, item_ref))
                elif clip["recording_kind"] == "replacement" and clip.get("replaces_interval_id"):
                    replacement_claims.append((clip["replaces_interval_id"], item_report, clip, item_ref))

        segment_ok = not segment_violations and bool(items) and all(
            ir["usable_license_ids"] for ir in item_reports)
        segment_reports.append({
            "position": position,
            "attribution": attribution,
            "ok": segment_ok,
            "item_count": len(items),
            "overlapping_performers": [
                {"item_ref": ir["item_ref"], "clip_id": ir.get("clip_id"),
                 "clip_title": ir.get("clip_title"), "performers": ir.get("performers", []),
                 "satisfied": bool(ir["usable_license_ids"])}
                for ir in item_reports
            ],
            "items": item_reports,
            "violations": segment_violations,
        })
        violations.extend(segment_violations)

    merged_original = _merge_ranges([(start, end) for start, end, _ in original_ranges])
    coverage_reports: list[dict[str, Any]] = []
    for req in required:
        covered_by: list[str] = []
        union_covered = any(a <= req["start_ms"] and b >= req["end_ms"] for a, b in merged_original)
        for start, end, ref in original_ranges:
            if start <= req["start_ms"] and end >= req["end_ms"]:
                covered_by.append(ref)
        for req_id, item_report, clip, item_ref in replacement_claims:
            if req_id == req["id"]:
                uses_full_registered_clip = (
                    item_report["source_start_ms"] <= clip["start_ms"]
                    and item_report["source_end_ms"] >= clip["end_ms"])
                if uses_full_registered_clip:
                    union_covered = True
                    covered_by.append(f"{item_ref} -> registered replacement {clip['id']} ({clip['registration_ref']})")
        coverage = {
            "required_interval_id": req["id"],
            "scene_code": req["scene_code"],
            "scene_title": req["scene_title"],
            "round_no": req["round_no"],
            "source_start_ms": req["start_ms"],
            "source_end_ms": req["end_ms"],
            "source_start_label": duration_label(req["start_ms"]),
            "source_end_label": duration_label(req["end_ms"]),
            "covered": union_covered,
            "covered_by": sorted(set(covered_by)),
        }
        coverage_reports.append(coverage)
        if not union_covered:
            violations.append({
                "code": "REQUIRED_SCENE_INTERVAL_NOT_COVERED",
                "message": (f"不可少场次 {req['scene_code']}《{req['scene_title']}》第 {req['round_no']} 轮 "
                            f"原始语料区间 {coverage['source_start_label']}..{coverage['source_end_label']} "
                            "未被完整覆盖；需使用原版源段或正式登记的替录"),
                "required_interval_id": req["id"],
            })

    usable_license_ids = sorted({
        lid for segment in segment_reports for item in segment["items"]
        for lid in item["usable_license_ids"]
    })
    return {
        "ok": not violations,
        "show_id": show_id,
        "show_title": show["title"],
        "territory": territory,
        "as_of": iso_from_ms(as_of),
        "as_of_ms": as_of,
        "rights_deadline": iso_from_ms(deadline),
        "rights_deadline_ms": deadline,
        "segments": segment_reports,
        "required_coverage": coverage_reports,
        "license_candidates": usable_license_ids,
        "violations": violations,
    }
