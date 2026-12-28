"""Immutable, room-scoped delivery records. A workflow can finish more than once."""

import hashlib
import json
import re
from datetime import datetime, timezone

from backend.room_context import excerpt
from backend.workbench import ApiError
from backend.workflow_roles import IMPLEMENTATION_MODULES


SCHEMA = """
CREATE TABLE IF NOT EXISTS completion_reports(
 id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
 room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
 entry_id INTEGER UNIQUE REFERENCES workflow_entries(id) ON DELETE CASCADE,
 report TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS room_completions ON completion_reports(room_id,id);
"""

INSTRUCTION = (
    "只有所选连线 terminal=true 才是终审。须核对整体目标、用户补充和各阶段结果，"
    "全部必需项均已验证且无阻塞问题才能结束。逐项引用测试、产物或消息编号，说明遗留问题的影响与下一步。"
    "仅此时在选线工具参数或结果 JSON 中增加 completion 对象，"
    '格式为 \"completion\":{\"reason\":\"逐项说明为何完成\",\"evidence\":[\"验证范围、方法及真实结果\"],'
    '\"remaining\":[\"非阻塞遗留问题及影响\"],\"unverified\":[\"未验证事项及原因\"]}。'
    "没有遗留或未验证事项用空数组，禁止编造证据。"
)


def workspace_digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def validate(detail):
    def meaningful(value):
        return isinstance(value, str) and bool(value.strip()) and value.strip() not in (
            "逐项说明为何完成", "验证范围、方法及真实结果", "非阻塞遗留问题及影响", "未验证事项及原因")
    if not isinstance(detail, dict) or not meaningful(detail.get("reason")):
        raise ValueError("终审通过须提交完成说明 completion，写明完成依据")
    for key in ("evidence", "remaining", "unverified"):
        items = detail.get(key)
        if not isinstance(items, list) or (key == "evidence" and not items) or not all(map(meaningful, items)):
            raise ValueError("完成说明 completion." + key + " 需为逐项说明的文本数组，证据不能为空")
    return {k: detail[k] for k in ("reason", "evidence", "remaining", "unverified")}


def publish(db, rid, title, *, reviews, summary, pending, basis, entry_id=None, **details):
    from backend.framework import tagged
    attention = len(pending) + sum(len(r["remaining"]) + len(r["unverified"]) for r in reviews)
    text = title + (" · 有待关注事项" if attention else "")
    seq = tagged(db, rid, "system", "system", text, event_type="workflow_completed")
    report = dict(id=seq, title=text, basis=basis, reviews=reviews, pending=pending, summary=summary,
                  entry_id=entry_id, **details)
    db.execute("INSERT INTO completion_reports(id,room_id,entry_id,report) VALUES(?,?,?,?)",
               (seq, rid, entry_id, json.dumps(report, ensure_ascii=False)))


def public_result(text):
    return re.sub(r"(?m)^[ \t]*\[\[WORKFLOW_RESULT .*\]\][ \t\r]*$", "", text or "").strip()


def work_reports(db, run_id, snap, eid):
    """A retry replaces its own stage's draft. A follow-up starts a new delivery."""
    rows = db.execute("""
        WITH visits AS (
            SELECT id,node_id,1 + count(CASE WHEN outcome='stage_passed' THEN 1 END)
                OVER (ORDER BY id) AS stage
            FROM workflow_entries
            WHERE workflow_run_id=? AND status='completed' AND id<=?
              AND id>coalesce((SELECT max(e.id) FROM workflow_entries e
                  JOIN completion_reports c ON c.entry_id=e.id WHERE e.workflow_run_id=? AND e.id<?),0)
        ), latest AS (SELECT max(id) AS id,stage FROM visits GROUP BY stage,node_id)
        SELECT e.id,e.node_id,latest.stage,coalesce(e.review_receipts,e.votes) AS receipts
        FROM latest JOIN workflow_entries e USING(id) ORDER BY e.id
    """, (run_id, eid, run_id, eid))
    reports = []
    for row in rows:
        node = snap.get("entry_history", {}).get(str(row["id"])) or snap["nodes"].get(row["node_id"])
        if not node or node.get("module") not in IMPLEMENTATION_MODULES or node["mode"] not in ("single", "worktree"):
            continue
        for vote in json.loads(row["receipts"]):
            if vote.get("outcome") != "completed":
                continue
            text = public_result(vote.get("text")) or vote.get("reason") or vote.get("handoff")
            if text:
                reports.append(dict(entry_id=row["id"], stage=row["stage"], name=node["name"], agent=vote["agent"],
                                    event_id=vote.get("event_id"), text=excerpt(text, 360)))
    return reports


