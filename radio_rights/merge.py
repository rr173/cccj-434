"""Parallel editing merge workspace.

A workspace starts from one existing edited version and keeps a purely editorial,
zero-based, continuous millisecond timeline. Every accepted merge produces an
immutable draft snapshot that can be queried by version number (1, 2, 3...).

Proposals are authored against a departure draft (their base draft) and carry a
set of mutually disjoint produced-timeline ranges. Each range either swaps in a
signed multi-layer segment whose length may differ from the original, or
deletes the range. Applying a proposal is content-anchored: content is identified
by ``piece_id`` plus a source-origin and an offset window, so content that only
moved because other proposals were merged is processed at its *current*
position, while content that a later merge replaced or deleted makes the older
proposal conflict.

Only existing clips are used; no audio is decoded, encoded, or re-timed.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .errors import (
    MergeComplianceError,
    MergeConflictError,
    MergeDeliveryBlockedError,
    MergeSignoffError,
    MergeStaleDraftError,
    NotFoundError,
    ValidationError,
)
from .evaluation import evaluate_payload
from .service import new_id
from .storage import connect
from .util import duration_label, iso_from_ms, normalize_territory, now_ms, parse_time

PIECE_COLUMNS = (
    "id", "segment_key", "segment_position", "layer", "attribution", "clip_id",
    "piece_id", "piece_offset_start_ms", "piece_offset_end_ms",
    "timeline_start_ms", "timeline_end_ms", "source_start_ms", "source_end_ms",
    "origin_proposal_id",
)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: Any, default: Any = None) -> Any:
    if not value:
        return default if default is not None else {}
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default if default is not None else {}


def _ms(value: Any, field: str) -> int:
    if value is None or value == "":
        raise ValidationError(f"{field} is required")
    if isinstance(value, bool):
        raise ValidationError(f"{field} must be a millisecond offset")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    try:
        return int(text)
    except ValueError:
        pass
    # Accept HH:MM:SS.mmm / MM:SS.mmm as the existing API does.
    parts = text.split(":")
    if 1 <= len(parts) <= 3:
        try:
            nums = [float(p) for p in parts]
        except ValueError as exc:
            raise ValidationError(f"{field} is not a valid millisecond offset: {exc}")
        seconds = sum(n * (60 ** (len(nums) - 1 - i)) for i, n in enumerate(nums))
        return int(seconds * 1000)
    raise ValidationError(f"{field} is not a valid millisecond offset")


def _sha(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# segment / layer model
# ---------------------------------------------------------------------------
#
# segment = {
#   "key": str, "position": int, "attribution": str,
#   "start": int, "end": int,
#   "layers": [layer, ...],
# }
# layer = {
#   "piece_id": str,          # stable content identity, survives cuts/moves
#   "clip_id": str,
#   "origin_ms": int,         # absolute source coordinate at offset 0
#   "offset_start": int, "offset_end": int,   # window into that content
#   "origin_proposal_id": str | None,
# }
# Invariant for every layer: offset_end - offset_start == segment.end - segment.start
# (playback speed is unchanged; a produced segment is as long as each source range).

def _layer_length(layer: dict[str, Any]) -> int:
    return int(layer["offset_end"]) - int(layer["offset_start"])


def _layer_source(layer: dict[str, Any]) -> tuple[int, int]:
    origin = int(layer["origin_ms"])
    return origin + int(layer["offset_start"]), origin + int(layer["offset_end"])


def _slice_layer(layer, shift: int, length: int) -> dict[str, Any]:
    out = dict(layer)
    out["offset_start"] = int(layer["offset_start"]) + shift
    out["offset_end"] = out["offset_start"] + length
    return out


def _slice_segment(segment, start, end, key=None) -> dict[str, Any]:
    shift = int(start) - int(segment["start"])
    length = int(end) - int(start)
    return {
        "key": key or segment["key"],
        "position": int(segment["position"]),
        "attribution": segment["attribution"],
        "start": int(start),
        "end": int(end),
        "layers": [_slice_layer(layer, shift, length) for layer in segment["layers"]],
    }


def _segments_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(row["segment_key"], []).append(row)
    segments = []
    for key, group in groups.items():
        group.sort(key=lambda r: (int(r["layer"]), int(r["timeline_start_ms"]), r["id"]))
        start = min(int(r["timeline_start_ms"]) for r in group)
        end = max(int(r["timeline_end_ms"]) for r in group)
        segments.append({
            "key": key,
            "position": min(int(r["segment_position"]) for r in group),
            "attribution": group[0]["attribution"],
            "start": start,
            "end": end,
            "layers": [{
                "piece_id": row["piece_id"],
                "clip_id": row["clip_id"],
                "origin_ms": int(row["source_start_ms"]) - int(row["piece_offset_start_ms"]),
                "offset_start": int(row["piece_offset_start_ms"]),
                "offset_end": int(row["piece_offset_end_ms"]),
                "origin_proposal_id": row.get("origin_proposal_id"),
                "layer": int(row["layer"]),
            } for row in group],
        })
    segments.sort(key=lambda s: (s["position"], s["start"], s["key"]))
    return segments


def _rows_from_segments(draft_id, segments):
    rows = []
    for segment in segments:
        for index, layer in enumerate(segment["layers"]):
            source_start, source_end = _layer_source(layer)
            rows.append({
                "draft_id": draft_id,
                "id": new_id("mpc"),
                "segment_key": segment["key"],
                "segment_position": int(segment["position"]),
                "layer": int(layer.get("layer", index)),
                "attribution": segment["attribution"],
                "clip_id": layer["clip_id"],
                "piece_id": layer["piece_id"],
                "piece_offset_start_ms": int(layer["offset_start"]),
                "piece_offset_end_ms": int(layer["offset_end"]),
                "timeline_start_ms": int(segment["start"]),
                "timeline_end_ms": int(segment["end"]),
                "source_start_ms": source_start,
                "source_end_ms": source_end,
                "origin_proposal_id": layer.get("origin_proposal_id"),
            })
    return rows


def _reflow(segments):
    """Lay segments out consecutively from zero and renumber their positions."""
    out = []
    cursor = 0
    for index, segment in enumerate(segments, start=1):
        length = int(segment["end"]) - int(segment["start"])
        new = dict(segment)
        new["position"] = index
        new["start"] = cursor
        new["end"] = cursor + length
        new["layers"] = [dict(layer) for layer in segment["layers"]]
        out.append(new)
        cursor += length
    return out


def _write_rows(conn, draft_id, rows):
    columns = ("draft_id",) + PIECE_COLUMNS
    for row in rows:
        conn.execute(
            "INSERT INTO merge_draft_pieces(" + ",".join(columns) + ") VALUES(" +
            ",".join("?" for _ in columns) + ")",
            tuple(row[col] if col == "draft_id" else row[col] for col in columns))


# ---------------------------------------------------------------------------
# content identity, mapping and conflict detection
# ---------------------------------------------------------------------------

def _windows_in_range(segments, start, end):
    """Content windows (piece_id, origin, offset_start, offset_end) covered by a
    produced-timeline range on the given (base) draft."""
    windows = []
    for segment in segments:
        a = max(int(segment["start"]), int(start))
        b = min(int(segment["end"]), int(end))
        if b <= a:
            continue
        for layer in segment["layers"]:
            oa = int(layer["offset_start"]) + (a - int(segment["start"]))
            ob = int(layer["offset_start"]) + (b - int(segment["start"]))
            oa = max(oa, int(layer["offset_start"]))
            ob = min(ob, int(layer["offset_end"]))
            if ob > oa:
                windows.append((layer["piece_id"], int(layer["origin_ms"]), oa, ob))
    return windows


def _current_regions(segments, windows):
    """Locate those content windows in the current draft and return current
    produced-timeline intervals, merging touching/adjacent pieces."""
    intervals = []
    for piece_id, origin, oa, ob in windows:
        for segment in segments:
            for layer in segment["layers"]:
                if layer["piece_id"] != piece_id or int(layer["origin_ms"]) != origin:
                    continue
                lo = max(oa, int(layer["offset_start"]))
                hi = min(ob, int(layer["offset_end"]))
                if hi <= lo:
                    continue
                base = int(segment["start"]) + (lo - int(layer["offset_start"]))
                intervals.append((base, base + (hi - lo)))
    if not intervals:
        return []
    intervals.sort()
    merged = [list(intervals[0])]
    for a, b in intervals[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def _removals_after(conn, workspace_id, base_version_no):
    rows = conn.execute(
        """SELECT r.*, d.version_no AS at_version_no
           FROM merge_removals r
           JOIN merge_drafts d ON d.id = r.draft_id
           WHERE r.draft_id IN (
               SELECT md.id FROM merge_drafts md
               WHERE md.workspace_id = ? AND md.version_no > ?)
           ORDER BY r.draft_id, r.id""",
        (workspace_id, base_version_no)).fetchall()
    return [dict(r) for r in rows]


def _removal_matches(removal, window):
    if removal["piece_id"] != window[0]:
        return False
    if int(removal["source_origin_ms"]) != int(window[1]):
        return False
    a0, a1 = int(removal["offset_start_ms"]), int(removal["offset_end_ms"])
    b0, b1 = int(window[2]), int(window[3])
    return a0 < b1 and b0 < a1


def detect_conflict(conn, workspace_id, base_segments, base_version_no, ranges):
    """Return a conflict report when merged edits after the base draft have
    replaced or deleted original content one of the ranges wants to touch."""
    removals = _removals_after(conn, workspace_id, base_version_no)
    if not removals:
        return None
    conflicts = []
    for r in ranges:
        windows = _windows_in_range(base_segments, r["start_ms"], r["end_ms"])
        matched = [m for m in removals
                   if any(_removal_matches(m, w) for w in windows)]
        if not matched:
            continue
        conflicts.append({
            "range_start_ms": r["start_ms"],
            "range_end_ms": r["end_ms"],
            "range_start_label": duration_label(r["start_ms"]),
            "range_end_label": duration_label(r["end_ms"]),
            "action": r["action"],
            "conflicting_proposal_ids": sorted({m["proposal_id"] for m in matched}),
            "content": [{
                "clip_id": m["clip_id"],
                "piece_id": m["piece_id"],
                "source_origin_ms": int(m["source_origin_ms"]),
                "offset_start_ms": int(m["offset_start_ms"]),
                "offset_end_ms": int(m["offset_end_ms"]),
                "action": m["action"],
            } for m in matched],
        })
    if not conflicts:
        return None
    return {
        "conflicts": conflicts,
        "conflicting_proposal_ids": sorted({pid for c in conflicts
                                            for pid in c["conflicting_proposal_ids"]}),
    }


def _apply_edit(segments, start, end, range_row, proposal_id):
    """Replace or delete produced timeline [start,end) in the current segments.

    Returns (new_segments, removals, inserted_piece_ids). Segment order is
    preserved; a range that falls inside a segment splits it, and each retained
    portion keeps its layers' source offsets trimmed by its own shift.
    """
    removals = []
    inserted = []
    before = []
    after = []
    for segment in segments:
        seg_start, seg_end = int(segment["start"]), int(segment["end"])
        if seg_end <= start:
            before.append(segment)
            continue
        if seg_start >= end:
            after.append(segment)
            continue
        # Overlapping segment: keep at most a left and a right retained part.
        if seg_start < start:
            before.append(_slice_segment(segment, seg_start, start))
        mid_a, mid_b = max(seg_start, start), min(seg_end, end)
        if mid_b > mid_a:
            for layer in segment["layers"]:
                oa = max(int(layer["offset_start"]),
                         int(layer["offset_start"]) + (mid_a - seg_start))
                ob = min(int(layer["offset_end"]),
                         int(layer["offset_start"]) + (mid_b - seg_start))
                if ob > oa:
                    removals.append({
                        "piece_id": layer["piece_id"],
                        "clip_id": layer["clip_id"],
                        "source_origin_ms": int(layer["origin_ms"]),
                        "offset_start_ms": oa,
                        "offset_end_ms": ob,
                        "base_timeline_start_ms": mid_a,
                        "base_timeline_end_ms": mid_b,
                        "action": "deleted" if range_row["action"] == "delete" else "replaced",
                    })
        if seg_end > end:
            right_key = new_id("msg")
            after.append(_slice_segment(segment, end, seg_end, key=right_key))

    replacement = []
    if range_row["action"] == "replace":
        key = new_id("msg")
        length = int(range_row["pieces"][0]["source_end_ms"]) - int(range_row["pieces"][0]["source_start_ms"])
        for index, piece in enumerate(range_row["pieces"]):
            piece_id = new_id("pc")
            inserted.append(piece_id)
            replacement.append({
                "piece_id": piece_id,
                "clip_id": piece["clip_id"],
                "origin_ms": int(piece["source_start_ms"]),
                "offset_start": 0,
                "offset_end": length,
                "origin_proposal_id": proposal_id,
                "layer": int(piece.get("layer", index)),
            })
    if range_row["action"] == "replace":
        replacement_segment = {
            "key": new_id("msg"), "position": 0,
            "attribution": range_row["attribution"],
            "start": 0, "end": length,
            "layers": replacement,
        }
        return _reflow(before + [replacement_segment] + after), removals, inserted
    return _reflow(before + after), removals, inserted


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------

class MergeService:
    def __init__(self, db_path):
        self.db_path = str(db_path)

    def conn(self):
        return connect(self.db_path)

    # ---------- reads ----------

    def _workspace_row(self, conn, workspace_id):
        row = conn.execute("SELECT * FROM merge_workspaces WHERE id=?", (workspace_id,)).fetchone()
        if row is None:
            raise NotFoundError("merge_workspace", workspace_id)
        return dict(row)

    def _draft_row(self, conn, draft_id):
        row = conn.execute("SELECT * FROM merge_drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None:
            raise NotFoundError("merge_draft", draft_id)
        return dict(row)

    def _current_draft(self, conn, workspace_id):
        row = conn.execute(
            "SELECT * FROM merge_drafts WHERE workspace_id=? ORDER BY version_no DESC LIMIT 1",
            (workspace_id,)).fetchone()
        if row is None:
            raise NotFoundError("merge_draft", f"{workspace_id} current")
        return dict(row)

    def _resolve_draft(self, conn, workspace_id, ref):
        if ref is None or str(ref) in ("", "current", "latest"):
            return self._current_draft(conn, workspace_id)
        row = conn.execute(
            "SELECT * FROM merge_drafts WHERE workspace_id=? AND id=?",
            (workspace_id, str(ref))).fetchone()
        if row is None and str(ref).isdigit():
            row = conn.execute(
                "SELECT * FROM merge_drafts WHERE workspace_id=? AND version_no=?",
                (workspace_id, int(ref))).fetchone()
        if row is None:
            raise NotFoundError("merge_draft", str(ref))
        return dict(row)

    def _segments_of_draft(self, conn, draft_id):
        rows = [dict(r) for r in conn.execute(
            "SELECT " + ",".join(PIECE_COLUMNS) + " FROM merge_draft_pieces WHERE draft_id=? "
            "ORDER BY segment_position, timeline_start_ms, layer, id", (draft_id,))]
        return _segments_from_rows(rows)

    def _draft_summary(self, conn, draft):
        segments = self._segments_of_draft(conn, draft["id"])
        total = max((int(s["end"]) for s in segments), default=0)
        return {
            "draft_id": draft["id"],
            "version_no": int(draft["version_no"]),
            "workspace_id": draft["workspace_id"],
            "parent_draft_id": draft["parent_draft_id"],
            "kind": draft["kind"],
            "source_proposal_id": draft["source_proposal_id"],
            "created_at": iso_from_ms(draft["created_at_ms"]),
            "duration_ms": total,
            "duration_label": duration_label(total),
            "segment_count": len(segments),
        }

    def _draft_detail(self, conn, draft, workspace_id):
        segments = self._segments_of_draft(conn, draft["id"])
        out_segments = []
        for segment in segments:
            from_pieces = []
            origin_ids = set()
            for layer in segment["layers"]:
                source_start, source_end = _layer_source(layer)
                if layer.get("origin_proposal_id"):
                    origin_ids.add(layer["origin_proposal_id"])
                from_pieces.append({
                    "piece_id": layer["piece_id"],
                    "layer": int(layer.get("layer", 0)),
                    "clip_id": layer["clip_id"],
                    "source_start_ms": source_start,
                    "source_end_ms": source_end,
                    "source_start_label": duration_label(source_start),
                    "source_end_label": duration_label(source_end),
                    "origin_proposal_id": layer.get("origin_proposal_id"),
                })
            out_segments.append({
                "segment_key": segment["key"],
                "position": int(segment["position"]),
                "attribution": segment["attribution"],
                "timeline_start_ms": int(segment["start"]),
                "timeline_end_ms": int(segment["end"]),
                "timeline_start_label": duration_label(int(segment["start"])),
                "timeline_end_label": duration_label(int(segment["end"])),
                "origin_proposal_ids": sorted(origin_ids),
                "pieces": from_pieces,
            })
        total = max((int(s["end"]) for s in segments), default=0)
        return {
            "workspace_id": workspace_id,
            "draft_id": draft["id"],
            "version_no": int(draft["version_no"]),
            "parent_draft_id": draft["parent_draft_id"],
            "kind": draft["kind"],
            "source_proposal_id": draft["source_proposal_id"],
            "created_at": iso_from_ms(draft["created_at_ms"]),
            "timeline_start_ms": 0,
            "timeline_end_ms": total,
            "duration_ms": total,
            "duration_label": duration_label(total),
            "segment_count": len(segments),
            "segments": out_segments,
        }

    def create_workspace(self, payload):
        payload = payload or {}
        show_id = payload.get("show_id")
        base_version_id = payload.get("base_version_id") or payload.get("version_id")
        if not show_id:
            raise ValidationError("show_id is required")
        if not base_version_id:
            raise ValidationError("base_version_id is required")
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("SELECT 1 FROM shows WHERE id=?", (show_id,)).fetchone() is None:
                    raise NotFoundError("show", show_id)
                workspace_id = str(payload.get("id") or new_id("mws"))
                if conn.execute("SELECT 1 FROM merge_workspaces WHERE id=?", (workspace_id,)).fetchone():
                    raise ValidationError(f"workspace id {workspace_id} already exists")
                version = conn.execute("SELECT * FROM versions WHERE id=?", (base_version_id,)).fetchone()
                if version is None:
                    raise NotFoundError("version", base_version_id)
                version = dict(version)
                if version["show_id"] != show_id:
                    raise ValidationError("base version does not belong to show_id")
                conn.execute(
                    "INSERT INTO merge_workspaces(id,show_id,base_version_id,title,created_at_ms) VALUES(?,?,?,?,?)",
                    (workspace_id, show_id, base_version_id,
                     str(payload.get("title") or f"合稿工作区 · {version['title']}"), now_ms()))
                self._create_base_draft(conn, workspace_id, base_version_id)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_workspace(workspace_id)
        finally:
            conn.close()

    def _create_base_draft(self, conn, workspace_id, version_id):
        segments = []
        cursor = 0
        position = 0
        for srow in conn.execute(
                "SELECT * FROM version_segments WHERE version_id=? ORDER BY position", (version_id,)):
            segment = dict(srow)
            items = [dict(r) for r in conn.execute(
                "SELECT * FROM version_segment_items WHERE segment_id=? ORDER BY layer, rowid",
                (segment["id"],))]
            if not items:
                continue
            position += 1
            length = None
            layers = []
            for index, item in enumerate(items):
                source_start, source_end = int(item["source_start_ms"]), int(item["source_end_ms"])
                span = source_end - source_start
                if length is None:
                    length = span
                elif span != length:
                    raise ValidationError(
                        f"base version segment {segment['id']!r} has layers of unequal length "
                        f"({length} vs {span}); a merge workspace needs equal-length layers")
                layers.append({
                    "piece_id": new_id("pc"),
                    "clip_id": item["clip_id"],
                    "origin_ms": source_start,
                    "offset_start": 0,
                    "offset_end": span,
                    "origin_proposal_id": None,
                    "layer": index,
                })
            segments.append({
                "key": new_id("msg"),
                "position": position,
                "attribution": segment["attribution"],
                "start": cursor,
                "end": cursor + length,
                "layers": layers,
            })
            cursor += length
        draft_id = new_id("dft")
        conn.execute(
            "INSERT INTO merge_drafts(id,workspace_id,version_no,parent_draft_id,kind,source_proposal_id,created_at_ms) "
            "VALUES(?,?,?,?,?,?,?)",
            (draft_id, workspace_id, 1, None, "base", None, now_ms()))
        _write_rows(conn, draft_id, _rows_from_segments(draft_id, segments))
        return draft_id

    def get_workspace(self, workspace_id):
        conn = self.conn()
        try:
            return self._workspace_detail(conn, workspace_id)
        finally:
            conn.close()

    def _workspace_detail(self, conn, workspace_id):
        ws = self._workspace_row(conn, workspace_id)
        current = self._current_draft(conn, workspace_id)
        show = conn.execute("SELECT id,title FROM shows WHERE id=?", (ws["show_id"],)).fetchone()
        ws["show"] = dict(show) if show else None
        ws["created_at"] = iso_from_ms(ws["created_at_ms"])
        ws["current_draft_id"] = current["id"]
        ws["current_version_no"] = int(current["version_no"])
        ws["draft_count"] = conn.execute(
            "SELECT COUNT(*) AS n FROM merge_drafts WHERE workspace_id=?", (workspace_id,)).fetchone()["n"]
        ws["proposal_count"] = conn.execute(
            "SELECT COUNT(*) AS n FROM merge_proposals WHERE workspace_id=?", (workspace_id,)).fetchone()["n"]
        ws["delivery_count"] = conn.execute(
            "SELECT COUNT(*) AS n FROM merge_deliveries WHERE workspace_id=?", (workspace_id,)).fetchone()["n"]
        return ws

    def list_workspaces(self, show_id=None):
        conn = self.conn()
        try:
            sql = "SELECT id FROM merge_workspaces"
            params: tuple = ()
            if show_id:
                sql += " WHERE show_id=?"
                params = (show_id,)
            sql += " ORDER BY created_at_ms, id"
            return [self._workspace_detail(conn, r["id"]) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def list_drafts(self, workspace_id):
        conn = self.conn()
        try:
            self._workspace_row(conn, workspace_id)
            rows = conn.execute(
                "SELECT * FROM merge_drafts WHERE workspace_id=? ORDER BY version_no",
                (workspace_id,)).fetchall()
            return [self._draft_summary(conn, dict(r)) for r in rows]
        finally:
            conn.close()

    def get_draft(self, workspace_id, ref):
        conn = self.conn()
        try:
            self._workspace_row(conn, workspace_id)
            return self._draft_detail(conn, self._resolve_draft(conn, workspace_id, ref), workspace_id)
        finally:
            conn.close()

    # ---------- proposals ----------

    def _normalize_ranges(self, conn, workspace_id, base_draft, payload):
        raw_ranges = payload.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            raise ValidationError("ranges must be a non-empty list")
        base_segments = self._segments_of_draft(conn, base_draft["id"])
        base_total = max((int(s["end"]) for s in base_segments), default=0)
        normalized = []
        for index, raw in enumerate(raw_ranges, start=1):
            if not isinstance(raw, dict):
                raise ValidationError(f"range #{index} must be an object")
            start = _ms(raw.get("start_ms", raw.get("start")), f"range #{index} start_ms")
            end = _ms(raw.get("end_ms", raw.get("end")), f"range #{index} end_ms")
            if start < 0:
                raise ValidationError(f"range #{index} start_ms must be >= 0")
            if end <= start:
                raise ValidationError(f"range #{index} must end after it starts")
            if end > base_total:
                raise ValidationError(
                    f"range #{index} [{start},{end}) exceeds base draft length {base_total}ms")
            action = str(raw.get("action") or "replace").lower()
            if action not in ("replace", "delete"):
                raise ValidationError(f"range #{index} action must be replace or delete")
            attribution = str(raw.get("attribution") or "").strip()
            pieces = []
            if action == "replace":
                if not attribution:
                    raise ValidationError(f"range #{index} replacement needs attribution")
                raw_pieces = raw.get("pieces") or raw.get("items") or []
                if not isinstance(raw_pieces, list) or not raw_pieces:
                    raise ValidationError(f"range #{index} replacement needs a non-empty pieces list")
                lengths = set()
                for layer, raw_piece in enumerate(raw_pieces):
                    if not isinstance(raw_piece, dict):
                        raise ValidationError(f"range #{index} piece #{layer + 1} must be an object")
                    clip_id = raw_piece.get("clip_id")
                    if not clip_id:
                        raise ValidationError(f"range #{index} piece #{layer + 1} needs clip_id")
                    clip = conn.execute("SELECT * FROM clips WHERE id=?", (str(clip_id),)).fetchone()
                    if clip is None:
                        raise ValidationError(
                            f"range #{index} piece #{layer + 1} references unknown clip {clip_id!r}")
                    source_start = _ms(raw_piece.get("source_start_ms", raw_piece.get("source_start")),
                                       f"range #{index} piece #{layer + 1} source_start_ms")
                    source_end = _ms(raw_piece.get("source_end_ms", raw_piece.get("source_end")),
                                     f"range #{index} piece #{layer + 1} source_end_ms")
                    if source_end <= source_start:
                        raise ValidationError(
                            f"range #{index} piece #{layer + 1} source range must end after it starts")
                    if source_start < int(clip["start_ms"]) or source_end > int(clip["end_ms"]):
                        raise ValidationError(
                            f"range #{index} piece #{layer + 1} source range "
                            f"{source_start}..{source_end} is outside clip {clip_id!r} "
                            f"({clip['start_ms']}..{clip['end_ms']})")
                    lengths.add(source_end - source_start)
                    pieces.append({
                        "layer": int(raw_piece.get("layer", layer)),
                        "clip_id": str(clip_id),
                        "source_start_ms": source_start,
                        "source_end_ms": source_end,
                    })
                if len(lengths) != 1:
                    raise ValidationError(
                        f"range #{index} layers have unequal source lengths {sorted(lengths)}; "
                        "every layer must be as long as the produced segment")
            elif raw.get("pieces") or raw.get("items"):
                raise ValidationError(f"range #{index} delete must not carry pieces")
            normalized.append({
                "seq": index, "start_ms": start, "end_ms": end,
                "action": action, "attribution": attribution,
                "pieces": pieces,
                "target_segment_key": raw.get("target_segment_key"),
            })
        ordered = sorted(normalized, key=lambda r: (r["start_ms"], r["end_ms"]))
        for prev, cur in zip(ordered, ordered[1:]):
            if cur["start_ms"] < prev["end_ms"]:
                raise ValidationError(
                    f"ranges overlap: [{prev['start_ms']},{prev['end_ms']}) and "
                    f"[{cur['start_ms']},{cur['end_ms']}); proposal ranges must be disjoint")
        return ordered

    def submit_proposal(self, workspace_id, payload):
        payload = payload or {}
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._workspace_row(conn, workspace_id)
                base_ref = (payload.get("base_draft") or payload.get("base_draft_id")
                            or payload.get("based_on") or payload.get("base_version_no"))
                if base_ref is None or str(base_ref) == "":
                    raise ValidationError("base_draft (the departure draft) is required")
                base_draft = self._resolve_draft(conn, workspace_id, base_ref)
                ranges = self._normalize_ranges(conn, workspace_id, base_draft, payload)
                graph = {
                    "base_draft_id": base_draft["id"],
                    "title": str(payload.get("title") or ""),
                    "note": str(payload.get("note") or ""),
                    "ranges": ranges,
                }
                digest = _sha(graph)
                proposal_id = str(payload.get("id") or new_id("mpr"))
                existing = conn.execute(
                    "SELECT * FROM merge_proposals WHERE id=?", (proposal_id,)).fetchone()
                if existing is not None:
                    existing = dict(existing)
                    if existing["workspace_id"] != workspace_id:
                        raise ValidationError(
                            f"proposal id {proposal_id!r} belongs to another workspace")
                    if existing["payload_hash"] != digest:
                        raise ValidationError(
                            f"proposal id {proposal_id!r} was already submitted with different content; "
                            "a submitted proposal's content is fixed")
                    conn.commit()
                    return self._proposal_detail(conn, existing)
                now = now_ms()
                conn.execute(
                    "INSERT INTO merge_proposals(id,workspace_id,base_draft_id,title,note,status,created_at_ms,payload_hash) "
                    "VALUES(?,?,?,?,?,'submitted',?,?)",
                    (proposal_id, workspace_id, base_draft["id"],
                     str(payload.get("title") or ""), str(payload.get("note") or ""), now, digest))
                for r in ranges:
                    range_id = new_id("mrg")
                    conn.execute(
                        "INSERT INTO merge_proposal_ranges(id,proposal_id,seq,start_ms,end_ms,action,attribution,target_segment_key) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (range_id, proposal_id, r["seq"], r["start_ms"], r["end_ms"],
                         r["action"], r["attribution"], r.get("target_segment_key")))
                    for piece in r["pieces"]:
                        conn.execute(
                            "INSERT INTO merge_proposal_range_pieces(id,range_id,layer,clip_id,source_start_ms,source_end_ms) "
                            "VALUES(?,?,?,?,?,?)",
                            (new_id("mrp"), range_id, piece["layer"], piece["clip_id"],
                             piece["source_start_ms"], piece["source_end_ms"]))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_proposal(workspace_id, proposal_id)
        finally:
            conn.close()

    def _proposal_row(self, conn, workspace_id, proposal_id):
        row = conn.execute(
            "SELECT * FROM merge_proposals WHERE workspace_id=? AND id=?",
            (workspace_id, str(proposal_id))).fetchone()
        if row is None:
            raise NotFoundError("merge_proposal", str(proposal_id))
        return dict(row)

    def _approvals(self, conn, proposal_id):
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM merge_approvals WHERE proposal_id=? ORDER BY decided_at_ms, reviewer",
            (proposal_id,))]
        approved = [r for r in rows if r["state"] == "approved"]
        return rows, approved

    def _proposal_summary(self, conn, proposal):
        approvals, approved = self._approvals(conn, proposal["id"])
        base = self._draft_row(conn, proposal["base_draft_id"])
        return {
            "proposal_id": proposal["id"],
            "workspace_id": proposal["workspace_id"],
            "base_draft_id": proposal["base_draft_id"],
            "base_version_no": int(base["version_no"]),
            "title": proposal["title"],
            "note": proposal["note"],
            "status": proposal["status"],
            "created_at": iso_from_ms(proposal["created_at_ms"]),
            "merged_at": iso_from_ms(proposal["merged_at_ms"]),
            "merged_draft_id": proposal["merged_draft_id"],
            "delivered_version_id": proposal["delivered_version_id"],
            "signed_off": bool(approved),
            "approved_by": sorted(r["reviewer"] for r in approved),
            "withdrawn_by": sorted(r["reviewer"] for r in approvals if r["state"] == "withdrawn"),
            "range_count": conn.execute(
                "SELECT COUNT(*) AS n FROM merge_proposal_ranges WHERE proposal_id=?",
                (proposal["id"],)).fetchone()["n"],
            "conflict": _loads(proposal.get("conflict_json")),
        }

    def _proposal_detail(self, conn, proposal):
        detail = self._proposal_summary(conn, proposal)
        ranges = []
        for row in conn.execute(
                "SELECT * FROM merge_proposal_ranges WHERE proposal_id=? ORDER BY start_ms, seq",
                (proposal["id"],)):
            row = dict(row)
            row["start_label"] = duration_label(row["start_ms"])
            row["end_label"] = duration_label(row["end_ms"])
            row["pieces"] = [dict(p) for p in conn.execute(
                "SELECT * FROM merge_proposal_range_pieces WHERE range_id=? ORDER BY layer, id",
                (row["id"],))]
            for piece in row["pieces"]:
                piece["source_start_label"] = duration_label(piece["source_start_ms"])
                piece["source_end_label"] = duration_label(piece["source_end_ms"])
            ranges.append(row)
        detail["ranges"] = ranges
        detail["inserted_piece_ids"] = [r["piece_id"] for r in conn.execute(
            "SELECT piece_id FROM merge_insertions WHERE proposal_id=? ORDER BY rowid",
            (proposal["id"],))]
        detail["approvals"] = [dict(r) for r in conn.execute(
            "SELECT * FROM merge_approvals WHERE proposal_id=? ORDER BY decided_at_ms, reviewer",
            (proposal["id"],))]
        detail["approval_events"] = [dict(r, at=iso_from_ms(r["at_ms"]))
                                     for r in conn.execute(
            "SELECT * FROM merge_approval_events WHERE proposal_id=? ORDER BY at_ms, rowid",
            (proposal["id"],))]
        return detail

    def list_proposals(self, workspace_id):
        conn = self.conn()
        try:
            self._workspace_row(conn, workspace_id)
            rows = conn.execute(
                "SELECT * FROM merge_proposals WHERE workspace_id=? ORDER BY created_at_ms, id",
                (workspace_id,)).fetchall()
            return [self._proposal_summary(conn, dict(r)) for r in rows]
        finally:
            conn.close()

    def get_proposal(self, workspace_id, proposal_id):
        conn = self.conn()
        try:
            self._workspace_row(conn, workspace_id)
            return self._proposal_detail(conn, self._proposal_row(conn, workspace_id, proposal_id))
        finally:
            conn.close()

    def _decide(self, workspace_id, proposal_id, payload, state):
        payload = payload or {}
        reviewer = str(payload.get("reviewer") or payload.get("reviewer_id") or "").strip()
        if not reviewer:
            raise ValidationError("reviewer is required")
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._workspace_row(conn, workspace_id)
                proposal = self._proposal_row(conn, workspace_id, proposal_id)
                now = now_ms()
                note = str(payload.get("note") or "")
                existing = conn.execute(
                    "SELECT * FROM merge_approvals WHERE proposal_id=? AND reviewer=?",
                    (proposal["id"], reviewer)).fetchone()
                if existing is not None and existing["state"] == state == "withdrawn":
                    raise ValidationError(f"reviewer {reviewer!r} has already withdrawn sign-off")
                if existing is not None:
                    conn.execute(
                        "UPDATE merge_approvals SET state=?, decided_at_ms=?, note=? "
                        "WHERE proposal_id=? AND reviewer=?",
                        (state, now, note, proposal["id"], reviewer))
                else:
                    conn.execute(
                        "INSERT INTO merge_approvals(id,proposal_id,reviewer,state,decided_at_ms,note) "
                        "VALUES(?,?,?,?,?,?)",
                        (new_id("apr"), proposal["id"], reviewer, state, now, note))
                conn.execute(
                    "INSERT INTO merge_approval_events(id,proposal_id,reviewer,state,at_ms,note) "
                    "VALUES(?,?,?,?,?,?)",
                    (new_id("apev"), proposal["id"], reviewer, state, now, note))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_proposal(workspace_id, proposal_id)
        finally:
            conn.close()

    def approve_proposal(self, workspace_id, proposal_id, payload):
        return self._decide(workspace_id, proposal_id, payload, "approved")

    def withdraw_proposal(self, workspace_id, proposal_id, payload):
        return self._decide(workspace_id, proposal_id, payload, "withdrawn")

    # ---------- merge ----------

    def _proposal_ranges(self, conn, proposal_id):
        ranges = []
        for row in conn.execute(
                "SELECT * FROM merge_proposal_ranges WHERE proposal_id=? ORDER BY start_ms, seq",
                (proposal_id,)):
            row = dict(row)
            row["pieces"] = [dict(p) for p in conn.execute(
                "SELECT * FROM merge_proposal_range_pieces WHERE range_id=? ORDER BY layer, id",
                (row["id"],))]
            ranges.append(row)
        return ranges

    def merge_proposal(self, workspace_id, proposal_id):
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._workspace_row(conn, workspace_id)
                proposal = self._proposal_row(conn, workspace_id, proposal_id)
                if proposal["status"] == "merged":
                    raise ValidationError(
                        f"proposal {proposal_id} has already been merged",
                        {"proposal_id": proposal_id, "merged_draft_id": proposal["merged_draft_id"]})
                if proposal["status"] == "conflicted":
                    raise MergeConflictError({"proposal_id": proposal_id,
                                              **_loads(proposal.get("conflict_json"), {})})
                approvals, approved = self._approvals(conn, proposal["id"])
                if not approved:
                    raise MergeSignoffError({
                        "proposal_id": proposal_id,
                        "approved_by": [],
                        "withdrawn_by": sorted(r["reviewer"] for r in approvals
                                               if r["state"] == "withdrawn"),
                        "message": "only currently sign-off proposals can be merged",
                    })
                base_draft = self._draft_row(conn, proposal["base_draft_id"])
                base_segments = self._segments_of_draft(conn, base_draft["id"])
                ranges = self._proposal_ranges(conn, proposal["id"])
                conflict = detect_conflict(conn, workspace_id, base_segments,
                                           int(base_draft["version_no"]), ranges)
                if conflict is not None:
                    conn.execute(
                        "UPDATE merge_proposals SET status='conflicted', conflict_json=? WHERE id=?",
                        (_json(conflict), proposal["id"]))
                    conn.commit()
                    raise MergeConflictError({"proposal_id": proposal_id, **conflict})

                current = self._current_draft(conn, workspace_id)
                current_segments = self._segments_of_draft(conn, current["id"])
                target_regions = []
                for r in ranges:
                    windows = _windows_in_range(base_segments, r["start_ms"], r["end_ms"])
                    regions = _current_regions(current_segments, windows)
                    if not regions:
                        regions = [(int(r["start_ms"]), int(r["end_ms"]))]
                    target_regions.append((r, regions))

                # Apply edits right-to-left so earlier produced positions stay valid.
                removals = []
                inserted = []
                segments = current_segments
                for r, regions in sorted(target_regions,
                                        key=lambda item: min(a for a, _ in item[1]), reverse=True):
                    for start, end in sorted(regions, reverse=True):
                        segments, removed, added = _apply_edit(
                            segments, start, end, r, proposal["id"])
                        removals.extend(removed)
                        inserted.extend(added)
                if not segments:
                    raise ValidationError(
                        f"merging proposal {proposal_id} would delete every segment; at least one must remain",
                        {"proposal_id": proposal_id})
                segments = _reflow(segments)

                draft = self._new_draft(conn, workspace_id, "merge", proposal["id"])
                _write_rows(conn, draft["draft_id"],
                            _rows_from_segments(draft["draft_id"], segments))
                for piece_id in inserted:
                    conn.execute(
                        "INSERT INTO merge_insertions(id,proposal_id,draft_id,piece_id) VALUES(?,?,?,?)",
                        (new_id("min"), proposal["id"], draft["draft_id"], piece_id))
                for removal in removals:
                    conn.execute(
                        "INSERT INTO merge_removals(id,proposal_id,draft_id,piece_id,clip_id,source_origin_ms,"
                        "offset_start_ms,offset_end_ms,base_timeline_start_ms,base_timeline_end_ms,action) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (new_id("mrm"), proposal["id"], draft["draft_id"], removal["piece_id"],
                         removal["clip_id"], removal["source_origin_ms"], removal["offset_start_ms"],
                         removal["offset_end_ms"], removal["base_timeline_start_ms"],
                         removal["base_timeline_end_ms"], removal["action"]))
                conn.execute(
                    "UPDATE merge_proposals SET status='merged', merged_at_ms=?, merged_draft_id=?, "
                    "conflict_json='{}' WHERE id=?",
                    (now_ms(), draft["draft_id"], proposal["id"]))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return {
                "proposal": self.get_proposal(workspace_id, proposal_id),
                "draft": self.get_draft(workspace_id, draft["draft_id"]),
            }
        finally:
            conn.close()

    def _new_draft(self, conn, workspace_id, kind, proposal_id):
        current = self._current_draft(conn, workspace_id)
        draft_id = new_id("dft")
        conn.execute(
            "INSERT INTO merge_drafts(id,workspace_id,version_no,parent_draft_id,kind,source_proposal_id,created_at_ms) "
            "VALUES(?,?,?,?,?,?,?)",
            (draft_id, workspace_id, int(current["version_no"]) + 1, current["id"],
             kind, proposal_id, now_ms()))
        return {"draft_id": draft_id, "version_no": int(current["version_no"]) + 1}

    # ---------- delivery ----------

    def plan_delivery(self, workspace_id, payload):
        conn = self.conn()
        try:
            self._workspace_row(conn, workspace_id)
            plan = self._delivery_plan(conn, workspace_id, payload or {})
            conn.commit()
            return plan
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _paid_origins(self, conn, workspace_id, segments):
        """Origins of inserted material still present AND a currently approved
        proposal still covers the origin and still has a valid sign-off."""
        present = {layer["origin_proposal_id"] for segment in segments
                   for layer in segment["layers"] if layer.get("origin_proposal_id")}
        signoffs = []
        missing = []
        for proposal_id in sorted(present):
            row = conn.execute(
                "SELECT * FROM merge_proposals WHERE workspace_id=? AND id=?",
                (workspace_id, proposal_id)).fetchone()
            if row is None:
                continue
            row = dict(row)
            _, approved = self._approvals(conn, proposal_id)
            inserted = [r["piece_id"] for r in conn.execute(
                "SELECT piece_id FROM merge_insertions WHERE proposal_id=?", (proposal_id,))]
            still_present = any(layer["piece_id"] in inserted
                                for segment in segments for layer in segment["layers"]
                                if layer.get("origin_proposal_id") == proposal_id)
            if not still_present:
                continue
            signoffs.append({
                "proposal_id": proposal_id,
                "material_present": True,
                "sign_off_required": True,
                "signed_off": bool(approved),
                "approved_by": sorted(r["reviewer"] for r in approved),
            })
            if not approved:
                missing.append({
                    "proposal_id": proposal_id,
                    "reason": "adopted material from this proposal remains in the draft but its sign-off is withdrawn",
                    "approved_by": [],
                })
        return signoffs, missing

    def _delivery_plan(self, conn, workspace_id, payload):
        expected = payload.get("expected_draft") or payload.get("expected_draft_id") or payload.get(
            "expected_version_no") or payload.get("expected")
        if expected is None or str(expected) == "":
            raise ValidationError("expected_draft is required for delivery")
        expected_draft = self._resolve_draft(conn, workspace_id, expected)
        current = self._current_draft(conn, workspace_id)
        if expected_draft["id"] != current["id"]:
            raise MergeStaleDraftError({
                "expected_draft": expected_draft["id"],
                "expected_version_no": int(expected_draft["version_no"]),
                "current_draft_id": current["id"],
                "current_version_no": int(current["version_no"]),
            })
        territory = normalize_territory(payload.get("territory"))
        deadline = parse_time(payload.get("rights_deadline") or payload.get("committed_expires_at")
                              or payload.get("rights_deadline_ms"))
        if deadline is None:
            raise ValidationError("rights_deadline is required")
        segments = self._segments_of_draft(conn, current["id"])
        if not segments:
            raise MergeDeliveryBlockedError({"reason": "current draft has no segments"})

        signoffs, missing = self._paid_origins(conn, workspace_id, segments)
        if missing:
            raise MergeDeliveryBlockedError({
                "reason": "adopted material in the current draft lacks a valid sign-off",
                "missing_signoffs": missing,
                "signoffs": signoffs,
                "current_draft_id": current["id"],
                "current_version_no": int(current["version_no"]),
            })
        report = self._compliance_report(conn, workspace_id, current, territory, deadline)
        if not report["ok"]:
            raise MergeComplianceError(report)
        return {
            "workspace_id": workspace_id,
            "draft_id": current["id"],
            "version_no": int(current["version_no"]),
            "territory": territory,
            "rights_deadline": iso_from_ms(deadline),
            "rights_deadline_ms": int(deadline),
            "signoffs": signoffs,
            "compliance": report,
            "deliverable": True,
        }

    def _compliance_report(self, conn, workspace_id, draft, territory, deadline):
        ws = self._workspace_row(conn, workspace_id)
        segments = self._segments_of_draft(conn, draft["id"])
        payload_segments = []
        for index, segment in enumerate(segments, start=1):
            items = []
            for layer in segment["layers"]:
                source_start, _ = _layer_source(layer)
                items.append({
                    "clip_id": layer["clip_id"],
                    "source_start_ms": int(layer["offset_start"]) + int(layer["origin_ms"]),
                    "source_end_ms": int(layer["offset_end"]) + int(layer["origin_ms"]),
                    "layer": int(layer.get("layer", 0)),
                })
            payload_segments.append({
                "position": int(segment["position"]),
                "attribution": segment["attribution"],
                "items": items,
            })
        return evaluate_payload(conn, {
            "show_id": ws["show_id"],
            "segments": payload_segments,
        }, territory, as_of=now_ms(), deadline=deadline)

    def deliver(self, workspace_id, payload):
        payload = payload or {}
        conn = self.conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._workspace_row(conn, workspace_id)
                plan = self._delivery_plan(conn, workspace_id, payload)
                current = self._current_draft(conn, workspace_id)
                segments = self._segments_of_draft(conn, current["id"])
                version_id = str(payload.get("version_id") or payload.get("new_version_id")
                                 or new_id("ver"))
                if conn.execute("SELECT 1 FROM versions WHERE id=?", (version_id,)).fetchone():
                    raise ValidationError(f"version id {version_id} already exists")
                ws = self._workspace_row(conn, workspace_id)
                conn.execute(
                    "INSERT INTO versions(id,show_id,title,status,created_at_ms,source_note) VALUES(?,?,?,?,?,?)",
                    (version_id, ws["show_id"],
                     str(payload.get("title") or f"合稿交付 · 工作区 {workspace_id} 第 {current['version_no']} 稿"),
                     "published", now_ms(),
                     f"merge-workspace:{workspace_id} draft:{current['id']} "
                     f"delivery:{payload.get('territory')}"))
                position = 0
                for segment in segments:
                    position += 1
                    segment_id = new_id("seg")
                    conn.execute(
                        "INSERT INTO version_segments(id,version_id,position,attribution,final_start_ms,final_end_ms,note) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (segment_id, version_id, position, segment["attribution"],
                         int(segment["start"]), int(segment["end"]),
                         f"merge draft {current['id']} segment {segment['key']}"))
                    for index, layer in enumerate(segment["layers"]):
                        source_start, source_end = _layer_source(layer)
                        conn.execute(
                            "INSERT INTO version_segment_items(id,segment_id,clip_id,source_start_ms,source_end_ms,"
                            "layer,selected_license_id) VALUES(?,?,?,?,?,?,NULL)",
                            (new_id("item"), segment_id, layer["clip_id"],
                             source_start, source_end, index))
                delivery_no = conn.execute(
                    "SELECT COUNT(*) AS n FROM merge_deliveries WHERE workspace_id=?",
                    (workspace_id,)).fetchone()["n"] + 1
                conn.execute(
                    "INSERT INTO merge_deliveries(id,workspace_id,draft_id,territory,rights_deadline_ms,"
                    "created_at_ms,version_id,signoff_json,delivery_no) VALUES(?,?,?,?,?,?,?,?,?)",
                    (new_id("mdv"), workspace_id, current["id"], plan["territory"],
                     plan["rights_deadline_ms"], now_ms(), version_id,
                     _json(plan["signoffs"]), delivery_no))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            version = self._version_detail(conn, version_id)
            return {
                "delivery": {
                    "delivery_no": delivery_no,
                    "workspace_id": workspace_id,
                    "draft_id": current["id"],
                    "version_no": int(current["version_no"]),
                    "territory": plan["territory"],
                    "rights_deadline": plan["rights_deadline"],
                    "signoffs": plan["signoffs"],
                    "version_id": version_id,
                },
                "version": version,
            }
        finally:
            conn.close()

    def _version_detail(self, conn, version_id):
        row = conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
        version = dict(row)
        version["created_at"] = iso_from_ms(version["created_at_ms"])
        segments = []
        for srow in conn.execute(
                "SELECT * FROM version_segments WHERE version_id=? ORDER BY position", (version_id,)):
            segment = dict(srow)
            segment["items"] = [dict(r) for r in conn.execute(
                "SELECT * FROM version_segment_items WHERE segment_id=? ORDER BY layer, rowid",
                (segment["id"],))]
            segments.append(segment)
        version["segments"] = segments
        return version

    def list_deliveries(self, workspace_id):
        conn = self.conn()
        try:
            self._workspace_row(conn, workspace_id)
            return [self._delivery_detail(conn, dict(r)) for r in conn.execute(
                "SELECT * FROM merge_deliveries WHERE workspace_id=? ORDER BY delivery_no",
                (workspace_id,))]
        finally:
            conn.close()

    def _delivery_detail(self, conn, row):
        return {
            "delivery_no": int(row["delivery_no"]),
            "workspace_id": row["workspace_id"],
            "draft_id": row["draft_id"],
            "territory": row["territory"],
            "rights_deadline": iso_from_ms(row["rights_deadline_ms"]),
            "created_at": iso_from_ms(row["created_at_ms"]),
            "version_id": row["version_id"],
            "signoffs": _loads(row["signoff_json"], []),
        }

    def get_delivery_status(self, workspace_id):
        """Show which produced regions come from which proposal and what blocks delivery."""
        conn = self.conn()
        try:
            current = self._current_draft(conn, workspace_id)
            segments = self._segments_of_draft(conn, current["id"])
            signoffs, missing = self._paid_origins(conn, workspace_id, segments)
            return {
                "workspace_id": workspace_id,
                "current_draft_id": current["id"],
                "current_version_no": int(current["version_no"]),
                "deliverable": not missing,
                "missing_signoffs": missing,
                "signoffs": signoffs,
                "provenance": [{
                    "segment_key": s["key"],
                    "position": int(s["position"]),
                    "timeline_start_ms": int(s["start"]),
                    "timeline_end_ms": int(s["end"]),
                    "origin_proposal_ids": sorted({layer["origin_proposal_id"]
                                                    for layer in s["layers"]
                                                    if layer.get("origin_proposal_id")}),
                } for s in segments],
            }
        finally:
            conn.close()
