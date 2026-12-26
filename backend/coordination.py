"""Room-local tasks and explicit public peer requests on the existing worker queue."""

import json
import re

from backend.workbench import ApiError, fields


SCHEMA = """
CREATE TABLE IF NOT EXISTS coordination_settings(
 room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
 enabled INTEGER NOT NULL, coordinator TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS group_tasks(
 id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
 owner TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
 dependencies TEXT NOT NULL, summary TEXT DEFAULT '', artifacts TEXT DEFAULT '[]');
CREATE INDEX IF NOT EXISTS group_tasks_room ON group_tasks(room_id,id);
CREATE TABLE IF NOT EXISTS peer_inbox(
 id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
 room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, target TEXT NOT NULL, recipient INTEGER);
CREATE INDEX IF NOT EXISTS inbox_target ON peer_inbox(room_id,target,recipient);
CREATE TABLE IF NOT EXISTS peer_requests(
 id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
 room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, sender TEXT NOT NULL, target TEXT NOT NULL,
 text TEXT NOT NULL, status TEXT DEFAULT 'pending', answer TEXT DEFAULT '',
 run_id INTEGER UNIQUE, origin INTEGER, waiting INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS group_requests ON peer_requests(room_id,id);
"""

REQUEST = re.compile(r"\[\[COORDINATE (\{.*\})\]\]")


def settings(db, rid):
    row = db.execute("SELECT enabled,coordinator FROM coordination_settings WHERE room_id=?", (rid,)).fetchone()
    return (bool(row[0]), row[1]) if row else (False, "")


def members(db, rid):
    return {r[0]: r[1] for r in db.execute(
        "SELECT id,display_tag FROM chat_participants WHERE room_id=? AND removed=0 ORDER BY rowid", (rid,))}


def liaison(room, participants):
    """The user's contact is a specific seat, independent of team scheduling."""
    seats = [p["id"] for p in participants]
    if room["liaison_id"] in seats:
        return room["liaison_id"]
    pool = [p["id"] for p in participants if p["in_discussion"]] or seats
    return "gpt" if "gpt" in pool else next(iter(pool), None)


def tasks(db, rid):
    return [dict(r, dependencies=json.loads(r["dependencies"]), artifacts=json.loads(r["artifacts"]))
            for r in db.execute("SELECT * FROM group_tasks WHERE room_id=? ORDER BY id", (rid,))]


def view(db, rid):
    enabled, coordinator = settings(db, rid)
    return dict(enabled=enabled, coordinator=coordinator, tasks=tasks(db, rid),
                members=[dict(id=k, display_tag=v) for k, v in members(db, rid).items()],
                requests=[dict(r) for r in db.execute("SELECT id,sender,target,text,status,answer FROM peer_requests "
                                                     "WHERE room_id=? ORDER BY id DESC", (rid,))])


def text(s, maximum=4000, *, blank=False):
    if not isinstance(s, str) or len(s) > maximum or not blank and not s.strip():
        raise ApiError(400, f"请提供有效文本，最多 {maximum} 字")
    return s.strip()


def seat(db, rid, value, *, optional=False):
    if optional and value == "":
        return ""
    if not isinstance(value, str) or value not in members(db, rid):
        raise ApiError(400, "请选择本群现有席位")
    return value


