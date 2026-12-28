"""Capture edges atomically for built-in observations and opt-in user actions."""
import hashlib
import json
import logging
import re
import stat
import time
from datetime import datetime
from pathlib import PureWindowsPath

from backend import coordination, trigger_presets
from backend.agents.drivers import workflow_tool_status
from backend.framework import availability_error, tagged
from backend.paths import project_file, resolved_folder
from backend.workbench import ApiError, fields, label

# Labels are shared with the editor. A family without subscribers never queues work.
GROUPS = {
    "message": {
        "user_message": "收到用户消息", "mention": "用户点名", "supplement": "新增补充",
        "implementation_supplement": "实现中收到全群补充",
        "reply": "成员发言", "agent_question": "成员提问", "question_answer": "用户答复",
        "task_created": "任务创建", "task_completed": "任务完成", "task_updated": "任务更新",
        "task_ready": "依赖就绪", "task_blocked": "任务等待依赖", "task_unowned": "任务待分配",
        "agent_request": "成员发起协作", "agent_reply": "协作答复",
        "contract_frozen": "方案定稿", "proposal_addendum": "定稿附言", "attachment": "消息带附件",
        "native_approval": "等待原生确认", "native_approval_answer": "原生确认答复",
        "tool_failed": "工具失败或拒绝", "tool_finished": "工具返回", "tool_repeated": "同一工具连续失败",
        "member_takeover": "候补已接手", "merge_conflict": "合并冲突",
        "undelivered_supplements": "仍有补充待送达", "supplement_delivered": "补充已加入请求",
        "round_started": "新讨论轮次", "discussion_repeated": "连续重复修订",
        "user_reject": "用户驳回方案", "stage_advance": "手动推进阶段", "workflow_followup": "接续工作流",
        "question_deferred": "问题留待决定", "review_decision": "用户处理审查结果",
    },
    "run": {
        "queued": "成员排队", "dispatched": "派发执行", "invoked": "开始模型请求",
        "succeeded": "成员执行完成", "failed": "成员执行失败", "interrupted": "成员执行中断",
        "quota": "额度耗尽", "limited": "请求限流", "auth": "登录失效", "busy": "会话被占用",
        "network": "网络或服务异常", "refused": "权限或安全拒绝", "local_access": "本地访问受限", "malformed": "回复格式或内容异常",
        "context": "上下文过长", "no_receipt": "缺少结束回执", "review_passed": "基础审查通过",
        "review_rejected": "基础审查打回", "no_change": "写入没有变化",
        "agent_recovered": "故障后再次执行成功", "fallback_exhausted": "候补失败且无人接替",
    },
    "entry": {"node_entered": "进入步骤", "node_completed": "步骤完成", "review_approved": "审查通过",
              "stage_passed": "阶段通过",
              "review_changes": "审查打回", "rework_repeated": "连续返工", "consensus": "讨论达成共识",
              "round_limit": "达到讨论上限", "parallel_join": "并行合并完成", "human_gate": "人工确认门已处理"},
    "flow": {"workflow_started": "工作流启动", "workflow_resumed": "工作流继续",
             "workflow_waiting": "工作流暂停或等待", "workflow_completed": "工作流完成",
             "workflow_cancelled": "工作流已取消"},
    "phase": {"phase_changed": "群聊阶段变更", "room_done": "群聊进入完成状态"},
    "member": {"role_changed": "全局角色卡变化", "seat_changed": "席位配置变化",
               "context_changed": "原生会话切换"},
    "library": {"library_added": "项目资料已公开"},
    "clock": {"interval": "循环计时", "daily": "每日定时", "deadline": "指定时刻",
              "elapsed": "本次执行时长", "no_output": "尚无首条输出", "stalled": "执行无进展",
              "waiting": "等待人工过久", "file_changed": "项目文件变化", "review_stale": "审查期间文件变化"},
    "external": {"external": "外部信号"},
}
EVENTS = {key: value for group in GROUPS.values() for key, value in group.items()}
ACTIONS = {"notify_user": "提醒我", "record_only": "仅记录", "dispatch_message": "发送补充",
           "invoke_agent": "请成员回应", "request_review": "请求审查", "create_task": "创建任务",
           "assign_task": "分派任务", "pause": "暂停", "retry": "重试", "takeover": "候补接替"}
FILTERS = {"actor": "席位", "text": "摘要", "node": "步骤 ID", "status": "状态", "role": "分工",
           "outcome": "出口", "name": "名称", "task_id": "任务编号", "run_id": "派发编号", "seconds": "秒数"}
OPS = {"eq": "等于", "ne": "不等于", "contains": "含有", "gte": "至少", "lte": "至多"}
TIMED = {"interval", "elapsed", "no_output", "stalled", "waiting"}
WATCH = {"file_changed", "review_stale"}
SCOPE = "(room_id=? OR (room_id IS NULL AND (project_id IS NULL OR project_id=?)))"

