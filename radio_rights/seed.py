"""Deterministic local seed data for the multi-region radio-rights demo."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .storage import connect, init_schema
from .util import iso_from_ms, now_ms

DAY = 24 * 60 * 60 * 1000


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    cols = ", ".join(row.keys())
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))


def seed_database(db_path: str | Path, reset: bool = False) -> bool:
    path = Path(db_path)
    if reset and path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(path) + suffix)
            if p.exists():
                p.unlink()
    init_schema(path)
    conn = connect(path)
    try:
        existing = conn.execute("SELECT COUNT(*) AS n FROM teams").fetchone()["n"]
        if existing and not reset:
            return False
        now = now_ms()
        conn.execute("BEGIN IMMEDIATE")
        try:
            _seed(conn, now)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return True
    finally:
        conn.close()


def _seed(conn: sqlite3.Connection, now: int) -> None:
    # Teams / right holders
    teams = [
        ("team-lantern", "灯匣广播剧团", "radio_team"),
        ("team-echo", "回声实验室（登记替录）", "replacement_studio"),
        ("team-star", "星声联合片段团队", "new_clip_team"),
    ]
    for tid, name, kind in teams:
        _insert(conn, "teams", {"id": tid, "name": name, "kind": kind})

    _insert(conn, "shows", {
        "id": "show-night-corridor",
        "title": "夜廊回声",
        "owner_team_id": "team-lantern",
        "description": "三个小广播剧团队联合销售网络收听权的都市悬疑广播剧；含四个不可少语料轮次。",
    })
    _insert(conn, "shows", {
        "id": "show-ruling-case",
        "title": "裁定停播样剧",
        "owner_team_id": "team-lantern",
        "description": "用于演示附立即停止正式裁定的片段撤销、换版与剩余天数退款。",
    })

    # Indispensable scenes and original corpus rounds. Coordinates are milliseconds
    # on the canonical original recording timeline.
    required = [
        ("req-nc-open", "show-night-corridor", "S1", "雨夜敲门", 1, 0, 45_000),
        ("req-nc-talk-r1", "show-night-corridor", "S2", "廊下对话·第一轮", 1, 45_000, 120_000),
        ("req-nc-talk-r2", "show-night-corridor", "S2", "廊下对话·第二轮", 2, 120_000, 190_000),
        ("req-nc-finale", "show-night-corridor", "S3", "灯下真相", 1, 190_000, 280_000),
        ("req-ruling-main", "show-ruling-case", "R1", "裁定样剧主场次", 1, 0, 120_000),
    ]
    for rid, show, code, title, round_no, start, end in required:
        _insert(conn, "required_intervals", {
            "id": rid, "show_id": show, "scene_code": code, "scene_title": title,
            "round_no": round_no, "start_ms": start, "end_ms": end,
        })

    recordings = [
        ("rec-nc-original", "show-night-corridor", "《夜廊回声》原版演出录音", "original",
         "team-lantern", now - 100 * DAY, "ORIG-NC-2025-001", None),
        ("rec-nc-repl-talk2", "show-night-corridor", "廊下对话第二轮·正式登记替录", "replacement",
         "team-echo", now - 20 * DAY, "REG-REPL-NC-S2R2-001", "req-nc-talk-r2"),
        ("rec-nc-star-mix", "show-night-corridor", "走廊新混片段素材", "new_mix",
         "team-star", now - 5 * DAY, "REG-NEW-STAR-007", None),
        ("rec-ruling-original", "show-ruling-case", "裁定样剧原版录音", "original",
         "team-lantern", now - 30 * DAY, "ORIG-RULING-001", "req-ruling-main"),
        ("rec-ruling-repl", "show-ruling-case", "裁定样剧主场次登记替录", "replacement",
         "team-echo", now - 2 * DAY, "REG-RULING-REPL-001", "req-ruling-main"),
    ]
    for rid, show, title, kind, holder, registered, ref, replaces in recordings:
        _insert(conn, "recordings", {
            "id": rid, "show_id": show, "title": title, "kind": kind,
            "right_holder_id": holder, "registered_at_ms": registered,
            "registration_ref": ref, "replaces_interval_id": replaces,
        })

    clips = [
        ("clip-nc-open", "rec-nc-original", "敲门与雨声", 0, 45_000),
        ("clip-nc-talk-r1", "rec-nc-original", "廊下对话第一轮", 45_000, 120_000),
        ("clip-nc-talk-r2", "rec-nc-original", "廊下对话第二轮（原版）", 120_000, 190_000),
        ("clip-nc-finale", "rec-nc-original", "灯下真相", 190_000, 280_000),
        ("clip-nc-repl-talk2", "rec-nc-repl-talk2", "第二轮替录完整语料", 0, 70_000),
        ("clip-nc-star-wind", "rec-nc-star-mix", "走廊环境声新录", 0, 30_000),
        ("clip-nc-star-overlap", "rec-nc-star-mix", "叠入旁白新片段", 0, 25_000),
        ("clip-ruling-main", "rec-ruling-original", "裁定样剧主段", 0, 120_000),
        ("clip-ruling-repl", "rec-ruling-repl", "裁定样剧主场次替录", 0, 120_000),
    ]
    for cid, rec, title, start, end in clips:
        _insert(conn, "clips", {"id": cid, "recording_id": rec, "title": title,
                                "start_ms": start, "end_ms": end})

    performers = {
        "clip-nc-open": [("perf-lin-xia", "林夏")],
        "clip-nc-talk-r1": [("perf-lin-xia", "林夏"), ("perf-zhou-yu", "周屿")],
        "clip-nc-talk-r2": [("perf-lin-xia", "林夏"), ("perf-zhou-yu", "周屿")],
        "clip-nc-finale": [("perf-lin-xia", "林夏"), ("perf-zhou-yu", "周屿"), ("perf-shen-shu", "沈述")],
        "clip-nc-repl-talk2": [("perf-he-ting", "何听（登记替录）")],
        "clip-nc-star-wind": [("perf-star-sound", "星声音效组")],
        "clip-nc-star-overlap": [("perf-ye-lan", "叶岚（新片段）")],
        "clip-ruling-main": [("perf-chen-sheng", "陈声")],
        "clip-ruling-repl": [("perf-he-ting", "何听（登记替录）")],
    }
    for clip_id, people in performers.items():
        for pid, name in people:
            _insert(conn, "clip_performers", {"clip_id": clip_id, "performer_id": pid, "performer_name": name})

    licenses = [
        {
            "id": "lic-nc-cn-core", "right_holder_id": "team-lantern",
            "title": "夜廊回声·开场与前两轮对话·大中华区订单上限2",
            "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 400 * DAY,
            "max_active_orders": 2, "credit_required": 1, "credit_text": "灯匣广播剧团",
        },
        {
            "id": "lic-nc-cn-finale", "right_holder_id": "team-lantern",
            "title": "夜廊回声·终局源段·大中华区订单上限2",
            "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 400 * DAY,
            "max_active_orders": 2, "credit_required": 1, "credit_text": "灯匣广播剧团",
        },
        {
            "id": "lic-nc-jp-all", "right_holder_id": "team-lantern",
            "title": "夜廊回声·完整原版·日本区订单上限2",
            "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 400 * DAY,
            "max_active_orders": 2, "credit_required": 1, "credit_text": "灯匣广播剧团",
        },
        {
            "id": "lic-nc-us-all", "right_holder_id": "team-lantern",
            "title": "Night Corridor·完整原版·US订单上限1",
            "valid_from_ms": now - 30 * DAY, "valid_to_ms": now + 400 * DAY,
            "max_active_orders": 1, "credit_required": 1, "credit_text": "灯匣广播剧团",
        },
        {
            "id": "lic-nc-echo-cn-r2", "right_holder_id": "team-echo",
            "title": "第二轮登记替录·大中华区订单上限1",
            "valid_from_ms": now - 20 * DAY, "valid_to_ms": now + 420 * DAY,
            "max_active_orders": 1, "credit_required": 1, "credit_text": "回声实验室",
        },
        {
            "id": "lic-nc-star-cn-layer", "right_holder_id": "team-star",
            "title": "星声叠录新片段·中国大陆订单上限1",
            "valid_from_ms": now - 5 * DAY, "valid_to_ms": now + 200 * DAY,
            "max_active_orders": 1, "credit_required": 1, "credit_text": "星声团队",
        },
        {
            "id": "lic-nc-star-jp-layer", "right_holder_id": "team-star",
            "title": "星声叠录新片段·日本区订单上限1",
            "valid_from_ms": now - 5 * DAY, "valid_to_ms": now + 200 * DAY,
            "max_active_orders": 1, "credit_required": 1, "credit_text": "星声团队",
        },
        {
            "id": "lic-ruling-cn", "right_holder_id": "team-lantern",
            "title": "裁定样剧原版主段·中国大陆订单上限2（可被立即裁定撤销）",
            "valid_from_ms": now - 1 * DAY, "valid_to_ms": now + 180 * DAY,
            "max_active_orders": 2, "credit_required": 1, "credit_text": "灯匣广播剧团",
        },
        {
            "id": "lic-ruling-repl-cn", "right_holder_id": "team-echo",
            "title": "裁定样剧登记替录·中国大陆订单上限2",
            "valid_from_ms": now - 1 * DAY, "valid_to_ms": now + 180 * DAY,
            "max_active_orders": 2, "credit_required": 1, "credit_text": "回声实验室",
        },
    ]
    for lic in licenses:
        _insert(conn, "licenses", {
            **lic,
            "status": "active", "revoked_at_ms": None, "revocation_reason": "",
            "immediate_stop_ruling": 0, "ruling_reference": "", "created_at_ms": now,
        })

    territories = {
        "lic-nc-cn-core": ["CN", "HK", "TW"],
        "lic-nc-cn-finale": ["CN", "HK", "TW"],
        "lic-nc-jp-all": ["JP"],
        "lic-nc-us-all": ["US"],
        "lic-nc-echo-cn-r2": ["CN", "HK", "TW"],
        "lic-nc-star-cn-layer": ["CN"],
        "lic-nc-star-jp-layer": ["JP"],
        "lic-ruling-cn": ["CN"],
        "lic-ruling-repl-cn": ["CN"],
    }
    for lid, codes in territories.items():
        for code in codes:
            _insert(conn, "license_territories", {"license_id": lid, "territory_code": code})

    scopes = [
        ("scope-nc-core", "lic-nc-cn-core", "rec-nc-original", 0, 190_000),
        ("scope-nc-finale", "lic-nc-cn-finale", "rec-nc-original", 190_000, 280_000),
        ("scope-nc-jp-all", "lic-nc-jp-all", "rec-nc-original", 0, 280_000),
        ("scope-nc-us-all", "lic-nc-us-all", "rec-nc-original", 0, 280_000),
        ("scope-nc-echo-r2", "lic-nc-echo-cn-r2", "rec-nc-repl-talk2", 0, 70_000),
        ("scope-nc-star-cn", "lic-nc-star-cn-layer", "rec-nc-star-mix", 0, 30_000),
        ("scope-nc-star-jp", "lic-nc-star-jp-layer", "rec-nc-star-mix", 0, 30_000),
        ("scope-ruling-cn", "lic-ruling-cn", "rec-ruling-original", 0, 120_000),
        ("scope-ruling-repl", "lic-ruling-repl-cn", "rec-ruling-repl", 0, 120_000),
    ]
    for sid, lid, rec, start, end in scopes:
        _insert(conn, "license_scopes", {"id": sid, "license_id": lid, "recording_id": rec,
                                        "start_ms": start, "end_ms": end})

    _seed_versions(conn, now)

    from .distribution_seed import seed_distribution_catalog
    seed_distribution_catalog(conn, now)


def _seed_versions(conn: sqlite3.Connection, now: int) -> None:
    def version(vid: str, show: str, title: str, note: str):
        _insert(conn, "versions", {"id": vid, "show_id": show, "title": title,
                                  "status": "published", "created_at_ms": now, "source_note": note})

    def segment(sid: str, vid: str, pos: int, attribution: str, items: list[dict]):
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

    version("ver-nc-original", "show-night-corridor", "《夜廊回声》原版完整剪辑 v1",
            "按四个不可少轮次顺序剪辑；源段权利分别由大中华区核心/终局许可覆盖。")
    segment("seg-nc-v1-open", "ver-nc-original", 1,
            "《夜廊回声》开场《雨夜敲门》；制作：灯匣广播剧团；出演：林夏。",
            [{"clip": "clip-nc-open", "start": 0, "end": 45_000, "license": "lic-nc-cn-core"}])
    segment("seg-nc-v1-talk-r1", "ver-nc-original", 2,
            "《夜廊回声》廊下对话第一轮；制作：灯匣广播剧团；出演：林夏、周屿。",
            [{"clip": "clip-nc-talk-r1", "start": 45_000, "end": 120_000, "license": "lic-nc-cn-core"}])
    segment("seg-nc-v1-talk-r2", "ver-nc-original", 3,
            "《夜廊回声》廊下对话第二轮（原版）；制作：灯匣广播剧团；出演：林夏、周屿。",
            [{"clip": "clip-nc-talk-r2", "start": 120_000, "end": 190_000, "license": "lic-nc-cn-core"}])
    segment("seg-nc-v1-finale", "ver-nc-original", 4,
            "《夜廊回声》终局《灯下真相》；制作：灯匣广播剧团；出演：林夏、周屿、沈述。",
            [{"clip": "clip-nc-finale", "start": 190_000, "end": 280_000, "license": "lic-nc-cn-finale"}])

    version("ver-nc-replaced-r2", "show-night-corridor", "《夜廊回声》第二轮登记替录换版 v2",
            "第 3 轮使用正式登记替录；其余场次沿用原版，同订单可保留灯匣已有名额。")
    segment("seg-nc-v2-open", "ver-nc-replaced-r2", 1,
            "《夜廊回声》开场《雨夜敲门》；制作：灯匣广播剧团；出演：林夏。",
            [{"clip": "clip-nc-open", "start": 0, "end": 45_000, "license": "lic-nc-cn-core"}])
    segment("seg-nc-v2-talk-r1", "ver-nc-replaced-r2", 2,
            "《夜廊回声》廊下对话第一轮；制作：灯匣广播剧团；出演：林夏、周屿。",
            [{"clip": "clip-nc-talk-r1", "start": 45_000, "end": 120_000, "license": "lic-nc-cn-core"}])
    segment("seg-nc-v2-talk-r2", "ver-nc-replaced-r2", 3,
            "第二轮替录来源：回声实验室登记替录 REG-REPL-NC-S2R2-001；署名：回声实验室；出演：何听。",
            [{"clip": "clip-nc-repl-talk2", "start": 0, "end": 70_000, "license": "lic-nc-echo-cn-r2"}])
    segment("seg-nc-v2-finale", "ver-nc-replaced-r2", 4,
            "《夜廊回声》终局《灯下真相》；制作：灯匣广播剧团；出演：林夏、周屿、沈述。",
            [{"clip": "clip-nc-finale", "start": 190_000, "end": 280_000, "license": "lic-nc-cn-finale"}])

    version("ver-nc-jp-original", "show-night-corridor", "Night Corridor Japanese-region master",
            "日本区完整原版授权版本。")
    segment("seg-nc-jp-open", "ver-nc-jp-original", 1,
            "Night Corridor opening; rights: 灯匣广播剧团; cast: Lin Xia.",
            [{"clip": "clip-nc-open", "start": 0, "end": 45_000, "license": "lic-nc-jp-all"}])
    segment("seg-nc-jp-talk", "ver-nc-jp-original", 2,
            "Night Corridor conversations rounds 1-2; rights: 灯匣广播剧团; cast: Lin Xia, Zhou Yu.",
            [{"clip": "clip-nc-talk-r1", "start": 45_000, "end": 120_000, "license": "lic-nc-jp-all"},
             {"clip": "clip-nc-talk-r2", "start": 120_000, "end": 190_000, "license": "lic-nc-jp-all"}])
    segment("seg-nc-jp-finale", "ver-nc-jp-original", 3,
            "Night Corridor finale; rights: 灯匣广播剧团; cast: Lin Xia, Zhou Yu, Shen Shu.",
            [{"clip": "clip-nc-finale", "start": 190_000, "end": 280_000, "license": "lic-nc-jp-all"}])

    version("ver-ruling-v1", "show-ruling-case", "裁定样剧原版 v1", "立即裁定撤销演示用当前版本。")
    segment("seg-ruling-v1", "ver-ruling-v1", 1,
            "《裁定样剧》主场次；制作与权利署名：灯匣广播剧团；出演：陈声。",
            [{"clip": "clip-ruling-main", "start": 0, "end": 120_000, "license": "lic-ruling-cn"}])

    version("ver-ruling-repl", "show-ruling-case", "裁定样剧登记替录合规版 v2",
            "裁定后仍符合购买内容（CN、主场次完整覆盖）的切换版本。")
    segment("seg-ruling-repl", "ver-ruling-repl", 1,
            "《裁定样剧》主场次替录；登记号 REG-RULING-REPL-001；署名：回声实验室；出演：何听。",
            [{"clip": "clip-ruling-repl", "start": 0, "end": 120_000, "license": "lic-ruling-repl-cn"}])


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Seed the radio-rights demo database")
    parser.add_argument("--db", default="data/radio_rights.db")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    created = seed_database(args.db, reset=args.reset)
    print(f"seeded={created} db={args.db} now={iso_from_ms(now_ms())}")


if __name__ == "__main__":
    main()