def default_seat(db, room):
    from backend.framework import config
    rid = room["id"]
    chosen = settings(db, rid)[1]
    if chosen:
        return chosen
    row = db.execute("SELECT w.snapshot FROM workflow_runs w WHERE room_id=? ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
    if row:
        for node in json.loads(row[0])["nodes"].values():
            if node.get("mode") == "review_panel" and node.get("agents"):
                return node["agents"][0]
    return config(room).get("assignments", {}).get("review", "")


def change_task(db, room, data, actor=None):
    from backend.framework import tagged
    rid = room["id"]
    known = {t["id"]: t for t in tasks(db, rid)}
    new = data["action"] == "create_task"
    if new:
        fields(data, ("action", "owner", "title", "dependencies"))
        deps = data.get("dependencies", [])
        if (not isinstance(deps, list) or any(type(i) is not int or i not in known for i in deps)
                or len(set(deps)) != len(deps)):
            raise ApiError(400, "前置任务须为本群已存在且不重复的任务编号")
        owner = seat(db, rid, data.get("owner", actor or ""), optional=True)
        title = text(data.get("title"), 500)
        status = "blocked" if any(known[i]["status"] != "completed" for i in deps) else "pending"
        tid = db.execute("INSERT INTO group_tasks(room_id,title,owner,status,dependencies) VALUES(?,?,?,?,?)",
                         (rid, title, owner, status, json.dumps(deps))).lastrowid
        kind = "task_created"
    else:
        fields(data, ("action","id","owner","status","summary","artifacts"))
        tid = data.get("id")
        if type(tid) is not int or tid not in known:
            raise ApiError(404, "未找到本群任务")
        prev = known[tid]
        title = prev["title"]
        owner = seat(db, rid, data.get("owner", prev["owner"]), optional=True)
        status = data.get("status", prev["status"])
        if status not in ("pending","running","completed","cancelled","blocked"):
            raise ApiError(400, "任务状态无效")
        if status != "cancelled" and any(known[i]["status"] != "completed" for i in prev["dependencies"]):
            if status not in ("blocked", "pending"):
                raise ApiError(409, "前置任务尚未完成")
            status = "blocked"
        elif status == "blocked":
            raise ApiError(400, "依赖已就绪")
        if prev["status"] == "completed" and status != "completed" and any(
                tid in t["dependencies"] and t["status"] in ("completed", "running") for t in known.values()):
            raise ApiError(409, "请先处理正在运行或已完成的后继任务")
        summary = text(data.get("summary", prev["summary"]), blank=True)
        artifacts = data.get("artifacts", prev["artifacts"])
        if not isinstance(artifacts, list) or len(artifacts) > 100:
            raise ApiError(400, "产物应为文本列表")
        artifacts = [text(a, 512) for a in artifacts]
        changed = (owner, status, summary, artifacts)
        if changed == tuple(prev[k] for k in ("owner","status","summary","artifacts")):
            return tid
        db.execute("UPDATE group_tasks SET owner=?,status=?,summary=?,artifacts=? WHERE id=? AND room_id=?",
                   (owner, status, summary, json.dumps(artifacts, ensure_ascii=False), tid, rid))
        kind = "task_completed" if status == "completed" and prev["status"] != status else "task_updated"
    tagged(db, rid, "progress", actor or "user", f"T{tid} {title} · {owner or '待分配'} · {status}", event_type=kind)
    for task in known.values():
        if tid not in task["dependencies"] or task["status"] not in ("pending","blocked"):
            continue
        ready = status == "completed" and all(known[i]["status"] == "completed" for i in task["dependencies"] if i != tid)
        next_status = "pending" if ready else "blocked"
        if next_status != task["status"]:
            db.execute("UPDATE group_tasks SET status=? WHERE id=?", (next_status, task["id"]))
            tagged(db, rid, "progress", "system", f"T{task['id']} {task['title']} · {next_status}",
                   event_type="task_ready" if ready else "task_updated")
    return tid


def configure(service, db, room, data):
    rid = room["id"]
    action = data.get("action")
    if action == "liaison":
        fields(data, ("action", "seat"))
        chosen = seat(db, rid, data.get("seat"), optional=True)
        db.execute("UPDATE rooms SET liaison_id=?,liaison_edit_seat=NULL WHERE id=?", (chosen or None, rid))
    elif action == "liaison_edit":
        from backend.framework import seats
        fields(data, ("action", "enabled", "seat"))
        if type(data.get("enabled")) is not bool:
            raise ApiError(400, "请指定是否允许对接人直接改代码")
        chosen = seat(db, rid, data.get("seat"))
        if chosen != liaison(room, seats(db, rid)):
            raise ApiError(409, "对接人已变更，请刷新后重试")
        db.execute("UPDATE rooms SET liaison_edit_seat=? WHERE id=?", (chosen if data["enabled"] else None, rid))
    elif action == "settings":
        fields(data, ("action", "enabled", "coordinator"))
        if type(data.get("enabled")) is not bool:
            raise ApiError(400, "请指定协作开关")
        chosen = seat(db, rid, data.get("coordinator", ""), optional=True)
        db.execute("INSERT OR REPLACE INTO coordination_settings VALUES(?,?,?)", (rid, data["enabled"], chosen))
    elif action == "cancel_request":
        fields(data, ("action", "id"))
        req = db.execute("SELECT * FROM peer_requests WHERE room_id=? AND id=? AND status='pending'",
                         (rid, data["id"])).fetchone() if type(data.get("id")) is int else None
        if not req:
            raise ApiError(409, "该请求已结束或不存在")
        task = db.execute("SELECT * FROM runs WHERE id=? AND status IN ('running','queued')", (req["run_id"],)).fetchone()
        if task:
            service.framework.cancel(db, dict(task))
        db.execute("UPDATE peer_requests SET status='cancelled' WHERE id=?", (req["id"],))
    elif action in ("create_task", "update_task"):
        change_task(db, room, data)
    else:
        raise ApiError(400, "未知协作操作")


def send_message(db, rid, sender, target, message):
    from backend.framework import tagged
    seq = tagged(db, rid, "command", sender, message, event_type="agent_request",
                 visibility="directed", targets=[target])
    db.execute("INSERT INTO peer_inbox(id,room_id,target) VALUES(?,?,?)", (seq, rid, target))
    return seq


def request(db, room, sender, target, message, *, origin=None, wait=False, review=False, assignment=False):
    from backend.framework import enqueue, tagged
    rid = room["id"]
    seat(db, rid, target)
    if sender == target:
        raise ApiError(409, "不能向自己派发请求")
    text(message, 8000)
    if wait:
        if db.execute("SELECT 1 FROM runs WHERE room_id=? AND participant_id=? "
                      "AND status IN ('queued','running','stopping','waiting_user')", (rid, target)).fetchone():
            raise ApiError(409, "对方已有任务，请使用异步请求，避免互相等待")
        if db.execute("SELECT count(*) FROM peer_requests WHERE status='pending' AND waiting=1").fetchone()[0] >= 6:
            raise ApiError(409, "等待答复的席位较多，请改为异步请求")
    prefix = "请审查并说明依据" if review else "请执行调查并提交结果与依据" if assignment else "请答复"
    seq = tagged(db, rid, "command", sender, f"@{target} {prefix} · {message}", event_type="agent_request",
                 targets=[target], visibility="directed")
    task = enqueue(db, rid, target, "direct", seq, seq, params={"_peer":seq}, visibility="directed")
    db.execute("INSERT INTO peer_requests(id,room_id,sender,target,text,run_id,origin,waiting) VALUES(?,?,?,?,?,?,?,?)",
               (seq, rid, sender, target, message, task, origin, wait))
    return seq


def settle(db, task_id, answer=None):
    row = db.execute("SELECT id FROM peer_requests WHERE run_id=? AND status='pending'", (task_id,)).fetchone()
    if not row:
        return
    db.execute("UPDATE peer_requests SET status=?,answer=? WHERE id=?",
               ("answered" if answer else "cancelled", answer or "", row["id"]))
    if answer:
        db.execute("UPDATE events SET event_type='agent_reply' WHERE run_id=? AND kind='message'", (task_id,))
        db.execute("INSERT OR IGNORE INTO peer_inbox(id,room_id,target) SELECT e.id,p.room_id,p.sender FROM events e "
                   "JOIN peer_requests p ON p.run_id=e.run_id WHERE e.run_id=? AND e.kind='message' AND p.waiting=0 "
                   "AND p.sender!='system'", (task_id,))


def instructions(db, room, run, *, service=None):
    if run["visibility"] == "private":
        return ""
    rid = room["id"]
    enabled, _ = settings(db, rid)
    params = json.loads(run["params"])
    if params.get("_liaison"):
        from backend import liaison_dispatch
        return liaison_dispatch.instructions(service, db, service.find(db, rid), run, run["source_id"])
    if params.get("_peer"):
        return "\n公开协作请求。直接回答所问，附证据位置和未核实项。禁止改动文件、转派或推进工作流。正文将自动回传。"
    if not enabled:
        return ""
    pid = run["participant_id"] or run["actor"]
    lines = ["本群已开启公开协作。可选用末行 [[COORDINATE {\"action\":\"list_tasks\"}]] 取得回执后继续。",
             "可用 list_tasks、get_proposal、create_task(title,owner,dependencies)、update_task(id,status,summary,artifacts)、"
             "send_message(target,text) 留言、ask_agent(target,text,wait) 提问、request_review(target,text) 请求复核。"
             "交接时写明证据位置、待解决的问题，普通 @ 不触发派发。仅受阻时用 wait=true 等答复，否则继续本职。"
             "不可传递私聊或资料内容。"]
    lines.append("调度席位 @" + default_seat(db, room) + "，本群席位 " + "、".join(members(db, rid)))
    own = [t for t in tasks(db, rid) if t["status"] not in ("completed","cancelled") and
           (not t["owner"] or t["owner"] == pid or run.get("review_can_finish") or pid == default_seat(db, room))]
    if own:
        lines.append("当前协作任务\n" + json.dumps(own, ensure_ascii=False))
    return "\n" + "\n".join(lines)


def receipt(service, run, match, cancel, notify):
    try:
        result = exchange(service, run, match[1], cancel)
    except (ApiError, ValueError) as exc:
        result = {"error": str(exc)}
    if isinstance(result, dict) and "error" in result:
        notify("tool", "协作请求未执行 · " + result["error"])
    elif not isinstance(result, dict) or "question_id" not in result:
        notify("tool", "群内协作请求")
    return json.dumps(result, ensure_ascii=False)


def exchange(service, run, raw, cancel):
    from backend import liaison_dispatch
    rid, sender = run["room_id"], run["participant_id"] or run["actor"]
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ApiError(400, "协作请求格式错误")
    action = data.get("action")
    with service.tx() as db:
        params = json.loads(run["params"])
        if (run["visibility"] == "private" or params.get("_peer") or cancel.is_set()
                or not db.execute("SELECT 1 FROM runs WHERE id=? AND room_id=? AND status='running'",
                                                   (run["id"],rid)).fetchone()):
            raise ApiError(403, "本次请求不允许主动协作")
        room = service.find(db, rid)
        if params.get("_liaison") or "question_id" in data:
            return liaison_dispatch.exchange(service, db, room, run, data)
        if not settings(db, rid)[0]:
            raise ApiError(403, "本次请求不允许主动协作")
        if action == "list_tasks":
            return tasks(db, rid)
        if action == "get_proposal":
            from backend.plan_history import history
            plan = history(db, room)["plans"]
            return history(db, room, plan[0]["id"]) if plan else {"plan": None}
        if action in ("create_task","update_task"):
            if action == "update_task" and sender != default_seat(db, room):
                prior = db.execute("SELECT owner FROM group_tasks WHERE room_id=? AND id=?", (rid, data["id"])).fetchone() \
                    if type(data.get("id")) is int else None
                if not prior or prior["owner"] != sender or data.get("owner", sender) != sender:
                    raise ApiError(403, "仅可更新自己负责的任务")
            return {"id":change_task(db, room, data, sender)}
        if action not in ("send_message","dispatch_message","ask_agent","request_review"):
            raise ApiError(400, "未支持的协作操作")
        fields(data, ("action","target","text","wait"))
        target = seat(db, rid, data.get("target") or default_seat(db, room))
        message = text(data.get("text"))
        if target == sender:
            raise ApiError(409, "请选择其他席位")
        if action in ("send_message","dispatch_message"):
            return {"id":send_message(db, rid, sender, target, message), "delivery":"pending"}
        wait = data.get("wait", False)
        if type(wait) is not bool:
            raise ApiError(400, "wait 必须为布尔值")
        seq = request(db, room, sender, target, message, origin=run["id"], wait=wait, review=action=="request_review")
        if not wait:
            return {"id":seq, "status":"pending"}
    with service.condition:
        while not service.stop.is_set() and not cancel.is_set():
            req = service.db.execute("SELECT status,answer FROM peer_requests WHERE id=?", (seq,)).fetchone()
            if not req or req["status"] != "pending":
                return dict(req) if req else {"status":"cancelled"}
            service.condition.wait(timeout=0.5)
    raise InterruptedError("已停止等待协作答复")


def inbox(db, run):
    params = json.loads(run["params"])
    if run["visibility"] == "private" or params.get("_peer") or params.get("_liaison"):
        return ""
    pid, rid = run["participant_id"] or run["actor"], run["room_id"]
    pending = db.execute(
        "SELECT i.id,e.actor,e.text FROM peer_inbox i JOIN events e ON e.id=i.id "
        "WHERE i.room_id=? AND i.target=? AND e.visibility!='private' AND (i.recipient IS NULL OR "
        "EXISTS(SELECT 1 FROM runs r WHERE r.id=i.recipient AND r.status IN ('failed','interrupted','skipped'))) "
        "ORDER BY i.id", (rid, pid)).fetchall()
    if not pending:
        return ""
    db.executemany("UPDATE peer_inbox SET recipient=? WHERE id=?", [(run["id"], e["id"]) for e in pending])
    return "\n本席位新增公开协作消息\n" + "\n".join(
        f"#{r['id']} @{r['actor']} {r['text']}" for r in pending)


def trigger_action(service, db, rid, action, event):
    from backend.framework import availability_error, tagged
    room = service.find(db, rid)
    kind = action["type"]
    target = action.get("target") or ""
    prompt = action.get("prompt") or ""
    source = str(event.get("text") or "")[:2000]
    if kind in ("retry", "takeover"):
        task = db.execute("SELECT * FROM runs WHERE room_id=? AND id=? AND status='failed' AND visibility!='private'",
                          (rid, event.get("run_id"))).fetchone()
        reason = task and availability_error(task["error"] or "")
        if (not task or reason not in ("quota","unavailable") or task["disposition"] or task["exit_guard"]
                or task["review_action_required"] or task["id"] <= (room["pause_through"] or 0)
                or db.execute("SELECT 1 FROM runs WHERE retry_of=?", (task["id"],)).fetchone()):
            raise ApiError(409, "只可接续未处理的额度或服务故障")
        if kind == "takeover":
            if task["workflow_entry_id"]:
                accepted = service.workflows.takeover(db, task, reason, target or None)
            else:
                accepted = not target and service.framework.takeover(db, task["id"], reason)
            if not accepted:
                raise ApiError(409, "没有满足当前群候补设置及交接条件的可用席位")
        else:
            if task["workflow_entry_id"]:
                entry, flow, _, _ = service.workflows.context(db, task["workflow_entry_id"])
                if (flow["status"] != "waiting_human" or task["error"] not in (entry["error"] or "") or
                        db.execute("SELECT 1 FROM workflow_calls WHERE task_id=? AND status IN ('started','denied')",
                                   (task["id"],)).fetchone()):
                    raise ApiError(409, "当前块已变化或仍待核对")
            service.framework.member_action(db, room, task["participant_id"] or task["actor"], "retry", {"run_id":task["id"]})
        return "已处理派发 #" + str(task["id"])
    if room["phase"] in ("paused","stopping","handoff"):
        raise ApiError(409, "任务暂停或正在交接")
    if kind == "pause":
        service.framework.pause_all(db, room)
        return "已申请暂停"
    if kind == "assign_task":
        match = re.match(r"T(\d+)\b", prompt)
        tid = event.get("task_id") or (int(match[1]) if match else None)
        change_task(db, room, dict(action="update_task", id=tid, owner=seat(db, rid, target)))
        return f"已指派 T{tid}"
    if kind == "create_task":
        tid = change_task(db, room, dict(action="create_task", title=(prompt or source or event["type"])[:500], owner=target))
        return f"已创建 T{tid}"
    target = seat(db, rid, target or default_seat(db, room))
    message = "\n".join(filter(None, (prompt, "事件 " + event["type"], source)))
    if kind == "dispatch_message":
        # The ordinary supplement channel already carries the body and attachment permissions.
        if event["type"] == "implementation_supplement":
            message = f"实现期间收到全群补充，请核对原发言 #{event['message_id']}。" + prompt
        seq = tagged(db, rid, "command", "system", message, event_type="agent_request", targets=[target], visibility="directed")
        db.execute("INSERT INTO peer_inbox(id,room_id,target) VALUES(?,?,?)", (seq, rid, target))
        return f"消息 #{seq} 已排入 @{target} 的下一次请求"
    if kind in ("invoke_agent","request_review"):
        seq = request(db, room, "system", target, message, review=kind=="request_review")
        return f"已请求 @{target} 答复 #{seq}"
    raise ApiError(400, "未支持的触发动作")
