"""End-to-end HTTP demo for the parallel-editing merge workspace.

Expects the API to be running (see scripts/merge_demo.sh).

    python3 -m radio_rights.merge_demo --base-url http://127.0.0.1:8200
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request

DEADLINE = "2027-12-04T12:00:00Z"
SHOW = "show-night-corridor"
BASE = "ver-nc-original"

ASSERTIONS = {"count": 0, "failed": 0}


def call(method: str, url: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def check(label: str, condition: bool, detail=""):
    ASSERTIONS["count"] += 1
    if not condition:
        ASSERTIONS["failed"] += 1
        print(f"  FAIL {label} {detail}")
    else:
        print(f"  ok   {label}")


def make_workspace(base, wid):
    status, ws = call("POST", f"{base}/api/merge/workspaces", {
        "id": wid, "show_id": SHOW, "base_version_id": BASE})
    assert status == 201, ws
    return ws


def submit(base, wid, pid, ranges, base_draft=1, title=""):
    status, proposal = call("POST", f"{base}/api/merge/workspaces/{wid}/proposals", {
        "id": pid, "base_draft": base_draft, "title": title or pid, "ranges": ranges})
    return status, proposal


def approve(base, wid, pid, reviewer):
    call("POST", f"{base}/api/merge/workspaces/{wid}/proposals/{pid}/approve",
         {"reviewer": reviewer})


def replace(start, end, clip, s, e, attribution):
    return {"start_ms": start, "end_ms": end, "action": "replace",
            "attribution": attribution,
            "pieces": [{"clip_id": clip, "source_start_ms": s, "source_end_ms": e}]}


REPL = replace(120000, 190000, "clip-nc-repl-talk2", 0, 70000,
               "第二轮替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室；出演：何听。")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8200")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    ws_url = f"{base}/api/merge/workspaces"

    print("① 工作区从现有剪辑版开始，时间轴从 0 连续排布")
    make_workspace(base, "WS-MAIN")
    status, draft = call("GET", f"{ws_url}/WS-MAIN/drafts/1")
    check("第 1 稿可查", status == 200 and draft["version_no"] == 1)
    check("4 段", len(draft["segments"]) == 4)
    check("从 0 开始且连续", draft["timeline_start_ms"] == 0
          and all(s["timeline_start_ms"] == prev["timeline_end_ms"]
                  for prev, s in zip(draft["segments"], draft["segments"][1:])))
    check("总时长 280000ms", draft["duration_ms"] == 280000)

    print("② 提交提案（提交后内容固定），未签核不能合入")
    status, p = submit(base, "WS-MAIN", "P-REPL", [dict(REPL)],
                       title="剪辑师甲：第二轮改用登记替录")
    check("提案 201 且未签核", status == 201 and not p["signed_off"], p)
    status, err = call("POST", f"{ws_url}/WS-MAIN/proposals/P-REPL/merge")
    check("未签核合入 409", status == 409
          and err["error"]["code"] == "MERGE_SIGNOFF_REQUIRED", err)

    print("③ 审片员签核后合入；每份提案最多合入一次")
    approve(base, "WS-MAIN", "P-REPL", "审片员-甲")
    status, merged = call("POST", f"{ws_url}/WS-MAIN/proposals/P-REPL/merge")
    check("合入生成第 2 稿", status == 200 and merged["draft"]["version_no"] == 2, merged)
    check("第 3 段来自提案 P-REPL",
          merged["draft"]["segments"][2]["origin_proposal_ids"] == ["P-REPL"])
    status, err = call("POST", f"{ws_url}/WS-MAIN/proposals/P-REPL/merge")
    check("重复合入 400", status == 400, err)

    print("④ 交付前查询：看出每段来自哪份提案")
    status, st = call("GET", f"{ws_url}/WS-MAIN/delivery-status")
    check("可交付", status == 200 and st["deliverable"])
    check("P-REPL 素材仍保留且签核有效",
          st["signoffs"] and st["signoffs"][0]["proposal_id"] == "P-REPL"
          and st["signoffs"][0]["signed_off"])

    print("⑤ 撤回签核不会回滚已合入剪辑，但会阻塞交付并指出缺哪份签核")
    call("POST", f"{ws_url}/WS-MAIN/proposals/P-REPL/withdraw", {"reviewer": "审片员-甲"})
    status, err = call("POST", f"{ws_url}/WS-MAIN/deliver", {
        "expected_draft": 2, "territory": "CN", "rights_deadline": DEADLINE})
    check("撤回后交付 409 且点名 P-REPL",
          status == 409 and err["error"]["code"] == "DELIVERY_BLOCKED"
          and err["error"]["details"]["missing_signoffs"][0]["proposal_id"] == "P-REPL", err)
    status, still = call("GET", f"{ws_url}/WS-MAIN/drafts/2")
    check("撤回未回滚剪辑", still["segments"][2]["origin_proposal_ids"] == ["P-REPL"])

    print("⑥ 换入素材被后续已签核改稿全部替掉后，原签核不再影响交付")
    status, p2 = submit(base, "WS-MAIN", "P-REPL-2", [dict(REPL)],
                        base_draft=2, title="剪辑师乙：再次替换同区域")
    check("新提案基于第 2 稿", status == 201 and p2["base_draft_id"] == merged["draft"]["draft_id"])
    approve(base, "WS-MAIN", "P-REPL-2", "审片员-乙")
    call("POST", f"{ws_url}/WS-MAIN/proposals/P-REPL-2/merge")
    status, st = call("GET", f"{ws_url}/WS-MAIN/delivery-status")
    check("P-REPL 的素材已不在当前稿",
          st["deliverable"] and [s["proposal_id"] for s in st["signoffs"]] == ["P-REPL-2"], st)

    print("⑦ 交付：指定预期当前稿/地区/授权截止；成功返回新成品版本号")
    status, delivery = call("POST", f"{ws_url}/WS-MAIN/deliver", {
        "expected_draft": 3, "territory": "CN", "rights_deadline": DEADLINE})
    check("交付 201", status == 201, delivery)
    version_id = delivery["delivery"]["version_id"] if status == 201 else ""
    check("返回新成品版本号", version_id.startswith("ver-"))

    print("⑧ 新成品可直接供现有下单接口使用")
    status, order = call("POST", f"{base}/api/orders", {
        "id": "ORD-MERGE-DEMO", "show_id": SHOW, "version_id": version_id,
        "territory": "CN", "buyer_name": "合稿演示买家",
        "committed_expires_at": DEADLINE, "price_cents": 12800})
    check("下单 201", status == 201, order)

    print("⑨ 预期稿过时拒绝交付")
    status, err = call("POST", f"{ws_url}/WS-MAIN/deliver", {
        "expected_draft": 2, "territory": "CN", "rights_deadline": DEADLINE})
    check("过时期望稿 409 STALE_DRAFT", status == 409
          and err["error"]["code"] == "STALE_DRAFT", err)

    print("⑩ 旧稿提案与已合入改动冲突时整份不合入，并指出冲突区间与提案")
    make_workspace(base, "WS-CONFLICT")
    submit(base, "WS-CONFLICT", "C-OLD",
           [{"start_ms": 120000, "end_ms": 190000, "action": "delete"}],
           title="旧稿：删掉第二轮")
    submit(base, "WS-CONFLICT", "C-NEW", [dict(REPL)],
           base_draft=1, title="新稿：替换第二轮")
    approve(base, "WS-CONFLICT", "C-OLD", "审片员-甲")
    approve(base, "WS-CONFLICT", "C-NEW", "审片员-甲")
    call("POST", f"{ws_url}/WS-CONFLICT/proposals/C-NEW/merge")
    status, err = call("POST", f"{ws_url}/WS-CONFLICT/proposals/C-OLD/merge")
    check("冲突 409 MERGE_CONFLICT", status == 409
          and err["error"]["code"] == "MERGE_CONFLICT", err)
    check("指出相关提案 C-NEW",
          err["error"]["details"]["conflicting_proposal_ids"] == ["C-NEW"],
          err["error"]["details"])
    check("指出冲突区间",
          err["error"]["details"]["conflicts"][0]["range_start_ms"] == 120000
          and err["error"]["details"]["conflicts"][0]["range_end_ms"] == 190000,
          err["error"]["details"]["conflicts"])
    status, prop = call("GET", f"{ws_url}/WS-CONFLICT/proposals/C-OLD")
    check("提案标记 conflicted 且稿件仍为 2",
          prop["status"] == "conflicted"
          and call("GET", f"{ws_url}/WS-CONFLICT/drafts/current")[1]["version_no"] == 2)

    print("⑪ 出发稿后仅挪动位置：合稿在当前位置处理（此处改动使后续内容左移 35s）")
    make_workspace(base, "WS-MOVE")
    submit(base, "WS-MOVE", "M-OPEN",
           [replace(0, 45000, "clip-nc-star-wind", 0, 10000,
                    "缩短开场；署名：星声团队")], title="缩短开场")
    submit(base, "WS-MOVE", "M-R2", [dict(REPL)],
           base_draft=1, title="仍按第 1 稿坐标替换第二轮")
    approve(base, "WS-MOVE", "M-OPEN", "审片员-甲")
    approve(base, "WS-MOVE", "M-R2", "审片员-甲")
    first = call("POST", f"{ws_url}/WS-MOVE/proposals/M-OPEN/merge")[1]["draft"]
    check("开场缩短 45s→10s，总时长 245000ms", first["duration_ms"] == 245000)
    moved = call("POST", f"{ws_url}/WS-MOVE/proposals/M-R2/merge")[1]["draft"]
    repl = [s for s in moved["segments"] if "M-R2" in s["origin_proposal_ids"]]
    check("第二轮在当前位置 85000ms 被替换（原坐标 120000 减去 35000）",
          repl and repl[0]["timeline_start_ms"] == 85000, repl)

    print(f"\n{ASSERTIONS['count']} assertions, {ASSERTIONS['failed']} failed")
    if ASSERTIONS["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