SCHEMA = """
CREATE TABLE IF NOT EXISTS trigger_rules(
 id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
 project_id TEXT REFERENCES projects(id) ON DELETE CASCADE, enabled INTEGER NOT NULL, family TEXT NOT NULL,
 config TEXT NOT NULL, after_id INTEGER NOT NULL, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS trigger_enabled ON trigger_rules(enabled,family);
CREATE TABLE IF NOT EXISTS trigger_queue(
 id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
 family TEXT NOT NULL, item TEXT, status TEXT, node TEXT);
CREATE TABLE IF NOT EXISTS trigger_state(
 rule_id INTEGER REFERENCES trigger_rules(id) ON DELETE CASCADE, room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
 last REAL, stamp TEXT, PRIMARY KEY(rule_id,room_id));
CREATE TABLE IF NOT EXISTS trigger_log(
 id INTEGER PRIMARY KEY, rule_id INTEGER, room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
 event TEXT, name TEXT, source TEXT, status TEXT, detail TEXT, created REAL);
CREATE INDEX IF NOT EXISTS trigger_by_room ON trigger_log(room_id,id);
CREATE TABLE IF NOT EXISTS trigger_external(
 room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE, request_id TEXT, digest TEXT, id INTEGER,
 PRIMARY KEY(room_id,request_id));
CREATE TABLE IF NOT EXISTS trigger_runs(run_id INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS trigger_sources(event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE);
"""


def install(db):
    db.executescript(SCHEMA + trigger_presets.SCHEMA)
    # Existing queued work belongs only to previously subscribed user rules.
    if "preset" not in {r[1] for r in db.execute("PRAGMA table_info(trigger_queue)")}:
        db.execute("ALTER TABLE trigger_queue ADD COLUMN preset TEXT")
    # A later retry or a child dispatched from an automated reply stays in that chain.
    db.execute("""CREATE TEMP TRIGGER capture_child AFTER INSERT ON runs
        WHEN NEW.retry_of IN (SELECT run_id FROM trigger_runs)
          OR NEW.source_id IN (SELECT event_id FROM trigger_sources)
          OR (SELECT run_id FROM events WHERE id=NEW.source_id) IN (SELECT run_id FROM trigger_runs)
        BEGIN INSERT OR IGNORE INTO trigger_runs VALUES(NEW.id); END""")
    db.execute("""CREATE TEMP TRIGGER capture_peer_child AFTER INSERT ON peer_requests
        WHEN NEW.origin IN (SELECT run_id FROM trigger_runs)
        BEGIN INSERT OR IGNORE INTO trigger_runs VALUES(NEW.run_id);
        INSERT OR IGNORE INTO trigger_sources VALUES(NEW.id); END""")
    db.execute("""CREATE TEMP TRIGGER capture_role AFTER UPDATE OF role_prompt ON agents
        WHEN OLD.role_prompt IS NOT NEW.role_prompt AND EXISTS(
          SELECT 1 FROM trigger_rules WHERE enabled=1 AND family='member')
        BEGIN INSERT INTO trigger_queue(room_id,family,item,status)
        SELECT room_id,'member',id,'role_changed' FROM chat_participants WHERE agent_id=NEW.id AND NOT removed; END""")
    db.execute("""CREATE TEMP TRIGGER capture_context AFTER UPDATE OF native ON session_routes
        WHEN OLD.native IS NOT NULL AND NEW.native IS NOT OLD.native AND EXISTS(
          SELECT 1 FROM trigger_rules WHERE enabled=1 AND family='member')
        BEGIN INSERT INTO trigger_queue(room_id,family,item,status)
        SELECT room_id,'member',actor,'context_changed' FROM chats
        WHERE id=NEW.binding_id AND actor NOT LIKE 'private:%'; END""")
    # TEMP keeps these hooks local to this process. The queue itself survives a restart.
    node = "(SELECT e.node_id FROM workflow_runs w JOIN workflow_entries e ON e.id=w.current_entry_id " \
           "WHERE w.room_id=NEW.room_id AND w.status IN ('running','waiting_human','stopping'))"
    for name, family, table, when, rid, item, status, nid in [
        ("message", "message", "INSERT ON events", "NEW.visibility!='private' AND NEW.kind NOT IN ('delta','reasoning_delta','whisper','review_read') "
         "AND COALESCE(NEW.run_id,-1) NOT IN (SELECT run_id FROM trigger_runs)", "NEW.room_id", "NEW.id", "NULL", node),
        ("queue", "run", "INSERT ON runs", "NEW.visibility!='private' AND NEW.status='queued'", "NEW.room_id",
         "NEW.id", "NEW.status", node),
        ("run", "run", "UPDATE OF status ON runs", "NEW.visibility!='private' AND OLD.status!=NEW.status "
         "AND NEW.id NOT IN (SELECT run_id FROM trigger_runs)", "NEW.room_id", "NEW.id", "NEW.status", node),
        ("invoke", "run", "UPDATE OF invoked_ms ON runs", "NEW.visibility!='private' AND OLD.invoked_ms IS NULL "
         "AND NEW.invoked_ms IS NOT NULL AND NEW.id NOT IN (SELECT run_id FROM trigger_runs)",
         "NEW.room_id", "NEW.id", "'invoked'", node),
        ("enter", "entry", "INSERT ON workflow_entries", "1", "(SELECT room_id FROM workflow_runs WHERE id=NEW.workflow_run_id)",
         "NEW.id", "'entered'", "NEW.node_id"),
        ("exit", "entry", "UPDATE OF status ON workflow_entries", "NEW.status='completed' AND OLD.status!=NEW.status",
         "(SELECT room_id FROM workflow_runs WHERE id=NEW.workflow_run_id)", "NEW.id", "NEW.outcome", "NEW.node_id"),
        ("start", "flow", "INSERT ON workflow_runs", "1", "NEW.room_id", "NEW.id", "'started'", "NULL"),
        ("flow", "flow", "UPDATE OF status ON workflow_runs", "NEW.status!=OLD.status", "NEW.room_id", "NEW.id",
         "NEW.status", "(SELECT node_id FROM workflow_entries WHERE id=NEW.current_entry_id)"),
        ("phase", "phase", "UPDATE OF phase ON rooms", "NEW.phase!=OLD.phase", "NEW.id", "NEW.id", "NEW.phase", "NULL"),
        ("seat", "member", "UPDATE ON chat_participants",
         "OLD.agent_id!=NEW.agent_id OR OLD.role_in_chat IS NOT NEW.role_in_chat OR OLD.overrides IS NOT NEW.overrides "
         "OR OLD.in_discussion!=NEW.in_discussion OR OLD.removed!=NEW.removed", "NEW.room_id", "NEW.id", "'seat_changed'", node),
    ]:
        preset = trigger_presets.CAPTURE.get(name, "NULL")
        db.execute(f"""CREATE TEMP TRIGGER capture_{name} AFTER {table}
            WHEN ({when}) AND (({preset}) IS NOT NULL OR EXISTS(
                SELECT 1 FROM trigger_rules WHERE enabled=1 AND family='{family}'))
            BEGIN INSERT INTO trigger_queue(room_id,family,item,status,node,preset)
            VALUES({rid},'{family}',{item},{status},{nid},{preset}); END""")
    for op, when in (("INSERT", "NEW.published=1"), ("UPDATE", "NEW.published=1 AND OLD.published=0")):
        db.execute(f"""CREATE TEMP TRIGGER capture_library_{op} AFTER {op} ON attachments
            WHEN {when} AND EXISTS(SELECT 1 FROM trigger_rules WHERE enabled=1 AND family='library')
            BEGIN INSERT INTO trigger_queue(room_id,family,item)
            SELECT id,'library',NEW.id FROM rooms WHERE project_id=NEW.project_id; END""")


