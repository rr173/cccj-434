"""SQLite persistence for the radio listening-rights backend.

The database file is the durable state.  Every request opens a short-lived
connection; write transactions use BEGIN IMMEDIATE so capacity checks and slot
insertion are atomic across concurrent HTTP requests.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'radio_team'
);

CREATE TABLE IF NOT EXISTS shows (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    owner_team_id TEXT NOT NULL REFERENCES teams(id),
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS required_intervals (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    scene_code TEXT NOT NULL,
    scene_title TEXT NOT NULL,
    round_no INTEGER NOT NULL DEFAULT 1,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    UNIQUE(show_id, scene_code, round_no),
    CHECK(start_ms >= 0 AND end_ms > start_ms)
);

CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('original', 'replacement', 'new_mix')),
    right_holder_id TEXT NOT NULL REFERENCES teams(id),
    registered_at_ms INTEGER NOT NULL,
    registration_ref TEXT NOT NULL DEFAULT '',
    replaces_interval_id TEXT REFERENCES required_intervals(id)
);

CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    CHECK(start_ms >= 0 AND end_ms > start_ms)
);

CREATE TABLE IF NOT EXISTS clip_performers (
    clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    performer_id TEXT NOT NULL,
    performer_name TEXT NOT NULL,
    PRIMARY KEY(clip_id, performer_id)
);

CREATE TABLE IF NOT EXISTS licenses (
    id TEXT PRIMARY KEY,
    right_holder_id TEXT NOT NULL REFERENCES teams(id),
    title TEXT NOT NULL,
    valid_from_ms INTEGER NOT NULL,
    valid_to_ms INTEGER NOT NULL,
    max_active_orders INTEGER,
    credit_required INTEGER NOT NULL DEFAULT 1,
    credit_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'revoked')),
    revoked_at_ms INTEGER,
    revocation_reason TEXT NOT NULL DEFAULT '',
    immediate_stop_ruling INTEGER NOT NULL DEFAULT 0,
    ruling_reference TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    CHECK(valid_to_ms > valid_from_ms),
    CHECK(max_active_orders IS NULL OR max_active_orders > 0)
);

CREATE TABLE IF NOT EXISTS license_territories (
    license_id TEXT NOT NULL REFERENCES licenses(id) ON DELETE CASCADE,
    territory_code TEXT NOT NULL,
    PRIMARY KEY(license_id, territory_code)
);

CREATE TABLE IF NOT EXISTS license_scopes (
    id TEXT PRIMARY KEY,
    license_id TEXT NOT NULL REFERENCES licenses(id) ON DELETE CASCADE,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    CHECK(start_ms >= 0 AND end_ms > start_ms)
);

CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'published' CHECK(status IN ('draft', 'published', 'archived')),
    created_at_ms INTEGER NOT NULL,
    source_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS version_segments (
    id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    attribution TEXT NOT NULL DEFAULT '',
    final_start_ms INTEGER,
    final_end_ms INTEGER,
    note TEXT NOT NULL DEFAULT '',
    UNIQUE(version_id, position)
);

CREATE TABLE IF NOT EXISTS version_segment_items (
    id TEXT PRIMARY KEY,
    segment_id TEXT NOT NULL REFERENCES version_segments(id) ON DELETE CASCADE,
    clip_id TEXT NOT NULL REFERENCES clips(id),
    source_start_ms INTEGER NOT NULL,
    source_end_ms INTEGER NOT NULL,
    layer INTEGER NOT NULL DEFAULT 0,
    selected_license_id TEXT REFERENCES licenses(id),
    CHECK(source_end_ms > source_start_ms)
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id),
    version_id TEXT NOT NULL REFERENCES versions(id),
    territory TEXT NOT NULL,
    buyer_name TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    committed_expires_at_ms INTEGER NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'CNY',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'stopped')),
    stopped_at_ms INTEGER,
    stop_reason TEXT NOT NULL DEFAULT '',
    refund_status TEXT NOT NULL DEFAULT 'none' CHECK(refund_status IN ('none', 'due', 'processed')),
    refund_amount_cents INTEGER NOT NULL DEFAULT 0,
    refund_remaining_days INTEGER NOT NULL DEFAULT 0,
    refund_total_days INTEGER NOT NULL DEFAULT 0,
    refund_calculated_at_ms INTEGER,
    UNIQUE(show_id, territory, buyer_name, committed_expires_at_ms)
);

CREATE TABLE IF NOT EXISTS order_version_events (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK(event_type IN ('created', 'switched', 'stopped', 'refund_processed', 'license_revoked')),
    from_version_id TEXT,
    to_version_id TEXT,
    created_at_ms INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS order_license_slots (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    license_id TEXT NOT NULL REFERENCES licenses(id),
    state TEXT NOT NULL DEFAULT 'held' CHECK(state IN ('held', 'released')),
    reserved_at_ms INTEGER NOT NULL,
    released_at_ms INTEGER,
    UNIQUE(order_id, license_id)
);

CREATE TABLE IF NOT EXISTS share_agreements (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id),
    version_no INTEGER NOT NULL,
    effective_from_ms INTEGER NOT NULL,
    effective_to_ms INTEGER NOT NULL,
    registered_at_ms INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    CHECK(effective_to_ms > effective_from_ms)
);

CREATE TABLE IF NOT EXISTS share_agreement_items (
    agreement_id TEXT NOT NULL REFERENCES share_agreements(id) ON DELETE CASCADE,
    license_id TEXT NOT NULL REFERENCES licenses(id),
    basis_points INTEGER NOT NULL CHECK(basis_points >= 0),
    PRIMARY KEY(agreement_id, license_id)
);

CREATE TABLE IF NOT EXISTS settlement_bills (
    id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    cutoff_ms INTEGER NOT NULL UNIQUE,
    created_at_ms INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settlement_bill_lines (
    bill_id TEXT NOT NULL REFERENCES settlement_bills(id) ON DELETE CASCADE,
    order_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    basis_points INTEGER NOT NULL,
    entitlement_cents INTEGER NOT NULL,
    booked_before_cents INTEGER NOT NULL,
    delta_cents INTEGER NOT NULL,
    PRIMARY KEY(bill_id, order_id, team_id)
);

CREATE TABLE IF NOT EXISTS settlement_bill_totals (
    bill_id TEXT NOT NULL REFERENCES settlement_bills(id) ON DELETE CASCADE,
    team_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    period_delta_cents INTEGER NOT NULL,
    carried_in_cents INTEGER NOT NULL,
    net_cents INTEGER NOT NULL,
    payable_cents INTEGER NOT NULL,
    carried_out_cents INTEGER NOT NULL,
    PRIMARY KEY(bill_id, team_id, currency)
);

-- ---------- 跨平台独家发行交接（可恢复编排） ----------

CREATE TABLE IF NOT EXISTS distribution_platforms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at_ms INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS distribution_requests (
    id TEXT PRIMARY KEY,
    idempotency_hash TEXT NOT NULL,
    show_id TEXT NOT NULL REFERENCES shows(id),
    territory TEXT NOT NULL,
    target_platform_id TEXT NOT NULL,
    version_id TEXT NOT NULL REFERENCES versions(id),
    play_deadline_ms INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK(kind IN ('handover', 'first_launch')),
    status TEXT NOT NULL CHECK(status IN ('in_progress', 'completed', 'cancelled', 'terminated')),
    phase TEXT NOT NULL,
    current_platform_id TEXT,
    current_listing_key TEXT,
    current_license_ids_json TEXT NOT NULL DEFAULT '[]',
    compliance_report_json TEXT NOT NULL DEFAULT '{}',
    adopted_licenses_json TEXT NOT NULL DEFAULT '[]',
    last_recheck_json TEXT NOT NULL DEFAULT '{}',
    cancel_reason TEXT NOT NULL DEFAULT '',
    terminated_reason TEXT NOT NULL DEFAULT '',
    termination_detail_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER
);

-- 同一剧目+地区同一时间只允许一项未结束的发行请求（部分唯一索引）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_dist_req_active_slot
    ON distribution_requests(show_id, territory)
    WHERE status = 'in_progress';

CREATE TABLE IF NOT EXISTS distribution_rulings (
    id TEXT PRIMARY KEY,
    license_id TEXT NOT NULL REFERENCES licenses(id),
    ruling_reference TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('active', 'resolved')),
    created_at_ms INTEGER NOT NULL,
    resolved_at_ms INTEGER,
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS distribution_ruling_targets (
    id TEXT PRIMARY KEY,
    ruling_id TEXT NOT NULL REFERENCES distribution_rulings(id) ON DELETE CASCADE,
    platform_id TEXT NOT NULL,
    listing_key TEXT NOT NULL,
    show_id TEXT NOT NULL,
    territory TEXT NOT NULL,
    version_id TEXT NOT NULL DEFAULT '',
    license_ids_json TEXT NOT NULL DEFAULT '[]',
    source_command_id TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'playable_listing',
    target_state TEXT NOT NULL DEFAULT 'tracking',
    delist_command_db_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    updated_at_ms INTEGER NOT NULL,
    UNIQUE(ruling_id, platform_id, listing_key, source_command_id)
);

CREATE TABLE IF NOT EXISTS distribution_commands (
    id TEXT PRIMARY KEY,
    command_id TEXT UNIQUE NOT NULL,
    request_id TEXT REFERENCES distribution_requests(id) ON DELETE CASCADE,
    ruling_id TEXT REFERENCES distribution_rulings(id) ON DELETE CASCADE,
    platform_id TEXT NOT NULL,
    listing_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('list', 'delist')),
    fence_seq INTEGER NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL DEFAULT '{}',
    license_ids_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK(state IN (
        'planned', 'in_flight', 'awaiting_receipt', 'receipted',
        'confirmed', 'rejected', 'superseded')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    receipt_json TEXT NOT NULL DEFAULT '{}',
    receipt_status TEXT NOT NULL DEFAULT '',
    stale_ignored INTEGER NOT NULL DEFAULT 0,
    created_at_ms INTEGER NOT NULL,
    dispatched_at_ms INTEGER,
    receipt_at_ms INTEGER,
    confirmed_at_ms INTEGER,
    updated_at_ms INTEGER NOT NULL,
    CHECK(request_id IS NOT NULL OR ruling_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS distribution_events (
    id TEXT PRIMARY KEY,
    request_id TEXT REFERENCES distribution_requests(id) ON DELETE CASCADE,
    ruling_id TEXT REFERENCES distribution_rulings(id) ON DELETE CASCADE,
    at_ms INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);

-- ---------- 并行剪辑合稿工作区 ----------
-- 工作区从一份现有剪辑版开始；稿件是带连续毫秒时间轴的不可变快照。
-- piece_id + piece_offset_* 标记「内容身份」：拆分只改变偏移，挪动只改变时间轴位置，
-- 后续提案据此识别「原有内容是否已被换掉/删除」。

CREATE TABLE IF NOT EXISTS merge_workspaces (
    id TEXT PRIMARY KEY,
    show_id TEXT NOT NULL REFERENCES shows(id),
    base_version_id TEXT NOT NULL REFERENCES versions(id),
    title TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS merge_drafts (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES merge_workspaces(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    parent_draft_id TEXT REFERENCES merge_drafts(id),
    kind TEXT NOT NULL CHECK(kind IN ('base', 'merge', 'delivery')),
    source_proposal_id TEXT REFERENCES merge_proposals(id),
    created_at_ms INTEGER NOT NULL,
    UNIQUE(workspace_id, version_no)
);

-- 每行是一层「内容片段」（piece）。落在成品时间轴 [timeline_start_ms, timeline_end_ms)，
-- 从源录音 [source_start_ms, source_end_ms) 取用；两者等长。
CREATE TABLE IF NOT EXISTS merge_draft_pieces (
    id TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL REFERENCES merge_drafts(id) ON DELETE CASCADE,
    segment_key TEXT NOT NULL,
    segment_position INTEGER NOT NULL,
    layer INTEGER NOT NULL DEFAULT 0,
    attribution TEXT NOT NULL DEFAULT '',
    clip_id TEXT NOT NULL REFERENCES clips(id),
    piece_id TEXT NOT NULL,
    piece_offset_start_ms INTEGER NOT NULL,
    piece_offset_end_ms INTEGER NOT NULL,
    timeline_start_ms INTEGER NOT NULL,
    timeline_end_ms INTEGER NOT NULL,
    source_start_ms INTEGER NOT NULL,
    source_end_ms INTEGER NOT NULL,
    origin_proposal_id TEXT,
    UNIQUE(draft_id, piece_id, timeline_start_ms),
    CHECK(timeline_end_ms > timeline_start_ms),
    CHECK(source_end_ms > source_start_ms)
);

CREATE TABLE IF NOT EXISTS merge_proposals (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES merge_workspaces(id) ON DELETE CASCADE,
    base_draft_id TEXT NOT NULL REFERENCES merge_drafts(id),
    title TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'submitted',
    created_at_ms INTEGER NOT NULL,
    merged_at_ms INTEGER,
    merged_draft_id TEXT REFERENCES merge_drafts(id),
    delivered_at_ms INTEGER,
    delivered_version_id TEXT REFERENCES versions(id),
    payload_hash TEXT NOT NULL DEFAULT '',
    conflict_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS merge_proposal_ranges (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES merge_proposals(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('replace', 'delete')),
    attribution TEXT NOT NULL DEFAULT '',
    target_segment_key TEXT,
    UNIQUE(proposal_id, seq),
    CHECK(start_ms >= 0 AND end_ms > start_ms)
);

CREATE TABLE IF NOT EXISTS merge_proposal_range_pieces (
    id TEXT PRIMARY KEY,
    range_id TEXT NOT NULL REFERENCES merge_proposal_ranges(id) ON DELETE CASCADE,
    layer INTEGER NOT NULL DEFAULT 0,
    clip_id TEXT NOT NULL REFERENCES clips(id),
    source_start_ms INTEGER NOT NULL,
    source_end_ms INTEGER NOT NULL,
    CHECK(source_end_ms > source_start_ms)
);

CREATE TABLE IF NOT EXISTS merge_approvals (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES merge_proposals(id) ON DELETE CASCADE,
    reviewer TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('approved', 'withdrawn')),
    decided_at_ms INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    UNIQUE(proposal_id, reviewer)
);

CREATE TABLE IF NOT EXISTS merge_approval_events (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES merge_proposals(id) ON DELETE CASCADE,
    reviewer TEXT NOT NULL,
    state TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

-- 记录每次合稿真正写入的切分/替换，用于标识提案具体贡献的 piece。
CREATE TABLE IF NOT EXISTS merge_insertions (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES merge_proposals(id) ON DELETE CASCADE,
    draft_id TEXT NOT NULL REFERENCES merge_drafts(id) ON DELETE CASCADE,
    piece_id TEXT NOT NULL
);

-- 记录合稿时被换掉/删掉的原有内容身份，用于指出冲突的相关提案。
CREATE TABLE IF NOT EXISTS merge_removals (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES merge_proposals(id) ON DELETE CASCADE,
    draft_id TEXT NOT NULL REFERENCES merge_drafts(id) ON DELETE CASCADE,
    piece_id TEXT NOT NULL,
    clip_id TEXT NOT NULL,
    source_origin_ms INTEGER NOT NULL,
    offset_start_ms INTEGER NOT NULL,
    offset_end_ms INTEGER NOT NULL,
    base_timeline_start_ms INTEGER NOT NULL,
    base_timeline_end_ms INTEGER NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('replaced', 'deleted', 'split'))
);

-- 记录每次交付：冻结的当前稿、地区、授权截止、当时的签核快照与生成的成品版本。
CREATE TABLE IF NOT EXISTS merge_deliveries (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES merge_workspaces(id) ON DELETE CASCADE,
    draft_id TEXT NOT NULL REFERENCES merge_drafts(id),
    territory TEXT NOT NULL,
    rights_deadline_ms INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    version_id TEXT NOT NULL REFERENCES versions(id),
    signoff_json TEXT NOT NULL DEFAULT '[]',
    delivery_no INTEGER NOT NULL,
    UNIQUE(workspace_id, delivery_no)
);

CREATE INDEX IF NOT EXISTS idx_merge_ws_show ON merge_workspaces(show_id, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_merge_drafts_ws ON merge_drafts(workspace_id, version_no);
CREATE INDEX IF NOT EXISTS idx_merge_pieces_draft ON merge_draft_pieces(draft_id, segment_position, layer);
CREATE INDEX IF NOT EXISTS idx_merge_pieces_piece ON merge_draft_pieces(piece_id);
CREATE INDEX IF NOT EXISTS idx_merge_proposals_ws ON merge_proposals(workspace_id, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_merge_ranges_prop ON merge_proposal_ranges(proposal_id, seq);
CREATE INDEX IF NOT EXISTS idx_merge_approvals_prop ON merge_approvals(proposal_id, state);
CREATE INDEX IF NOT EXISTS idx_merge_insert_prop ON merge_insertions(proposal_id);

CREATE INDEX IF NOT EXISTS idx_slots_license_state ON order_license_slots(license_id, state);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, committed_expires_at_ms);
CREATE INDEX IF NOT EXISTS idx_segments_version ON version_segments(version_id, position);
CREATE INDEX IF NOT EXISTS idx_items_segment ON version_segment_items(segment_id);
CREATE INDEX IF NOT EXISTS idx_agreements_show ON share_agreements(show_id, registered_at_ms);
CREATE INDEX IF NOT EXISTS idx_bill_lines_order ON settlement_bill_lines(order_id);
CREATE INDEX IF NOT EXISTS idx_dist_cmd_request ON distribution_commands(request_id);
CREATE INDEX IF NOT EXISTS idx_dist_cmd_ruling ON distribution_commands(ruling_id);
CREATE INDEX IF NOT EXISTS idx_dist_cmd_listing ON distribution_commands(platform_id, listing_key, fence_seq);
CREATE INDEX IF NOT EXISTS idx_dist_cmd_state ON distribution_commands(state);
CREATE INDEX IF NOT EXISTS idx_dist_req_slot ON distribution_requests(show_id, territory);
CREATE INDEX IF NOT EXISTS idx_dist_ruling_targets ON distribution_ruling_targets(ruling_id);
CREATE INDEX IF NOT EXISTS idx_dist_events_request ON distribution_events(request_id, at_ms);
CREATE INDEX IF NOT EXISTS idx_dist_events_ruling ON distribution_events(ruling_id, at_ms);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = str(db_path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_schema(db_path: str | Path) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def loads_json(value: Any, default: Any = None) -> Any:
    if value is None or value == "":
        return default if default is not None else {}
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)
