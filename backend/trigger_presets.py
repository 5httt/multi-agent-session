"""Room-local observations. Only an explicit user rule may dispatch an action."""

import json
import time

from backend import coordination
from backend.workbench import ApiError, fields


PRESETS = {
    "external": ("外部信号", "外部服务向本群提交信号时，记录名称和编号。"),
    "failure": ("成员执行失败", "公开派发失败时，提示席位和故障类型。"),
    "stalled": ("10 分钟无进展", "公开派发连续 10 分钟没有输出或工具进展时提醒一次，等待原生确认时除外。"),
    "rework_repeated": ("连续返工", "同一画布步骤连续两次打回，或同一成员连续三次提出相同修订时提醒。"),
    "task_completed": ("任务完成", "协作任务完成或本群生成完成报告时，记录对应编号。"),
    "implementation_supplement": ("实现中收到全群补充", "基础流程或画布实现期间，记录用户新增的全群补充编号。"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS trigger_preferences(
 room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE, preset TEXT, enabled INTEGER, after_id INTEGER, changed REAL,
 PRIMARY KEY(room_id,preset));
CREATE TABLE IF NOT EXISTS trigger_activity(
 id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
 preset TEXT, event TEXT, source TEXT, detail TEXT, created REAL);
CREATE INDEX IF NOT EXISTS activity_by_room ON trigger_activity(room_id,id);
CREATE INDEX IF NOT EXISTS pending_peers ON peer_requests(room_id) WHERE status='pending';
CREATE INDEX IF NOT EXISTS open_group_tasks ON group_tasks(room_id) WHERE status NOT IN ('completed','cancelled');
CREATE TEMP TABLE trigger_stalls(run_id INTEGER PRIMARY KEY, progress_id INTEGER);
CREATE TEMP TRIGGER clear_stall AFTER UPDATE OF status ON runs WHEN OLD.status='running' AND NEW.status!='running'
BEGIN DELETE FROM trigger_stalls WHERE run_id=NEW.id; END;
"""

# Classify at insertion, before the workflow can advance to a different step.
CAPTURE = {
    "message": """CASE
        WHEN NEW.event_type IN ('task_completed','workflow_completed') THEN 'task_completed'
        WHEN NEW.event_type='workflow_result' AND instr(NEW.text,'"refine"') THEN 'rework_repeated'
        WHEN NEW.event_type='user_interjection' AND NEW.actor='user' AND NEW.visibility='public'
         AND coalesce(NEW.targets,'[]')='[]' AND (
          (SELECT phase FROM rooms WHERE id=NEW.room_id) IN ('backend','frontend','single','worktree')
          OR EXISTS(SELECT 1 FROM workflow_runs w JOIN workflow_entries e ON e.id=w.current_entry_id
            WHERE w.room_id=NEW.room_id AND w.status='running' AND e.review_receipts IS NULL
            AND json_extract(w.snapshot,'$.nodes."' || e.node_id || '".mode') IN ('single','worktree')
            AND coalesce(json_extract(w.snapshot,'$.nodes."' || e.node_id || '".module'),'')!='inspect'))
         THEN 'implementation_supplement' END""",
    "run": "CASE WHEN NEW.status='failed' THEN 'failure' END",
    "exit": "CASE WHEN NEW.outcome='changes_requested' THEN 'rework_repeated' END",
}


def toggle(db, rid, key, data, cursor):
    if key not in PRESETS:
        raise ApiError(404, "内置提醒不存在")
    fields(data, ("enabled",))
    enabled = data.get("enabled")
    if type(enabled) is not bool:
        raise ApiError(400, "请指定启用状态")
    old = db.execute("SELECT enabled FROM trigger_preferences WHERE room_id=? AND preset=?", (rid,key)).fetchone()
    if enabled != (bool(old[0]) if old else True):
        db.execute("INSERT OR REPLACE INTO trigger_preferences VALUES(?,?,?,?,?)", (rid,key,enabled,cursor,time.time()))
    return 200, dict(id=key, enabled=enabled)


def activity(db, rid, limit):
    return [dict(row, name=PRESETS[row["preset"]][0]) for row in db.execute(
        "SELECT id,preset,event,source,detail,created FROM trigger_activity WHERE room_id=? ORDER BY id DESC LIMIT ?",
        (rid,limit))]


def panel(db, room, seats):
    rid = room["id"]
    disabled = {r[0] for r in db.execute("SELECT preset FROM trigger_preferences WHERE room_id=? AND NOT enabled",(rid,))}
    presets = [dict(id=k, name=name, description=desc, enabled=k not in disabled) for k,(name,desc) in PRESETS.items()]
    seat = coordination.default_seat(db, room)
    return dict(presets=presets, activity=activity(db,rid,80), effective_coordinator=seat if seat in seats else "")


def summary(db, rid):
    counts = db.execute("""SELECT
        ?-(SELECT count(*) FROM trigger_preferences WHERE room_id=? AND NOT enabled) AS enabled_count,
        (SELECT count(*) FROM peer_requests WHERE room_id=? AND status='pending') AS pending_requests,
        (SELECT count(*) FROM group_tasks WHERE room_id=? AND status NOT IN ('completed','cancelled')) AS open_tasks""",
        (len(PRESETS),rid,rid,rid)).fetchone()
    recent = activity(db, rid, 1)
    muted = bool(recent and db.execute(
        "SELECT 1 FROM trigger_preferences WHERE room_id=? AND preset=? AND NOT enabled",
        (rid, recent[0]["preset"])).fetchone())
    return dict(coordination_summary=dict(counts, latest_muted=muted), latest_activity=recent[0] if recent else None)


def record(db, rid, key, event, source, detail, now):
    db.execute("INSERT INTO trigger_activity(room_id,preset,event,source,detail,created) VALUES(?,?,?,?,?,?)",
               (rid,key,event,source,detail,now))
    db.execute("DELETE FROM trigger_activity WHERE room_id=? AND id < ("
               "SELECT id FROM trigger_activity WHERE room_id=? ORDER BY id DESC LIMIT 1 OFFSET 79)", (rid,rid))


def observe(db, q, kinds, event, labels, now):
    key, rid = q["preset"], q["room_id"]
    if not key or not kinds or event.get("continued"):
        return
    if db.execute("SELECT 1 FROM trigger_preferences WHERE room_id=? AND preset=? "
                  "AND (NOT enabled OR after_id>=?)",(rid,key,q["id"])).fetchone():
        return
    # Never copy signal bodies, exception messages, chat contents or file names into the activity feed.
    actor = event["actor"]
    kind = key
    if key == "external":
        source, detail = f"{event['name']} · 信号 #{q['id']}", "本群已收到外部信号。"
    elif key == "failure":
        kind = next((k for k in labels if k in kinds and k not in ("failed","fallback_exhausted")), "failed")
        source, detail = f"@{actor} · 派发 #{event['run_id']}", labels[kind] + "，请查看派发回执。"
    elif key == "task_completed" and "task_completed" in kinds and event.get("task_id"):
        owner = db.execute("SELECT owner FROM group_tasks WHERE room_id=? AND id=?",(rid,event["task_id"])).fetchone()
        source = f"@{owner[0] if owner and owner[0] else actor} · T{event['task_id']} · 发言 #{event['message_id']}"
        detail = "协作任务已标记完成。"
    elif key == "task_completed" and "workflow_completed" in kinds:
        kind, source, detail = "workflow_completed", f"工作台 · 完成报告 #{event['message_id']}", "本群已生成完成报告。"
    elif key == "implementation_supplement" and key in kinds:
        source, detail = f"用户 · 发言 #{event['message_id']}", "实现期间收到全群补充，请核对送达情况。"
    elif key == "rework_repeated" and "discussion_repeated" in kinds:
        kind, source = "discussion_repeated", f"@{actor} · 发言 #{event['message_id']}"
        detail = "连续三次提出相同修订，请核对讨论分歧。"
    elif key == "rework_repeated" and key in kinds:
        reviewer = f"@{event['review_actor']} · " if event.get("review_actor") else ""
        source, detail = f"{reviewer}步骤 {event['node']} · 执行 #{q['item']}", "连续两次审查打回，请核对验收要求。"
    else:
        return
    record(db, rid, key, kind, source, detail, now)


def stalled(service, db, now):
    # queued_seats limits the search to live runs. Only inspect events from the current request.
    rows = db.execute("""SELECT r.id,r.room_id,coalesce(r.participant_id,r.actor) AS seat,r.cutoff,s.progress_id
        FROM runs r JOIN rooms c ON r.room_id=c.id
        LEFT JOIN trigger_preferences p ON p.room_id=r.room_id AND p.preset='stalled'
        LEFT JOIN trigger_stalls s ON s.run_id=r.id
        WHERE r.status='running' AND r.visibility!='private' AND NOT c.library_deleting
        AND coalesce(r.invoked_ms,r.dispatched_ms)<=? AND r.id NOT IN (SELECT run_id FROM trigger_runs)
        AND (p.enabled IS NULL OR (p.enabled AND p.changed<=?))""", ((now-600)*1000,now-600)).fetchall()
    for row in rows:
        rid, run = row["room_id"], row["id"]
        if service.framework.native_approvals and db.execute(
                "SELECT 1 FROM events WHERE run_id=? AND id IN (SELECT value FROM json_each(?))",
                (run, json.dumps(list(service.framework.native_approvals)))).fetchone():
            continue
        last = db.execute("SELECT id,unixepoch(created_at) FROM events WHERE room_id=? AND id>? AND run_id=? "
                          "AND (kind IN ('delta','tool','message') OR event_type='native_approval_answer') "
                          "AND trim(text)!='' ORDER BY id DESC LIMIT 1",(rid,row["cutoff"],run)).fetchone()
        token = last[0] if last else 0
        if token == row["progress_id"] or last and last[1] > now-600:
            continue
        record(db,rid,"stalled","stalled",f"@{row['seat']} · 派发 #{run}","已连续 10 分钟未见进展，请查看运行状态。",now)
        db.execute("INSERT OR REPLACE INTO trigger_stalls VALUES(?,?)",(run,token))