def validate(data):
    fields(data, ("name","enabled","event","scope","node","action","conditions","cooldown","seconds","path","at"))
    event, action = data.get("event"), data.get("action")
    if not isinstance(event, str) or event not in EVENTS or not isinstance(action, dict):
        raise ApiError(400, "请选择触发条件和动作")
    fields(action, ("type","target","prompt"))
    if not isinstance(action.get("type"), str) or action["type"] not in ACTIONS:
        raise ApiError(400, "未知触发动作")
    for key, size in (("prompt", 2000), ("target", 80)):
        if not isinstance(action.get(key, ""), str) or len(action.get(key, "")) > size:
            raise ApiError(400, "请检查动作内容或席位")
    if action["type"] == "assign_task":
        if not action.get("target", "").strip():
            raise ApiError(400, "分派任务需要选择负责人")
        if not event.startswith("task_") and not re.match(r"T\d+\b", action.get("prompt", "")):
            raise ApiError(400, "请在说明开头指定任务编号，如 T12")
    scope = data.get("scope", "room")
    if scope not in ("all", "project", "room", "node") or type(data.get("enabled", True)) is not bool:
        raise ApiError(400, "请检查范围或启用状态")
    if scope == "node":
        data["node"] = label(data.get("node"), "步骤 ID")
    for key in ["cooldown"] + (["seconds"] if event in TIMED else []):
        value = data.get(key, 0)
        if type(value) is not int or not int(key == "seconds") <= value <= 31_536_000:
            raise ApiError(400, "请输入有效的秒数")
    if event in WATCH:
        path = data.get("path", "")
        if (not isinstance(path, str) or len(path) > 512 or not PureWindowsPath(path).parts
                or PureWindowsPath(path).anchor or ":" in path or "\0" in path
                or any(p.casefold() in ("..", ".git") for p in PureWindowsPath(path).parts)):
            raise ApiError(400, "请填写项目内文件的相对路径")
    if event in ("daily", "deadline"):
        try:
            pattern = "%H:%M" if event == "daily" else "%Y-%m-%dT%H:%M"
            dt = datetime.strptime(data.get("at"), pattern)
            data["at"] = dt.strftime(pattern)
            if event == "deadline":
                dt.timestamp()
        except (TypeError, ValueError, OSError, OverflowError):
            raise ApiError(400, "请填写有效的本机时间") from None
    conditions = data.get("conditions", {"all": []})
    if not isinstance(conditions, dict) or list(conditions) not in (["all"], ["any"]):
        raise ApiError(400, "附加条件须选全部或任一")
    rows = next(iter(conditions.values()))
    if not isinstance(rows, list) or len(rows) > 12:
        raise ApiError(400, "最多支持 12 个条件")
    for c in rows:
        if (not isinstance(c, dict) or c.get("field") not in tuple(FILTERS) or c.get("op") not in tuple(OPS)
                or not isinstance(c.get("value"), str) or not 0 < len(c["value"]) <= 256
                or c["op"] in ("gte","lte") and not c["value"].isdecimal()):
            raise ApiError(400, "请检查附加条件的字段、比较和取值")
    return dict(data, name=label(data.get("name", EVENTS[event]), "规则名"), scope=scope,
                enabled=data.get("enabled", True), cooldown=data.get("cooldown", 0))


def latest(db):
    return db.execute("SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name='trigger_queue'),0)").fetchone()[0]


