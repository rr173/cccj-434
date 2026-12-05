"""固定的发行交接演示目录（剧目 / 剪辑版 / 许可 / 模拟平台）。

主数据库（radio_rights.db 或 demo/distribution.db）由
``seed_distribution_catalog`` 写入权利侧数据；本地模拟平台进程由
``radio_rights.mock_platform.seed_mock_world`` 写入合作方侧的实际可播状态。
两侧使用同一组 ID，便于端到端核对“服务记录的指令/回执”与“平台实际状态”。

所有发行许可都不设置 ``max_active_orders``：发行交接不占用收听订单的许可名额
（见 radio_rights.service 的 order_license_slots 容量规划）。
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any

from .util import iso_from_ms

DAY = 24 * 60 * 60 * 1000

# 模拟合作平台 ID（由同一个 mock 平台进程承载多个平台租户）。
PLAT_YUNTING = "plat-yunting"    # 云栖听书：多个槽位的旧平台
PLAT_SHENGHUO = "plat-shenghuo"  # 声活 FM：主要目标平台
PLAT_JIYU = "plat-jiyu"          # 吉雨音频：裁定/第三区域平台

DEFAULT_MOCK_BASE_URL = os.environ.get("DISTRIBUTION_MOCK_URL", "http://127.0.0.1:8101")

PLATFORM_CATALOG = [
    {"id": PLAT_YUNTING, "name": "云栖听书（本地模拟平台）", "base_url": DEFAULT_MOCK_BASE_URL,
     "note": "旧独家合作平台，模拟可独立提交可播状态与故障"},
    {"id": PLAT_SHENGHUO, "name": "声活 FM（本地模拟平台）", "base_url": DEFAULT_MOCK_BASE_URL,
     "note": "换台目标平台"},
    {"id": PLAT_JIYU, "name": "吉雨音频（本地模拟平台）", "base_url": DEFAULT_MOCK_BASE_URL,
     "note": "裁定下架与跨区域演示平台"},
]

# ---- 剧目一：《雾港夜航》——独家换台、目标许可失效终止、普通撤销 ----
SHOW_HARBOR = "show-dist-harbor"
SHOW_HARBOR_TITLE = "雾港夜航"
REQ_DH_1 = "req-dh-depart"   # 0..60000  《雾港·启程》
REQ_DH_2 = "req-dh-return"   # 60000..120000 《雾港·归航》
REC_DH_ORIG = "rec-dh-original"
CLIP_DH_1 = "clip-dh-depart"     # 0..60000
CLIP_DH_2 = "clip-dh-return"      # 60000..120000
REC_DH_REPL_2 = "rec-dh-repl-return"   # 第二轮正式登记替录（替换 REQ_DH_2）
CLIP_DH_REPL_2 = "clip-dh-repl-return"  # 替录时间轴 0..60000
# 易失许可专属替录素材：只有 lic-dh-fragile-2 覆盖它，
# 这样撤销该许可会使 ver-dh-fragile 确实失去全部权利。
REC_DH_FRAGILE = "rec-dh-fragile-repl"
CLIP_DH_FRAGILE = "clip-dh-fragile-repl"
REC_DH_FRAGILE_A = "rec-dh-fragile-a-repl"
CLIP_DH_FRAGILE_A = "clip-dh-fragile-a-repl"

LIC_DH_OLD_1 = "lic-dh-old-1"   # 旧版前段（灯匣）
LIC_DH_OLD_2 = "lic-dh-old-2"   # 旧版后段（灯匣）
LIC_DH_NEW_1 = "lic-dh-new-1"   # 新剪辑前段授权（灯匣新许可）
LIC_DH_NEW_2 = "lic-dh-new-2"   # 新剪辑后段替录授权（回声实验室）
LIC_DH_FRAGILE_2 = "lic-dh-fragile-2"  # 易失替录许可：演示中途失效终止（已交办下架）
LIC_DH_FRAGILE_A = "lic-dh-fragile-a"  # 另一张易失许可：演示终止时旧版尚未交办下架

VER_DH_OLD = "ver-dh-old"        # 旧平台在播剪辑版
VER_DH_NEW = "ver-dh-new"        # 目标合规新剪辑版
VER_DH_FRAGILE = "ver-dh-fragile"  # 目标使用易失许可的剪辑版（C2）
VER_DH_FRAGILE_A = "ver-dh-fragile-a"  # 另一易失目标版（C1）

HARBOR_TERRITORIES_OLD = ["CN", "HK", "TW"]
HARBOR_TERRITORIES_NEW = ["CN", "HK", "TW"]

# ---- 剧目二：《潮声裁定》——立即停止裁定追踪、裁定后继续交接 ----
SHOW_RULING_DIST = "show-dist-ruling"
SHOW_RULING_DIST_TITLE = "潮声裁定"
REQ_DR_MAIN = "req-dr-main"
REC_DR_OLD = "rec-dr-old"
CLIP_DR_OLD = "clip-dr-old"
REC_DR_REPL = "rec-dr-repl"
CLIP_DR_REPL = "clip-dr-repl"
LIC_DR_OLD = "lic-dr-old"        # 附立即停止裁定撤销的旧版许可
LIC_DR_NEW = "lic-dr-new"        # 裁定后仍有效的替录许可
VER_DR_OLD = "ver-dr-old"
VER_DR_NEW = "ver-dr-new"
RULING_DIST_REF = "RULING-DIST-2026-12-009"

# ---- 剧目三：《午夜调频》——普通撤销后迟到回执不得标成功 ----
SHOW_CANCEL = "show-dist-cancel"
SHOW_CANCEL_TITLE = "午夜调频"
REQ_DC_MAIN = "req-dc-main"
REC_DC_OLD = "rec-dc-old"
CLIP_DC_OLD = "clip-dc-old"
REC_DC_REPL = "rec-dc-repl"
CLIP_DC_REPL = "clip-dc-repl"
LIC_DC_OLD = "lic-dc-old"
LIC_DC_NEW = "lic-dc-new"
VER_DC_OLD = "ver-dc-old"
VER_DC_NEW = "ver-dc-new"


def slot_key(show_id: str, territory: str) -> str:
    return f"{show_id}::{territory.upper()}"


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    cols = ", ".join(row.keys())
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))


def seed_distribution_catalog(conn: sqlite3.Connection, now: int) -> None:
    """写入发行交接所需的剧目、语料、片段、许可、版本与平台登记。

    在 seed._seed 的同一事务内调用。
    """
    # 平台登记（base_url 可被测试/演示通过 API 覆盖为临时端口）。
    for plat in PLATFORM_CATALOG:
        _insert(conn, "distribution_platforms", {
            "id": plat["id"], "name": plat["name"], "base_url": plat["base_url"],
            "enabled": 1, "created_at_ms": now, "note": plat["note"],
        })

    # 剧目
    _insert(conn, "shows", {
        "id": SHOW_HARBOR, "title": SHOW_HARBOR_TITLE, "owner_team_id": "team-lantern",
        "description": "跨平台独家发行交接主演示剧：两段不可少语料，旧版双许可、新版含登记替录。",
    })
    _insert(conn, "shows", {
        "id": SHOW_RULING_DIST, "title": SHOW_RULING_DIST_TITLE, "owner_team_id": "team-lantern",
        "description": "发行交接裁定演示剧：同一旧许可在多个区域/平台存在实际在播版本。",
    })
    _insert(conn, "shows", {
        "id": SHOW_CANCEL, "title": SHOW_CANCEL_TITLE, "owner_team_id": "team-lantern",
        "description": "普通撤销与迟到回执防护演示剧。",
    })

    required = [
        (REQ_DH_1, SHOW_HARBOR, "D1", "雾港·启程", 1, 0, 60_000),
        (REQ_DH_2, SHOW_HARBOR, "D2", "雾港·归航", 1, 60_000, 120_000),
        (REQ_DR_MAIN, SHOW_RULING_DIST, "R1", "潮声主场", 1, 0, 120_000),
        (REQ_DC_MAIN, SHOW_CANCEL, "C1", "午夜主场", 1, 0, 120_000),
    ]
    for rid, show, code, title, round_no, start, end in required:
        _insert(conn, "required_intervals", {
            "id": rid, "show_id": show, "scene_code": code, "scene_title": title,
            "round_no": round_no, "start_ms": start, "end_ms": end,
        })

    recordings = [
        (REC_DH_ORIG, SHOW_HARBOR, "《雾港夜航》原版演出录音", "original", "team-lantern",
         now - 60 * DAY, "ORIG-DH-2026-001", None),
        (REC_DH_REPL_2, SHOW_HARBOR, "雾港归航第二轮·正式登记替录", "replacement", "team-echo",
         now - 10 * DAY, "REG-DH-REPL-2-001", REQ_DH_2),
        (REC_DH_FRAGILE, SHOW_HARBOR, "雾港归航第二轮·易失许可替录素材", "replacement", "team-echo",
         now - 1 * DAY, "REG-DH-FRAGILE-001", REQ_DH_2),
        (REC_DH_FRAGILE_A, SHOW_HARBOR, "雾港归航第二轮·易失许可 A 替录素材", "replacement", "team-echo",
         now - 1 * DAY, "REG-DH-FRAGILE-A-001", REQ_DH_2),
        (REC_DR_OLD, SHOW_RULING_DIST, "《潮声裁定》原版录音", "original", "team-lantern",
         now - 40 * DAY, "ORIG-DR-2026-001", REQ_DR_MAIN),
        (REC_DR_REPL, SHOW_RULING_DIST, "潮声主场·登记替录", "replacement", "team-echo",
         now - 3 * DAY, "REG-DR-REPL-001", REQ_DR_MAIN),
        (REC_DC_OLD, SHOW_CANCEL, "《午夜调频》原版录音", "original", "team-lantern",
         now - 40 * DAY, "ORIG-DC-2026-001", REQ_DC_MAIN),
        (REC_DC_REPL, SHOW_CANCEL, "午夜主场·登记替录", "replacement", "team-echo",
         now - 3 * DAY, "REG-DC-REPL-001", REQ_DC_MAIN),
    ]
    for rid, show, title, kind, holder, registered, ref, replaces in recordings:
        _insert(conn, "recordings", {
            "id": rid, "show_id": show, "title": title, "kind": kind,
            "right_holder_id": holder, "registered_at_ms": registered,
            "registration_ref": ref, "replaces_interval_id": replaces,
        })

    clips = [
        (CLIP_DH_1, REC_DH_ORIG, "雾港启程段", 0, 60_000),
        (CLIP_DH_2, REC_DH_ORIG, "雾港归航原版段", 60_000, 120_000),
        (CLIP_DH_REPL_2, REC_DH_REPL_2, "归航第二轮替录完整语料", 0, 60_000),
        (CLIP_DH_FRAGILE, REC_DH_FRAGILE, "归航第二轮易失许可替录完整语料", 0, 60_000),
        (CLIP_DH_FRAGILE_A, REC_DH_FRAGILE_A, "归航第二轮易失许可 A 替录完整语料", 0, 60_000),
        (CLIP_DR_OLD, REC_DR_OLD, "潮声裁定主段", 0, 120_000),
        (CLIP_DR_REPL, REC_DR_REPL, "潮声替录主段", 0, 120_000),
        (CLIP_DC_OLD, REC_DC_OLD, "午夜调频主段", 0, 120_000),
        (CLIP_DC_REPL, REC_DC_REPL, "午夜替录主段", 0, 120_000),
    ]
    for cid, rec, title, start, end in clips:
        _insert(conn, "clips", {"id": cid, "recording_id": rec, "title": title,
                                "start_ms": start, "end_ms": end})

    performers = {
        CLIP_DH_1: [("perf-lin-xia", "林夏")],
        CLIP_DH_2: [("perf-lin-xia", "林夏"), ("perf-zhou-yu", "周屿")],
        CLIP_DH_REPL_2: [("perf-he-ting", "何听（登记替录）")],
        CLIP_DH_FRAGILE: [("perf-he-ting", "何听（易失替录）")],
        CLIP_DH_FRAGILE_A: [("perf-he-ting", "何听（易失替录 A）")],
        CLIP_DR_OLD: [("perf-chen-sheng", "陈声")],
        CLIP_DR_REPL: [("perf-he-ting", "何听（登记替录）")],
        CLIP_DC_OLD: [("perf-chen-sheng", "陈声")],
        CLIP_DC_REPL: [("perf-he-ting", "何听（登记替录）")],
    }
    for clip_id, people in performers.items():
        for pid, name in people:
            _insert(conn, "clip_performers", {"clip_id": clip_id, "performer_id": pid,
                                             "performer_name": name})

    licenses = [
        {"id": LIC_DH_OLD_1, "right_holder_id": "team-lantern",
         "title": "雾港夜航·启程段·CN/HK/TW 发行许可",
         "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 400 * DAY,
         "credit_text": "灯匣广播剧团"},
        {"id": LIC_DH_OLD_2, "right_holder_id": "team-lantern",
         "title": "雾港夜航·归航原版段·CN/HK/TW 发行许可",
         "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 400 * DAY,
         "credit_text": "灯匣广播剧团"},
        {"id": LIC_DH_NEW_1, "right_holder_id": "team-lantern",
         "title": "雾港夜航·新剪辑启程段·CN/HK/TW 发行许可",
         "valid_from_ms": now - 10 * DAY, "valid_to_ms": now + 400 * DAY,
         "credit_text": "灯匣广播剧团"},
        {"id": LIC_DH_NEW_2, "right_holder_id": "team-echo",
         "title": "雾港夜航·归航替录段·CN/HK/TW 发行许可",
         "valid_from_ms": now - 10 * DAY, "valid_to_ms": now + 420 * DAY,
         "credit_text": "回声实验室"},
        {"id": LIC_DH_FRAGILE_2, "right_holder_id": "team-echo",
         "title": "雾港夜航·归航替录段·易失许可（演示中途失效）",
         "valid_from_ms": now - 1 * DAY, "valid_to_ms": now + 400 * DAY,
         "credit_text": "回声实验室"},
        {"id": LIC_DH_FRAGILE_A, "right_holder_id": "team-echo",
         "title": "雾港夜航·归航替录段·易失许可 A（演示旧版保留）",
         "valid_from_ms": now - 1 * DAY, "valid_to_ms": now + 400 * DAY,
         "credit_text": "回声实验室"},
        {"id": LIC_DR_OLD, "right_holder_id": "team-lantern",
         "title": "潮声裁定·原版主段·CN/HK/TW（可被立即裁定撤销）",
         "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 180 * DAY,
         "credit_text": "灯匣广播剧团"},
        {"id": LIC_DR_NEW, "right_holder_id": "team-echo",
         "title": "潮声裁定·登记替录·CN/HK 发行许可",
         "valid_from_ms": now - 3 * DAY, "valid_to_ms": now + 180 * DAY,
         "credit_text": "回声实验室"},
        {"id": LIC_DC_OLD, "right_holder_id": "team-lantern",
         "title": "午夜调频·原版主段·CN 发行许可",
         "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 300 * DAY,
         "credit_text": "灯匣广播剧团"},
        {"id": LIC_DC_NEW, "right_holder_id": "team-echo",
         "title": "午夜调频·登记替录·CN 发行许可",
         "valid_from_ms": now - 3 * DAY, "valid_to_ms": now + 300 * DAY,
         "credit_text": "回声实验室"},
    ]
    for lic in licenses:
        _insert(conn, "licenses", {
            **lic, "max_active_orders": None, "credit_required": 1,
            "status": "active", "revoked_at_ms": None, "revocation_reason": "",
            "immediate_stop_ruling": 0, "ruling_reference": "", "created_at_ms": now,
        })

    territory_map = {
        LIC_DH_OLD_1: HARBOR_TERRITORIES_OLD,
        LIC_DH_OLD_2: HARBOR_TERRITORIES_OLD,
        LIC_DH_NEW_1: HARBOR_TERRITORIES_NEW,
        LIC_DH_NEW_2: HARBOR_TERRITORIES_NEW,
        LIC_DH_FRAGILE_2: HARBOR_TERRITORIES_NEW,
        LIC_DH_FRAGILE_A: HARBOR_TERRITORIES_NEW,
        LIC_DR_OLD: ["CN", "HK", "TW"],
        LIC_DR_NEW: ["CN", "HK"],
        LIC_DC_OLD: ["CN"],
        LIC_DC_NEW: ["CN"],
    }
    for lid, codes in territory_map.items():
        for code in codes:
            _insert(conn, "license_territories", {"license_id": lid, "territory_code": code})

    scopes = [
        ("scope-dh-old-1", LIC_DH_OLD_1, REC_DH_ORIG, 0, 60_000),
        ("scope-dh-old-2", LIC_DH_OLD_2, REC_DH_ORIG, 60_000, 120_000),
        ("scope-dh-new-1", LIC_DH_NEW_1, REC_DH_ORIG, 0, 60_000),
        ("scope-dh-new-2", LIC_DH_NEW_2, REC_DH_REPL_2, 0, 60_000),
        ("scope-dh-fragile-2", LIC_DH_FRAGILE_2, REC_DH_FRAGILE, 0, 60_000),
        ("scope-dh-fragile-a", LIC_DH_FRAGILE_A, REC_DH_FRAGILE_A, 0, 60_000),
        ("scope-dr-old", LIC_DR_OLD, REC_DR_OLD, 0, 120_000),
        ("scope-dr-new", LIC_DR_NEW, REC_DR_REPL, 0, 120_000),
        ("scope-dc-old", LIC_DC_OLD, REC_DC_OLD, 0, 120_000),
        ("scope-dc-new", LIC_DC_NEW, REC_DC_REPL, 0, 120_000),
    ]
    for sid, lid, rec, start, end in scopes:
        _insert(conn, "license_scopes", {"id": sid, "license_id": lid, "recording_id": rec,
                                        "start_ms": start, "end_ms": end})

    _seed_distribution_versions(conn, now)


def _seed_distribution_versions(conn: sqlite3.Connection, now: int) -> None:
    def version(vid: str, show: str, title: str, note: str) -> None:
        _insert(conn, "versions", {"id": vid, "show_id": show, "title": title,
                                  "status": "published", "created_at_ms": now,
                                  "source_note": note})

    def segment(sid: str, vid: str, pos: int, attribution: str, items: list[dict]) -> None:
        _insert(conn, "version_segments", {
            "id": sid, "version_id": vid, "position": pos, "attribution": attribution,
            "final_start_ms": None, "final_end_ms": None, "note": "",
        })
        for layer, item in enumerate(items):
            _insert(conn, "version_segment_items", {
                "id": f"{sid}-item-{layer + 1}", "segment_id": sid,
                "clip_id": item["clip"], "source_start_ms": item["start"],
                "source_end_ms": item["end"], "layer": layer,
                "selected_license_id": item.get("license"),
            })

    version(VER_DH_OLD, SHOW_HARBOR, "《雾港夜航》旧独家剪辑版",
            "云栖听书 CN/HK/TW 在播版本；两段分别采用灯匣旧前段/旧归航许可。")
    segment("seg-dh-old-1", VER_DH_OLD, 1,
            "《雾港夜航》启程段；制作与权利署名：灯匣广播剧团；出演：林夏。",
            [{"clip": CLIP_DH_1, "start": 0, "end": 60_000, "license": LIC_DH_OLD_1}])
    segment("seg-dh-old-2", VER_DH_OLD, 2,
            "《雾港夜航》归航段；制作与权利署名：灯匣广播剧团；出演：林夏、周屿。",
            [{"clip": CLIP_DH_2, "start": 60_000, "end": 120_000, "license": LIC_DH_OLD_2}])

    version(VER_DH_NEW, SHOW_HARBOR, "《雾港夜航》跨平台新剪辑版",
            "目标平台版：启程段用灯匣新许可，归航第二轮用回声实验室登记替录。")
    segment("seg-dh-new-1", VER_DH_NEW, 1,
            "《雾港夜航》启程段新剪辑；制作与权利署名：灯匣广播剧团；出演：林夏。",
            [{"clip": CLIP_DH_1, "start": 0, "end": 60_000, "license": LIC_DH_NEW_1}])
    segment("seg-dh-new-2", VER_DH_NEW, 2,
            "归航第二轮使用回声实验室登记替录 REG-DH-REPL-2-001；署名：回声实验室；出演：何听。",
            [{"clip": CLIP_DH_REPL_2, "start": 0, "end": 60_000, "license": LIC_DH_NEW_2}])

    version(VER_DH_FRAGILE, SHOW_HARBOR, "《雾港夜航》易失许可目标版",
            "归航替录段采用 lic-dh-fragile-2 专属素材，演示该许可中途失效时终止交接。")
    segment("seg-dh-fragile-1", VER_DH_FRAGILE, 1,
            "《雾港夜航》启程段新剪辑；制作与权利署名：灯匣广播剧团；出演：林夏。",
            [{"clip": CLIP_DH_1, "start": 0, "end": 60_000, "license": LIC_DH_NEW_1}])
    segment("seg-dh-fragile-2", VER_DH_FRAGILE, 2,
            "归航第二轮易失许可替录；登记号 REG-DH-FRAGILE-001；署名：回声实验室；出演：何听。",
            [{"clip": CLIP_DH_FRAGILE, "start": 0, "end": 60_000, "license": LIC_DH_FRAGILE_2}])

    version(VER_DH_FRAGILE_A, SHOW_HARBOR, "《雾港夜航》易失许可 A 目标版",
            "C1 场景专用：目标许可 A 撤销时旧下架尚未交办，合规旧版保留。")
    segment("seg-dh-fragile-a-1", VER_DH_FRAGILE_A, 1,
            "《雾港夜航》启程段新剪辑；制作与权利署名：灯匣广播剧团；出演：林夏。",
            [{"clip": CLIP_DH_1, "start": 0, "end": 60_000, "license": LIC_DH_NEW_1}])
    segment("seg-dh-fragile-a-2", VER_DH_FRAGILE_A, 2,
            "归航第二轮易失许可 A 替录；登记号 REG-DH-FRAGILE-A-001；署名：回声实验室；出演：何听。",
            [{"clip": CLIP_DH_FRAGILE_A, "start": 0, "end": 60_000, "license": LIC_DH_FRAGILE_A}])

    version(VER_DR_OLD, SHOW_RULING_DIST, "《潮声裁定》旧版",
            "附立即停止裁定许可 lic-dr-old 对应的在播剪辑版。")
    segment("seg-dr-old", VER_DR_OLD, 1,
            "《潮声裁定》主场；制作与权利署名：灯匣广播剧团；出演：陈声。",
            [{"clip": CLIP_DR_OLD, "start": 0, "end": 120_000, "license": LIC_DR_OLD}])

    version(VER_DR_NEW, SHOW_RULING_DIST, "《潮声裁定》登记替录合规版",
            "旧许可按裁定下架后仍可继续交接的目标版本（lic-dr-new）。")
    segment("seg-dr-new", VER_DR_NEW, 1,
            "《潮声裁定》主场替录；登记号 REG-DR-REPL-001；署名：回声实验室；出演：何听。",
            [{"clip": CLIP_DR_REPL, "start": 0, "end": 120_000, "license": LIC_DR_NEW}])

    version(VER_DC_OLD, SHOW_CANCEL, "《午夜调频》旧版", "普通撤销场景的旧在播版。")
    segment("seg-dc-old", VER_DC_OLD, 1,
            "《午夜调频》主场；制作与权利署名：灯匣广播剧团；出演：陈声。",
            [{"clip": CLIP_DC_OLD, "start": 0, "end": 120_000, "license": LIC_DC_OLD}])

    version(VER_DC_NEW, SHOW_CANCEL, "《午夜调频》登记替录目标版", "取消后迟到回执不得标成功的目标版。")
    segment("seg-dc-new", VER_DC_NEW, 1,
            "《午夜调频》主场替录；登记号 REG-DC-REPL-001；署名：回声实验室；出演：何听。",
            [{"clip": CLIP_DC_REPL, "start": 0, "end": 120_000, "license": LIC_DC_NEW}])


def mock_world_seed_spec(now: int | None = None) -> list[dict[str, Any]]:
    """模拟平台启动时应有的合作方侧实际状态（独立于发行服务数据库）。"""
    now = now if now is not None else __import__("radio_rights.util", fromlist=["now_ms"]).now_ms()
    far = now + 400 * DAY
    return [
        {"platform_id": PLAT_YUNTING, "listing_key": slot_key(SHOW_HARBOR, "CN"),
         "show_id": SHOW_HARBOR, "territory": "CN", "version_id": VER_DH_OLD,
         "deadline_ms": far, "license_ids": [LIC_DH_OLD_1, LIC_DH_OLD_2],
         "playable": True, "generation": 1, "command_id": "MOCK-SEED-DH-CN"},
        {"platform_id": PLAT_YUNTING, "listing_key": slot_key(SHOW_HARBOR, "HK"),
         "show_id": SHOW_HARBOR, "territory": "HK", "version_id": VER_DH_OLD,
         "deadline_ms": far, "license_ids": [LIC_DH_OLD_1, LIC_DH_OLD_2],
         "playable": True, "generation": 1, "command_id": "MOCK-SEED-DH-HK"},
        {"platform_id": PLAT_JIYU, "listing_key": slot_key(SHOW_HARBOR, "TW"),
         "show_id": SHOW_HARBOR, "territory": "TW", "version_id": VER_DH_OLD,
         "deadline_ms": far, "license_ids": [LIC_DH_OLD_1, LIC_DH_OLD_2],
         "playable": True, "generation": 1, "command_id": "MOCK-SEED-DH-TW"},
        {"platform_id": PLAT_YUNTING, "listing_key": slot_key(SHOW_RULING_DIST, "CN"),
         "show_id": SHOW_RULING_DIST, "territory": "CN", "version_id": VER_DR_OLD,
         "deadline_ms": now + 180 * DAY, "license_ids": [LIC_DR_OLD],
         "playable": True, "generation": 1, "command_id": "MOCK-SEED-DR-CN"},
        {"platform_id": PLAT_JIYU, "listing_key": slot_key(SHOW_RULING_DIST, "HK"),
         "show_id": SHOW_RULING_DIST, "territory": "HK", "version_id": VER_DR_OLD,
         "deadline_ms": now + 180 * DAY, "license_ids": [LIC_DR_OLD],
         "playable": True, "generation": 1, "command_id": "MOCK-SEED-DR-HK"},
        {"platform_id": PLAT_YUNTING, "listing_key": slot_key(SHOW_CANCEL, "CN"),
         "show_id": SHOW_CANCEL, "territory": "CN", "version_id": VER_DC_OLD,
         "deadline_ms": now + 300 * DAY, "license_ids": [LIC_DC_OLD],
         "playable": True, "generation": 1, "command_id": "MOCK-SEED-DC-CN"},
    ]


def deadline_iso(ms: int) -> str:
    return iso_from_ms(ms)