def workflow(db, flow, snap, eid):
    from backend import workflow_merge
    from backend.deliveries import workflow_pending
    entry = db.execute("SELECT * FROM workflow_entries WHERE id=?", (eid,)).fetchone()
    reviews, summary, basis = [], "", "execution"
    if entry:
        node = snap["nodes"][entry["node_id"]]
        votes = json.loads(entry["votes"])
        manual = entry["route_actor"] == "user"
        delegated = entry["review_receipts"] is not None
        expected = [node["route_agent"]] if delegated else json.loads(entry["members"])
        if (delegated or node["mode"] == "review_panel") and not manual:
            reviews = [dict(agent=v["agent"], **validate(v["completion"])) for v in votes
                       if v.get("outcome") == entry["outcome"] and v.get("edge_id", entry["edge_id"]) == entry["edge_id"]
                       and "completion" in v]
        if reviews and len(reviews) == len(expected) and {r["agent"] for r in reviews} == set(expected):
            basis = "panel"
            summary = "；".join("@" + r["agent"] + " " + r["reason"] for r in reviews)
        else:
            basis = "manual" if manual or node["mode"] == "human" or not votes or node["mode"] == "review_panel" else "execution"
            summary = (entry["route_reason"] if manual else "") or public_result(entry["result"])
        if choice := workflow_merge.choice_note(workflow_merge.read(entry)):
            summary = choice + "以下是选择前各席位的回执，部分改动可能未采用。\n" + summary if basis == "execution" else choice + summary
    publish(db, flow["room_id"], f"工作流 #{flow['workflow_id']} 已完成", basis=basis, entry_id=eid,
            workflow_id=flow["workflow_id"], run_id=flow["id"], reviews=reviews, summary=summary,
            work_reports=work_reports(db, flow["id"], snap, eid),
            goal=snap["input"], pending=workflow_pending(db, flow["id"]))


def classic(db, room, pending):
    rows = db.execute(
        "SELECT e.actor,e.text,e.id,r.role FROM events e JOIN runs r ON e.run_id=r.id WHERE e.room_id=? "
        "AND e.visibility='public' AND e.kind='message' AND e.id>? AND r.workflow_entry_id IS NULL "
        "AND r.role IN ('review','single','frontend','backend','worktree') "
        "AND e.id>coalesce((SELECT max(id) FROM completion_reports WHERE room_id=?),0) ORDER BY e.id",
        (room["id"], room["contract_id"] or 0, room["id"])).fetchall()
    summary = "\n\n".join(f"@{r['actor']} · #{r['id']}\n{r['text']}" for r in rows
                            if r["role"] == "review" or r == rows[-1])
    publish(db, room["id"], "基础流程已完成", basis="classic", reviews=[], summary=summary, pending=pending)


def _utc_ms(value):
    # workflow_runs uses SQLite UTC, while events include an explicit Z.
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return round(stamp.timestamp() * 1000)


def workflow_timing(db, flow, *, event_id=None, finished_at=None):
    """Time one delivery, including pauses. A follow-up may share the same run ID."""
    upper = event_id if event_id is not None else 2**63 - 1
    previous = db.execute(
        "SELECT c.id FROM workflow_entries e JOIN completion_reports c ON c.entry_id=e.id "
        "WHERE e.workflow_run_id=? AND c.id<? ORDER BY e.id DESC LIMIT 1",
        (flow["id"], upper)).fetchone()
    start = None
    if previous:
        # Subsequent redirects within this delivery must not restart its clock.
        start = db.execute(
            "SELECT created_at FROM events WHERE room_id=? AND id>? AND id<? AND event_type='workflow_followup' "
            "AND kind='user' AND visibility='public' ORDER BY id LIMIT 1",
            (flow["room_id"], previous[0], upper)).fetchone()
        if not start:
            return None
    elif group := re.fullmatch(r"group-([0-9]{1,19})", flow["request_id"]):
        # The launch message is the trigger. Other refs may be days-old materials.
        start = db.execute(
            "SELECT created_at FROM events WHERE room_id=? AND id=? AND kind='user' AND visibility='public'",
            (flow["room_id"], group[1])).fetchone()
    try:
        started = _utc_ms(start[0] if start else flow["created_at"])
        result = dict(started_ms=started)
        if event_id is not None:
            result["finished_ms"] = max(started, _utc_ms(finished_at))
        return result
    except (ValueError, AttributeError, OverflowError):
        return None  # A legacy timestamp must never block report access.


def delivery_timing(db, rid, event_id):
    row = db.execute(
        "SELECT w.id,w.room_id,w.request_id,w.created_at,t.created_at AS finished_at "
        "FROM completion_reports c JOIN events t ON t.id=c.id "
        "JOIN workflow_entries e ON e.id=c.entry_id JOIN workflow_runs w ON w.id=e.workflow_run_id "
        "WHERE c.id=? AND c.room_id=? AND w.room_id=c.room_id", (event_id, rid)).fetchone()
    if row:
        return workflow_timing(db, row, event_id=event_id, finished_at=row["finished_at"])


def get(db, rid, event_id):
    row = db.execute("SELECT report FROM completion_reports WHERE room_id=? AND id=?", (rid, event_id)).fetchone()
    if not row:
        raise ApiError(404, "未找到本群完成报告")
    report = json.loads(row[0])
    if timing := delivery_timing(db, rid, event_id):
        report["timing"] = timing
    return report


def history(db, rid):
    reports = [dict(r) for r in db.execute(
        "SELECT c.id,e.text AS title,e.created_at FROM completion_reports c JOIN events e ON e.id=c.id "
        "WHERE c.room_id=? ORDER BY c.id DESC", (rid,))]
    for report in reports:
        if timing := delivery_timing(db, rid, report["id"]):
            report["timing"] = timing
    return reports
