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

CREATE INDEX IF NOT EXISTS idx_slots_license_state ON order_license_slots(license_id, state);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, committed_expires_at_ms);
CREATE INDEX IF NOT EXISTS idx_segments_version ON version_segments(version_id, position);
CREATE INDEX IF NOT EXISTS idx_items_segment ON version_segment_items(segment_id);
CREATE INDEX IF NOT EXISTS idx_agreements_show ON share_agreements(show_id, registered_at_ms);
CREATE INDEX IF NOT EXISTS idx_bill_lines_order ON settlement_bill_lines(order_id);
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