def route(service, method, rid, path, rule_id, data):
    with service.tx() as db:
        room = service.find(db, rid)
        pid = room["project_id"]
        if path == "triggers/presets" and method == "PATCH":
            return trigger_presets.toggle(db, rid, rule_id, data, latest(db))
        if path == "signals" and not rule_id and method == "POST":
            fields(data, ("request_id","name","text"))
            key, text = label(data.get("request_id"), "请求 ID"), data.get("text")
            name = label(data.get("name", "external"), "信号名称")
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000:
                raise ApiError(400, "信号正文应在 1 到 4000 字之间")
            digest = hashlib.sha256(json.dumps([name,text]).encode()).hexdigest()
            previous = db.execute("SELECT * FROM trigger_external WHERE room_id=? AND request_id=?", (rid,key)).fetchone()
            if previous:
                if previous["digest"] != digest:
                    raise ApiError(409, "同一请求 ID 已用于其他信号")
                return 200, {"id": previous["id"]}
            seq = db.execute("INSERT INTO trigger_queue(room_id,family,preset,item,status,node) SELECT ?, 'external', 'external', ?, ?, "
                             "(SELECT e.node_id FROM workflow_runs w JOIN workflow_entries e ON e.id=w.current_entry_id "
                             "WHERE w.room_id=? AND w.status='running')", (rid,text,name,rid)).lastrowid
            db.execute("INSERT INTO trigger_external VALUES(?,?,?,?)", (rid,key,digest,seq))
            return 201, {"id": seq}
        if path != "triggers":
            raise ApiError(404, "找不到触发操作")
        if not rule_id and method == "GET":
            rules = [dict(json.loads(r["config"]),id=r["id"]) for r in db.execute(
                f"SELECT * FROM trigger_rules WHERE {SCOPE} ORDER BY id DESC", (rid,pid))]
            log = [dict(r) for r in db.execute("SELECT * FROM trigger_log WHERE room_id=? ORDER BY id DESC LIMIT 80", (rid,))]
            nodes = db.execute("SELECT json_extract(snapshot,'$.graph.nodes') FROM workflow_runs WHERE room_id=? "
                               "ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
            draft = db.execute("SELECT json_extract(graph,'$.nodes') FROM workflow_drafts WHERE room_id=?", (rid,)).fetchone()
            names = {n["id"]:n.get("name") or n["id"] for row in (draft,nodes) if row and row[0]
                     for n in json.loads(row[0]) if n.get("kind") not in ("start","end")}
            seats = [r[0] for r in db.execute("SELECT id FROM chat_participants WHERE room_id=? AND NOT removed", (rid,))]
            return 200, dict(rules=rules, log=log, events=EVENTS, groups={k:list(v) for k,v in GROUPS.items()},
                             actions=ACTIONS, filters=FILTERS, operators=OPS, nodes=names, seats=seats,
                             **trigger_presets.panel(db, room, seats))
        existing = None
        if rule_id:
            existing = db.execute(f"SELECT * FROM trigger_rules WHERE id=? AND {SCOPE}", (rule_id,rid,pid)).fetchone()
            if not existing:
                raise ApiError(404, "规则不存在")
            if method == "DELETE":
                db.execute("DELETE FROM trigger_rules WHERE id=?", (rule_id,))
                return 200, {"ok": True}
        if method != ("PATCH" if rule_id else "POST"):
            raise ApiError(404, "不支持此触发操作")
        config = validate({**(json.loads(existing["config"]) if existing else {}), **data})
        family = next(group for group, names in GROUPS.items() if config["event"] in names)
        values = (rid if config["scope"] in ("room", "node") else None, pid if config["scope"] == "project" else None,
                  config["enabled"], family, json.dumps(config), latest(db), time.time())
        if existing:
            db.execute("UPDATE trigger_rules SET room_id=?,project_id=?,enabled=?,family=?,config=?,after_id=?,created=? "
                       "WHERE id=?", (*values, rule_id))
            db.execute("DELETE FROM trigger_state WHERE rule_id=?", (rule_id,))
            key = existing["id"]
        else:
            key = db.execute("INSERT INTO trigger_rules(room_id,project_id,enabled,family,config,after_id,created)"
                             " VALUES(?,?,?,?,?,?,?)", values).lastrowid
        if config["enabled"] and config["event"] in WATCH:
            rule = db.execute("SELECT * FROM trigger_rules WHERE id=?", (key,)).fetchone()
            for destination in destinations(db, rule):
                clock(service, db, destination, rule, config, time.time())
        return (200 if existing else 201), dict(config, id=key)


def fault(text):
    if re.search(r"项目快照无法读取|\[(?:Errno 13|WinError (?:5|32|33))\]", text or "", re.I):
        return "local_access"
    availability = availability_error(text)
    if availability == "quota":
        return "limited" if re.search(r"\b429\b|rate.?limit|限流",text,re.I) else "quota"
    if availability == "authentication":
        return "auth"
    if availability == "unavailable":
        return "network"
    for event, pattern in (
        ("refused", r"denied|permission|security|safety|policy|blocked|权限|安全限制|拒绝"), ("auth", r"\b40[13]\b|登录|认证"),
        ("quota", r"quota|额度|余额"), ("limited", r"\b429\b|rate.?limit|限流"),
        ("busy", r"active writer|会话.*占用"), ("context", r"context.*(length|limit)|上下文过长"),
        ("network", r"network|timeout|\b50[234]\b|超时|网络|连接|服务不可用"),
        ("malformed", r"empty|格式|空答|缺少发言|json"), ("no_receipt", r"缺少.*回执|待核对调用"),
    ):
        if re.search(pattern, text, re.I):
            return event


def tool_events(db, row, event):
    receipt = json.loads(row["tool_receipt"])
    status = workflow_tool_status(receipt.get("status"))
    if status not in ("completed","failed","denied"):
        return set()
    event.update(name=receipt.get("name"), status=status)
    kinds = {"tool_finished"}
    if status != "completed":
        kinds.add("tool_failed")
    # Some native calls are also mirrored into workflow_calls. Only count the first
    # terminal receipt until that call ID starts again.
    previous = db.execute("SELECT tool_receipt FROM events WHERE run_id=? AND id<? AND kind IN ('tool','review_read') "
                          "AND tool_receipt IS NOT NULL ORDER BY id DESC", (row["run_id"],row["id"]))
    call_id = receipt.get("call_id")
    previous_end = False
    for record in previous:
        prior = json.loads(record[0])
        prior_status = workflow_tool_status(prior.get("status"))
        if call_id and prior.get("call_id") == call_id:
            if prior_status in ("completed","failed","denied"):
                return set()
            call_id = None
        if not previous_end and prior_status in ("completed","failed","denied"):
            previous_end = True
            if (status != "completed" and prior_status != "completed" and
                    prior.get("name") == event["name"]):
                kinds.add("tool_repeated")
        if not call_id and (previous_end or status == "completed"):
            break
    return kinds


def describe(db, q):
    family, rid, item, status = q["family"], q["room_id"], q["item"], q["status"]
    event = dict(id=q["id"], node=q["node"] or "", status=status or "", text="", actor="", role="", run_id=None)
    kinds = set()
    if family == "message":
        row = db.execute("SELECT * FROM events WHERE room_id=? AND id=? AND visibility!='private'", (rid,item)).fetchone()
        if not row or db.execute("SELECT 1 FROM trigger_sources WHERE event_id=?", (item,)).fetchone():
            return kinds, event
        event.update(actor=row["actor"], run_id=row["run_id"], text=row["text"][:2000], message_id=row["id"])
        key = row["event_type"]
        kinds.add(key)
        if key and key.startswith("native_approval"):
            event["text"] = f"原生确认 #{row['id']}"
        if row["actor"] == "user" and row["kind"] in ("user","command","note"):
            kinds.add("user_message")
            if row["targets"] and row["targets"] != "[]":
                kinds.add("mention")
        if key in ("workflow_seat_note","user_interjection","proposal_addendum"):
            kinds.add("supplement")
        if q["preset"] == "implementation_supplement" and key == "user_interjection" and not row["superseded_by"]:
            kinds.add("implementation_supplement")
        if row["attachments"] and row["attachments"] != "[]":
            kinds.add("attachment")
        if row["kind"] == "message" and key not in ("native_approval","agent_question"):
            kinds.add("reply")
        if key and key.startswith("task_") and (m := re.match(r"T(\d+)\b", row["text"])):
            event["task_id"] = int(m[1])
            event["status"] = row["text"].rsplit(" · ",1)[-1]
            if event["status"] == "blocked":
                kinds.add("task_blocked")
            if event["status"] in ("pending","blocked") and " · 待分配 · " in row["text"]:
                kinds.add("task_unowned")
        if row["kind"] == "tool" and row["tool_receipt"]:
            kinds.update(tool_events(db, row, event))
        if key == "workflow_result" and 'WORKFLOW_RESULT' in row["text"]:
            # Use workflow_tasks and run_messages, independent of unrelated rooms and streamed fragments.
            matches = db.execute("SELECT e.text FROM events e JOIN runs r ON r.id=e.run_id "
                                 "WHERE e.kind='message' AND e.event_type='workflow_result' "
                                 "AND e.visibility!='private' AND r.visibility!='private' AND e.id<=? AND r.actor=? AND "
                                 "r.workflow_entry_id=(SELECT workflow_entry_id FROM runs WHERE id=?) "
                                 "ORDER BY e.id DESC LIMIT 4", (row["id"],row["actor"],row["run_id"])).fetchall()
            votes = [r[0].rsplit("WORKFLOW_RESULT ",1)[-1].strip()[:-2] for r in matches]
            if len(votes) >= 3:
                try:
                    values = [json.loads(v) for v in votes[:3]]
                    if all(v.get("outcome")=="refine" and v.get("proposal") == values[0].get("proposal") for v in values):
                        kinds.add("discussion_repeated")
                        if len(votes) == 4:
                            prior = json.loads(votes[3])
                            event["continued"] = prior.get("outcome")=="refine" and prior.get("proposal")==values[0].get("proposal")
                except (ValueError, AttributeError):
                    pass
    elif family == "run":
        row = db.execute("SELECT * FROM runs WHERE room_id=? AND id=? AND visibility!='private'", (rid,item)).fetchone()
        if not row or db.execute("SELECT 1 FROM trigger_runs WHERE run_id=?", (item,)).fetchone():
            return kinds, event
        event.update(actor=row["participant_id"] or row["actor"], role=row["role"], run_id=row["id"])
        event["text"] = f"@{event['actor']} · {event['role']} · 派发 #{row['id']}"
        kinds.add({"running":"dispatched", "completed":"succeeded", "needs_review":"interrupted"}.get(status, status))
        if status in ("failed","needs_review","interrupted"):
            event["text"] = (row["error"] or "")[:2000]
            kinds.add(fault(event["text"]))
            if row["workflow_entry_id"] and db.execute("SELECT 1 FROM workflow_calls WHERE task_id=? AND status='started'",
                                                      (row["id"],)).fetchone():
                kinds.add("no_receipt")
            params = json.loads(row["params"] or "{}")
            if (status == "failed" and (params.get("_original_seat") or params.get("_attempted")) and
                    not db.execute("SELECT 1 FROM runs WHERE retry_of=?", (row["id"],)).fetchone()):
                kinds.add("fallback_exhausted")
        if "succeeded" in kinds:
            prior = db.execute("SELECT status FROM runs WHERE room_id=? AND id<? AND visibility!='private' AND actor=? "
                               "AND agent_id IS ? AND native_client IS ? ORDER BY id DESC LIMIT 1",
                               (rid,row["id"],row["actor"],row["agent_id"],row["native_client"])).fetchone()
            if prior and prior[0] == "failed":
                kinds.add("agent_recovered")
            if row["role"] == "review" and not row["workflow_entry_id"]:
                kinds.add({"[[APPROVED]]":"review_passed", "[[CHANGES_REQUESTED]]":"review_rejected"}.get(row["marker"]))
            if row["role"] in ("backend","frontend","single","worktree") and db.execute(
                    "SELECT 1 FROM events WHERE room_id=? AND run_id=? AND (file_change_count=0 "
                    "OR event_type='workflow_status' AND text LIKE '本步骤未检测到文件变更%')", (rid,item)).fetchone():
                kinds.add("no_change")
    elif family == "entry":
        event["text"] = f"步骤 {event['node']} · 执行 #{item} · {status}"
        if status == "entered":
            kinds.add("node_entered")
        else:
            kinds.add("node_completed")
            event["outcome"] = status
            entry = db.execute("""SELECT e.*,json_extract(w.snapshot,'$.nodes."' || e.node_id || '".mode') AS mode
                                  FROM workflow_entries e JOIN workflow_runs w ON w.id=e.workflow_run_id
                                  WHERE e.id=?""", (item,)).fetchone()
            if not entry:
                return set(), event
            if entry["event_id"]:
                event["message_id"] = entry["event_id"]
                event["text"] += f" · 参见发言 #{entry['event_id']}"
            delegated = entry["review_receipts"] is not None
            if entry["mode"] == "review_panel" or delegated:
                votes = json.loads(entry["votes"])
                expected = 1 if delegated else len(json.loads(entry["members"]))
                if status=="approved" and votes and len(votes)==expected and all(
                        vote.get("outcome")=="approved" for vote in votes):
                    kinds.add("review_approved")
                if status == "stage_passed":
                    kinds.add("stage_passed")
                if status=="changes_requested":
                    kinds.add("review_changes")
            if entry["mode"] == "human":
                kinds.add("human_gate")
            elif entry["mode"] == "round_robin":
                kinds.add("consensus" if delegated else status)
            if entry["merge_commit"]:
                kinds.add("parallel_join")
            if "review_changes" in kinds:
                last = db.execute("SELECT outcome FROM workflow_entries WHERE workflow_run_id=? AND node_id=? "
                                  "AND id<? ORDER BY id DESC LIMIT 2", (entry["workflow_run_id"],q["node"],item)).fetchall()
                if last and last[0][0] == status:
                    kinds.add("rework_repeated")
                    event["continued"] = len(last)==2 and last[1][0]==status
                    event["review_actor"] = entry["route_actor"] or (votes[-1].get("agent") if votes else None)
    elif family == "flow":
        kinds.add("workflow_" + {"running":"resumed", "waiting_human":"waiting"}.get(status, status))
        event["text"] = f"工作流运行记录 #{item} · {event['node']} · {status}"
    elif family == "phase":
        kinds.add("phase_changed")
        if status == "done":
            kinds.add("room_done")
    elif family == "member":
        kinds.add(status)
        event["actor"] = item
    elif family == "library":
        if db.execute("SELECT 1 FROM attachments WHERE id=? AND published=1", (item,)).fetchone():
            kinds.add("library_added")
            event["text"] = "项目资料更新"
    elif family == "external":
        kinds.add("external")
        event.update(text=item, name=status)
    return kinds, event


def matches(config, event):
    if config["scope"] == "node" and event.get("node") != config["node"]:
        return False

    def check(c):
        if event.get(c["field"]) is None:
            return False
        a, b, op = str(event[c["field"]]), c["value"], c["op"]
        if op in ("gte","lte"):
            return a.isdecimal() and (int(a) >= int(b) if op == "gte" else int(a) <= int(b))
        return b in a if op == "contains" else a == b if op == "eq" else a != b

    for op, rows in config.get("conditions", {}).items():
        if rows and not (all if op == "all" else any)(check(c) for c in rows):
            return False
    return True


def perform(service, db, rid, action, event):
    if action["type"] == "record_only":
        return "已记录"
    if action["type"] == "notify_user":
        message = action.get("prompt") or EVENTS[event["type"]]
        tagged(db, rid, "system", "system", "提醒 · " + message, event_type="trigger_notification")
        return message
    return coordination.trigger_action(service, db, rid, action, event)


def fire(service, db, room, rule, cfg, event, now, dispatched=None):
    rid, key = room["id"], rule["id"]
    if not matches(cfg, event):
        return
    action = cfg["action"]
    recovery = (action["type"] in ("retry","takeover") and event.get("status") == "failed" and
                (event.get("run_id") or 0) > (room["pause_through"] or 0) and
                availability_error(event["text"]) in ("quota","unavailable") and
                not db.execute("SELECT 1 FROM runs WHERE retry_of=?", (event["run_id"],)).fetchone())
    state = db.execute("SELECT last FROM trigger_state WHERE rule_id=? AND room_id=?", (key,rid)).fetchone()
    if state and state[0] and now - state[0] < cfg["cooldown"]:
        status, detail = "cooldown", "冷却中"
    else:
        db.execute("SAVEPOINT trigger_action")
        try:
            # Resolve for this event only. An explicit seat may also be the room's coordinator.
            if (dispatched is not None and not action.get("target")
                    and action["type"] in ("dispatch_message","invoke_agent","request_review")):
                action = dict(action, target=coordination.default_seat(db, room))
            identity = tuple(action.get(k, "") for k in ("type","target","prompt"))
            if dispatched is not None and identity in dispatched:
                status, detail = "skipped", "同一事件已执行此动作"
            elif action["type"] in ("retry","takeover") and not recovery:
                status, detail = "skipped", "仅在限流、额度或网络服务故障时允许恢复"
            elif room["phase"] in ("paused","handoff","stopping") and not recovery and action["type"] not in ("notify_user","record_only"):
                status, detail = "skipped", "当前暂停或正在交接"
            else:
                seq = latest(db)
                run, source = db.execute("SELECT coalesce(max(id),0),(SELECT coalesce(max(id),0) FROM events) FROM runs").fetchone()
                result = perform(service, db, rid, action, dict(event,type=cfg["event"]))
                # An action does not feed another rule, even if its seat replies after commit.
                db.execute("DELETE FROM trigger_queue WHERE id>?", (seq,))
                db.execute("INSERT OR IGNORE INTO trigger_runs SELECT id FROM runs WHERE id>?", (run,))
                db.execute("INSERT OR IGNORE INTO trigger_sources SELECT id FROM events WHERE id>?", (source,))
                if dispatched is not None and action["type"] != "record_only":
                    dispatched.add(identity)
                status, detail = "done", str(result or "已执行")[:300]
        except Exception as exc:
            db.execute("ROLLBACK TO trigger_action")
            status, detail = "error", str(exc)[:300]
        finally:
            db.execute("RELEASE trigger_action")
        if status != "skipped":
            db.execute("INSERT INTO trigger_state(rule_id,room_id,last) VALUES(?,?,?) ON CONFLICT(rule_id,room_id) "
                       "DO UPDATE SET last=excluded.last", (key,rid,now))
    links = (("node","步骤 "), ("actor","@"), ("run_id","派发 #"), ("task_id","T"), ("message_id","发言 #"), ("name",""))
    source = " · ".join(prefix + str(event[k]) for k,prefix in links if event.get(k))
    db.execute("INSERT INTO trigger_log(rule_id,room_id,event,name,source,status,detail,created) VALUES(?,?,?,?,?,?,?,?)",
               (key,rid,cfg["event"],cfg["name"],source,status,detail,now))


def file_stamp(root, service_root, name):
    try:
        s = project_file(root, name, service_root).stat()
        return str((s.st_mtime_ns,s.st_size)) if stat.S_ISREG(s.st_mode) else "absent"
    except (OSError, RuntimeError, ValueError):
        return "absent"


def clock(service, db, room, rule, cfg, now):
    rid, key, kind = room["id"], rule["id"], cfg["event"]
    state = db.execute("SELECT * FROM trigger_state WHERE rule_id=? AND room_id=?", (key,rid)).fetchone()
    old = state["stamp"] if state else None
    flow = db.execute("SELECT w.status,e.node_id,e.id FROM workflow_runs w JOIN workflow_entries e ON e.id=w.current_entry_id "
                      "WHERE w.room_id=? AND w.status IN ('running','waiting_human','stopping')", (rid,)).fetchone()
    event = dict(node=flow["node_id"] if flow else "", status=room["phase"], text="")
    if cfg["scope"] == "node" and event["node"] != cfg["node"]:
        return
    due = True
    if kind == "interval":
        slot = int((now-rule["created"]) // cfg["seconds"])
        if slot < 1:
            return
        stamp = str(slot)
    elif kind in ("daily","deadline"):
        dt = datetime.fromtimestamp(now)
        stamp = dt.strftime("%Y-%m-%d") if kind=="daily" else cfg["at"]
        if (dt.strftime("%H:%M") if kind=="daily" else dt.strftime("%Y-%m-%dT%H:%M")) < cfg["at"]:
            return
        if kind == "daily" and datetime.fromtimestamp(rule["created"]).strftime("%Y-%m-%d %H:%M") > stamp+" "+cfg["at"]:
            return
    elif kind in WATCH:
        prefix = ""
        if kind == "review_stale":
            if not flow or not db.execute("SELECT 1 FROM runs r JOIN workflow_entries e ON e.id=r.workflow_entry_id "
                                         "JOIN workflow_runs w ON w.id=e.workflow_run_id WHERE e.id=? "
                                         "AND (e.review_receipts IS NOT NULL OR "
                                         "json_extract(w.snapshot, '$.nodes.\"' || e.node_id || '\".mode')='review_panel') "
                                         "AND r.status='running'", (flow["id"],)).fetchone():
                return
            prefix = f"{flow['id']}:"
        root = resolved_folder(service.workspace(rid))
        stamp = prefix + file_stamp(root,service.root,cfg["path"])
        due = old is not None and old.startswith(prefix)
        event.update(name=cfg["path"],text=cfg["path"])
    elif kind == "waiting":
        row = db.execute("SELECT id,unixepoch(created_at) FROM events WHERE room_id=? AND visibility!='private' "
                         "AND id IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT 1",
                         (rid,json.dumps(list(service.framework.native_approvals)))).fetchone()
        if not row and room["phase"] in ("paused","awaiting_approval","waiting_user"):
            row = db.execute("SELECT id,unixepoch(created_at) FROM events WHERE room_id=? AND visibility!='private' "
                             "AND event_type IN ('workflow_status','pause_requested','agent_question','member_status','proposal') "
                             "ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
        if not row or now - row[1] < cfg["seconds"]:
            return
        stamp = str(row[0])
    else:
        issued = set(json.loads(old or "[]"))
        current = set()
        for r in db.execute("SELECT * FROM runs WHERE room_id=? AND status='running' AND visibility!='private' "
                            "AND id NOT IN (SELECT run_id FROM trigger_runs)", (rid,)).fetchall():
            if kind in ("no_output","stalled") and service.framework.native_approvals and db.execute(
                    "SELECT 1 FROM events WHERE run_id=? AND id IN (SELECT value FROM json_each(?))",
                    (r["id"], json.dumps(list(service.framework.native_approvals)))).fetchone():
                continue
            if kind=="no_output" and r["first_output_ms"] is not None:
                continue
            started = r["invoked_ms"] or r["dispatched_ms"]
            if not started:
                continue
            last = None
            if kind=="stalled":
                last = db.execute("SELECT id,unixepoch(created_at) FROM events WHERE run_id=? AND kind IN "
                                  "('delta','tool','message') AND trim(text)!='' ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
            token = f"{r['id']}:{last[0] if last else ''}"
            age = int(now-(last[1] if last else started/1000))
            if age >= cfg["seconds"]:
                current.add(token)
                if token not in issued:
                    fire(service,db,room,rule,cfg,dict(event,id=token,run_id=r["id"],actor=r["participant_id"] or r["actor"],
                                                       role=r["role"], seconds=age),now)
        stamp = json.dumps(sorted(current))
        due = False
        if not old and not current:
            return
    if stamp == old:
        return
    db.execute("INSERT INTO trigger_state(rule_id,room_id,stamp) VALUES(?,?,?) ON CONFLICT(rule_id,room_id) "
               "DO UPDATE SET stamp=excluded.stamp", (key,rid,stamp))
    if due:
        fire(service,db,room,rule,cfg,dict(event,id=stamp,seconds=cfg.get("seconds")),now)


def destinations(db, rule):
    sql = "SELECT * FROM rooms WHERE NOT library_deleting"
    params = []
    for key, column in (("room_id", "id"), ("project_id", "project_id")):
        if rule[key] is not None:
            sql += f" AND {column}=?"
            params.append(rule[key])
    return db.execute(sql, params).fetchall()


def tick(service, now=None, *, check_stalled=True):
    now = time.time() if now is None else now
    with service.tx() as db:
        queue = db.execute("SELECT * FROM trigger_queue ORDER BY id LIMIT 128").fetchall()
        timers = db.execute("SELECT * FROM trigger_rules WHERE enabled=1 AND family='clock'").fetchall()
        # SQLite would commit a top-level SAVEPOINT when released. Keep the action,
        # acknowledgement, cooldown and log in one transaction even on the first rule.
        if (queue or timers) and not db.in_transaction:
            db.execute("BEGIN")
        for q in queue:
            room = db.execute("SELECT * FROM rooms WHERE id=? AND NOT library_deleting", (q["room_id"],)).fetchone()
            if not room:
                continue
            kinds, event = describe(db, q)
            trigger_presets.observe(db, q, kinds, event, EVENTS, now)
            rules = db.execute(f"SELECT * FROM trigger_rules WHERE {SCOPE} AND enabled AND family=? AND after_id<?",
                               (room["id"],room["project_id"],q["family"],q["id"])).fetchall()
            dispatched = set()
            for rule in rules:
                cfg = json.loads(rule["config"])
                if cfg["event"] in kinds:
                    fire(service,db,room,rule,cfg,event,now,dispatched)
        if queue:
            db.execute("DELETE FROM trigger_queue WHERE id<=?", (queue[-1]["id"],))
        if check_stalled:
            trigger_presets.stalled(service, db, now)
        for rule in timers:
            cfg = json.loads(rule["config"])
            for room in destinations(db, rule):
                clock(service,db,room,rule,cfg,now)


def listen(service):
    next_check = 0
    while not service.stop.wait(1):
        try:
            now = time.monotonic()
            tick(service, check_stalled=now >= next_check)
            if now >= next_check:
                next_check = now + 30
        except Exception:
            logging.exception("工作台暂未处理触发事件")
        # A workflow deadline is independent of user-configured trigger rules.
        try:
            if expire := getattr(service, "expire_merges", None):
                expire()
        except Exception:
            logging.exception("工作台暂未处理到期的合并选择")
