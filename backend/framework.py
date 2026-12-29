"""Room-local seats, round barriers, proposal versions and member dispatch."""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from backend import completion, coordination, deliveries, liaison, media, skills, trigger_presets, workflow_followup, workflow_status
from backend.agents import antigravity, drivers, model_providers, native_modes, runner_catalog, session_storage, skill_reader, workflow_tools
from backend.projects import chat_index, project_sync
from backend.agents.agent_sources import OPTIONS, Sources
from backend.projects import file_library
from backend.room_context import HISTORY_INSTRUCTION, LIBRARY_COMMAND, NOT_WITHDRAWN, PUBLIC_TURNS, VERIFICATION_HINT, WRITE_ROLES as WRITE, excerpt, question_instruction, retry_error, role_updates, split_reply, split_scope, write_failure
from backend.workbench import ATTENTION_EVENT, ApiError, fields, label

DEFAULT = dict(
    mode="sequential",
    max_rounds=None,
    consensus_policy="all_agree",
    manual_approval=False,
    auto_scope=False,
    round_timeout_sec=None,
    on_member_error="ask",
    order=["gemini", "claude"],
    assignments={"synthesis": "gemini", "backend": "gpt", "review": "claude", "frontend": "claude"},
    execution="serial",
    writers=[],
    steps=[],
)
ACTIVE = ("queued", "running", "stopping")
DISCUSSION_ROLES = ("intake", "debate", "synthesis", "idea", "critique", "judge", "summary")
POLICY = dict(allow_discussion_questions=False, auto_takeover=False, fallback_seats={})
STAGES = {"backend": "后端", "review": "审查", "frontend": "前端", "single": "单人实施", "worktree": "并行实施"}
SCOPES = {"backend": "纯后端", "frontend": "纯前端", "fullstack": "全栈"}
CHAT_ACTIONS = ("/权限", "/原生权限", "/回答", "/附言")
WORKFLOW_FOLLOWUPS = ("继续", "修改后端", "重新讨论", "先讨论")
STANCES = ("propose", "refine", "agree", "block", "abstain")
CONTENT = "('user','message','whisper','note','command','decision','contract','published')"
SCHEMA = coordination.SCHEMA + """
CREATE TABLE IF NOT EXISTS chat_participants(
 room_id TEXT REFERENCES rooms(id), id TEXT, agent_id TEXT REFERENCES agents(id), display_tag TEXT NOT NULL,
 in_discussion INTEGER DEFAULT 1, overrides TEXT DEFAULT '{}', read_up_to_seq INTEGER DEFAULT 0,
 removed INTEGER DEFAULT 0, PRIMARY KEY(room_id,id));
CREATE TABLE IF NOT EXISTS discussion_rounds(
 id INTEGER PRIMARY KEY,room_id TEXT REFERENCES rooms(id),revision INTEGER,round_no INTEGER,cutoff INTEGER,
 source_id INTEGER,config TEXT NOT NULL,status TEXT DEFAULT 'running');
CREATE TABLE IF NOT EXISTS proposals(
 room_id TEXT REFERENCES rooms(id),version INTEGER,round_id INTEGER,event_id INTEGER,cutoff INTEGER,
 summary_text TEXT,scope TEXT,status TEXT DEFAULT 'pending',contract_id INTEGER,decision_note TEXT,
 decided_at TEXT,PRIMARY KEY(room_id,version));
CREATE TABLE IF NOT EXISTS session_routes(
 binding_id INTEGER REFERENCES chats(id), route TEXT,native TEXT,cursor INTEGER DEFAULT 0,PRIMARY KEY(binding_id,route));
CREATE TABLE IF NOT EXISTS agent_project_settings(
 project_id TEXT REFERENCES projects(id),agent_id TEXT REFERENCES agents(id),overrides TEXT,PRIMARY KEY(project_id,agent_id));
CREATE TABLE IF NOT EXISTS stage_files(
 room_id TEXT,contract_id INTEGER,path TEXT,digest TEXT,role TEXT,reviewed INTEGER DEFAULT 0,PRIMARY KEY(room_id,contract_id,path));
"""
COLUMNS = {
    "rooms": {
        "discussion": "TEXT",
        "interaction": "TEXT DEFAULT '{}'",
        "pause_through": "INTEGER",
        "skill_injections": "TEXT DEFAULT '[]'",
        "history_floor": "INTEGER DEFAULT 0",
        "execution_plan": "TEXT",
        "execution_next": "INTEGER DEFAULT 0",
        "replacement_id": "INTEGER",
        "stage_advance_id": "INTEGER",
    },
    "events": {
        "author_tag": "TEXT",
        "event_type": "TEXT",
        "visibility": "TEXT DEFAULT 'public'",
        "targets": "TEXT DEFAULT '[]'",
        "round_no": "INTEGER DEFAULT 0",
        "stance": "TEXT",
        "refs": "TEXT DEFAULT '[]'",
        "proposal_version": "INTEGER",
        "request_hash": "TEXT",
        "file_change_count": "INTEGER",
        "owner_run_id": "INTEGER",
        "superseded_by": "INTEGER",
        "stage_action": "TEXT",
        "attachments": "TEXT NOT NULL DEFAULT '[]'",
        "tool_receipt": "TEXT",
        "forwarded_from": "INTEGER",
    },
    "runs": {
        "participant_id": "TEXT",
        "question_id": "INTEGER",
        "round_id": "INTEGER",
        "visibility": "TEXT DEFAULT 'public'",
        "params": "TEXT DEFAULT '{}'",
        "effective_params": "TEXT",
        "token_usage": "TEXT",
        "duration_ms": "INTEGER",
        "disposition": "TEXT",
        "worktree": "TEXT",
        "stage_no": "INTEGER",
        "supplement_ids": "TEXT DEFAULT '[]'",
        "dispatched_ms": "INTEGER",
        "invoked_ms": "INTEGER",
        "process_ms": "INTEGER",
        "native_tree": "TEXT",
        "exit_guard": "TEXT",
        "first_output_ms": "INTEGER",
        "visible_ms": "INTEGER",
        "clock_error_ms": "INTEGER",
        "advance_id": "INTEGER",
        "injected_skill_ids": "TEXT DEFAULT '[]'",
    },
    "agents": {"source_kind": "TEXT DEFAULT 'cli'", "source_config": "TEXT DEFAULT '{}'"},
    "chat_participants": {"role_in_chat": "TEXT DEFAULT ''"},
    "stage_files": {"stage_no": "INTEGER"},
    "proposals": {"sections": "TEXT", "contract_scope": "TEXT", "scope_event_id": "INTEGER", "approval_text": "TEXT",
                  "user_addendum": "TEXT", "decision_mode": "TEXT"},
}


def migrate(db):
    for table, columns in COLUMNS.items():
        present = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        for key, spec in columns.items():
            if key not in present:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {key} {spec}")
        if table == "stage_files" and "stage_no" not in present:
            # Old receipts named the role. Start rework at its earliest frozen writing step.
            db.execute("UPDATE stage_files AS f SET stage_no=(SELECT min(CAST(step.key AS INTEGER)) "
                       "FROM rooms c,json_each(c.execution_plan) step WHERE c.id=f.room_id AND c.contract_id=f.contract_id "
                       "AND json_extract(step.value,'$.role')=f.role)")
    if db.execute("PRAGMA user_version").fetchone()[0] == 0:
        # Old clients saved the default in every configured room and round snapshot.
        db.execute("UPDATE rooms SET discussion=json_set(discussion,'$.round_timeout_sec',NULL) "
                   "WHERE json_extract(discussion,'$.round_timeout_sec')=600")
        db.execute("UPDATE discussion_rounds SET config=json_set(config,'$.round_timeout_sec',NULL) "
                   "WHERE status IN ('running','synthesizing','interrupting') AND json_extract(config,'$.round_timeout_sec')=600")
        db.execute("PRAGMA user_version=1")
    db.execute("DROP INDEX IF EXISTS one_active_turn")
    db.execute("UPDATE runs SET question_id=(SELECT max(id) FROM events e WHERE e.run_id=runs.id "
               "AND e.event_type='agent_question') WHERE status='waiting_user' AND question_id IS NULL")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS legacy_turn ON runs(room_id) WHERE participant_id IS NULL "
        "AND status IN ('queued','running','stopping')"
    )
    db.execute("DROP INDEX IF EXISTS member_turn")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS member_channel_turn ON runs(room_id,coalesce(participant_id,actor),visibility='private') "
        "WHERE status IN ('running','stopping')"
    )
    db.execute("CREATE INDEX IF NOT EXISTS queued_seats ON runs(status,room_id,participant_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS room_runs ON runs(room_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS public_seat_runs ON runs(room_id,coalesce(participant_id,actor)) "
               "WHERE visibility!='private'")
    db.execute("CREATE INDEX IF NOT EXISTS implementation_sources ON runs(room_id,source_id) "
               "WHERE role IN ('backend','frontend','review')")
    db.execute("CREATE INDEX IF NOT EXISTS completed_speakers ON runs(room_id,actor) WHERE status='completed'")
    db.execute("CREATE INDEX IF NOT EXISTS completed_chats ON runs(chat_id) WHERE status='completed' AND chat_id IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS run_retries ON runs(retry_of) WHERE retry_of IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS room_rounds ON discussion_rounds(room_id)")
    # Keep history paging independent of the volume of streamed text and tool receipts.
    db.execute("CREATE INDEX IF NOT EXISTS room_history ON events(room_id) WHERE kind IN " + CONTENT)
    db.execute("CREATE INDEX IF NOT EXISTS public_turns ON events(room_id) WHERE " + PUBLIC_TURNS)
    db.execute("CREATE INDEX IF NOT EXISTS attention_events ON events(room_id,id) WHERE " + ATTENTION_EVENT)
    db.execute("CREATE INDEX IF NOT EXISTS public_contracts ON events(room_id) "
               "WHERE visibility='public' AND (kind='contract' OR event_type='contract_frozen')")
    db.execute("CREATE INDEX IF NOT EXISTS delivery_notes ON events(room_id,id) "
               "WHERE event_type IN ('user_interjection','workflow_seat_note')")
    # Proposal lookups and delivery checks must skip text fragments, even in a long-lived room.
    db.execute("CREATE INDEX IF NOT EXISTS proposal_notes ON events(room_id,proposal_version,id) "
               "WHERE visibility='public' AND event_type IN ('proposal_addendum','question_answer')")
    db.execute("CREATE INDEX IF NOT EXISTS stage_events ON events(room_id,event_type,id) "
               "WHERE event_type='user_interjection' OR event_type='stage_advance' "
               "OR event_type='native_approval_answer' OR event_type='question_answer'")
    db.execute("CREATE INDEX IF NOT EXISTS public_view_updates ON events(room_id,id) "
               "WHERE visibility!='private' AND event_type IN ('native_approval','question_deferred','proposal_addendum')")
    db.execute("CREATE INDEX IF NOT EXISTS run_messages ON events(run_id,id) WHERE kind='message'")
    db.execute("CREATE INDEX IF NOT EXISTS private_events ON events(room_id,id) WHERE visibility='private'")
    # Earlier versions had no separate identity for a directed writer inside a paused review.
    db.execute("""
        UPDATE runs AS side SET params=json_set(coalesce(params,'{}'),'$._side_assignment',1)
        WHERE side.role='single' AND json_extract(side.params,'$._side_assignment') IS NULL
        AND EXISTS (SELECT 1 FROM events e WHERE e.id=side.source_id AND e.event_type='user_command')
        AND EXISTS (SELECT 1 FROM rooms c WHERE c.id=side.room_id AND c.phase='paused' AND c.contract_id<=side.source_id
          AND (SELECT prior.id<side.id AND prior.role='review' AND prior.status='failed' AND prior.review_action_required=1
               FROM runs prior WHERE prior.room_id=c.id AND prior.source_id>=c.contract_id
               AND prior.role IN ('backend','review','frontend','single','worktree')
               AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=prior.source_id AND e.event_type='user_command')
               ORDER BY prior.id DESC LIMIT 1))
    """)
    db.execute("CREATE INDEX IF NOT EXISTS pending_process_exits ON runs(room_id) WHERE exit_guard IS NOT NULL")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS active_round ON discussion_rounds(room_id) "
        "WHERE status IN ('running','synthesizing','interrupting')"
    )
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS pending_proposal ON proposals(room_id) WHERE status='pending'")
    db.execute("UPDATE rooms SET stage_advance_id=(SELECT max(id) FROM events e WHERE e.room_id=rooms.id "
               "AND e.event_type='stage_advance') WHERE phase='handoff' AND stage_advance_id IS NULL")
    db.execute("UPDATE runs SET advance_id=(SELECT stage_advance_id FROM rooms WHERE rooms.id=runs.room_id "
               "AND phase='handoff') WHERE disposition='advance' AND advance_id IS NULL AND status IN ('stopping','needs_review')")
    empty_rooms = db.execute("SELECT id FROM rooms WHERE NOT EXISTS "
                             "(SELECT 1 FROM chat_participants WHERE room_id=rooms.id)").fetchall()
    db.executemany("INSERT INTO chat_participants(room_id,id,agent_id,display_tag,in_discussion) VALUES(?,?,?,?,?)",
                   [(room[0], a, a, a, int(a != "gpt")) for room in empty_rooms for a in chat_index.ACTORS])
    db.execute(
        "INSERT INTO proposals(room_id,version,event_id,cutoff,summary_text,scope,status,contract_id,contract_scope) "
        "SELECT r.id,1,e.id,e.id,e.text,r.scope,'approved',e.id,r.scope FROM rooms r JOIN events e ON e.id=r.contract_id "
        "WHERE NOT EXISTS(SELECT 1 FROM proposals p WHERE p.room_id=r.id)"
    )


def rows(db, sql, args=()):
    return [dict(r) for r in db.execute(sql, args)]


def terminal_tool_event(kind, value):
    if kind not in ("tool", "workflow_tool") or not isinstance(value, dict):
        return False
    return drivers.workflow_tool_status(value.get("status")) in ("completed", "failed", "denied") or value.get("status") == "interrupted"


def seats(db, rid):
    return rows(db, "SELECT * FROM chat_participants WHERE room_id=? AND removed=0 ORDER BY rowid", (rid,))


def addressed_seats(db, rid, text):
    if not text.startswith("@"):
        return []
    members = seats(db, rid)
    ids = {s["id"] for s in members}
    names = sorted(ids | {s["display_tag"] for s in members}, key=len, reverse=True)
    separators = re.compile(r"[\s,，、:：?？]+")
    result = []
    while text.startswith("@"):
        body = text[1:]
        name = next((n for n in names if body.startswith(n) and
                     (len(n) == len(body) or separators.match(body, len(n)))), None)
        if name is None:
            raise ApiError(400, "未找到被点名的席位，请从群成员中选择")
        matches = [name] if name in ids else [s["id"] for s in members if s["display_tag"] == name]
        if len(matches) != 1:
            raise ApiError(400, "席位显示名重复，请点选成员或使用席位 ID")
        result.append(matches[0])
        gap = separators.match(body, len(name))
        text = body[gap.end():] if gap else ""
    return result


def config(room):
    cfg = room["discussion"]
    value = dict(DEFAULT, **(cfg if isinstance(cfg, dict) else json.loads(cfg or "{}")))
    value["skill_injections"] = json.loads(room["skill_injections"] or "[]")
    value.update(POLICY, **json.loads(room["interaction"] or "{}"))
    return value


def may_ask(room, role, settings):
    return settings.get("ask_user", True) and (role not in DISCUSSION_ROLES or config(room)["allow_discussion_questions"])


def classic_group_input(room, data):
    return (not room["discussion"] and not data.get("targets") and data.get("mode", "soft") == "soft"
            and data.get("visibility", "public") == "public" and not data.get("refs") and not data.get("overrides")
            and not data.get("task")
            and room["phase"] not in (*STAGES, "ready", "handoff", "awaiting_approval", "scope_review"))


def input_fingerprint(text, mode, targets, visibility, options, refs, task, ids, forward):
    parts = [text, mode, targets, visibility, options, refs, task]
    if ids or forward:
        parts.extend([ids, forward])
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def limit_takeover(role, opts, original):
    if original.get("ask_user") is False:
        opts["ask_user"] = False


def availability_error(detail):
    diagnostic = re.sub(r"connection refused|连接被拒绝", "connection unavailable", detail, flags=re.I)
    if re.search(r"safety|security|policy|permission|forbidden|refus|content.filter|moderation|guardrail|blocked.prompt|"
                 r"安全|权限|拒绝|策略|审核拦截|无法确认.*退出|active writer", diagnostic, re.I):
        return None
    for reason, pattern in (
        ("quota", r"\b429\b|\b402\b|quota.exhaust|insufficient.quota|rate.limit|额度(耗尽|用尽|不足)|限流"),
        ("authentication", r"\b401\b|not logged in|unauthori[sz]ed|authentication (expired|required)|请.*登录|账号.*过期"),
        ("unavailable", r"\b(502|503|504)\b|service.unavailable|connection unavailable|服务不可用|(?:找不到|未安装) .+ CLI|成员运行超时"),
    ):
        if re.search(pattern, diagnostic, re.I):
            return reason
    return None


def stage_plan(cfg, scope, custom, template, reviewed=False):
    if custom:
        return [dict(role=s["role"], seats=[s["seat"]]) for s in custom]
    layers = ["backend", "frontend"] if scope == "fullstack" else [scope]
    owners = cfg["assignments"]
    if template == "serial" or template == "single" and reviewed:
        roles = ["backend", "review"] if "backend" in layers else []
        if "frontend" in layers:
            roles.append("frontend")
        return [dict(role=role, seats=[owners[role]]) for role in roles]
    writers = (list(dict.fromkeys(owners[layer] for layer in layers)) if reviewed
               else cfg["writers"] or [owners[layers[0]]])
    return [dict(role=template, seats=writers if template == "worktree" else writers[:1])]


def scoped_steps(steps, scope):
    plan, prior_writes = [], []
    for step in steps:
        role = step["role"]
        applies = not step.get("scopes") or scope in step["scopes"]
        if role in WRITE:
            applies = applies and (role == "single" or scope in (role, "fullstack"))
            prior_writes.append(applies)
        elif role == "review" and prior_writes and not step.get("scopes"):
            applies = any(prior_writes)
        if applies:
            plan.append(step)
    return plan


def assigned_plan(db, room, settings):
    """Transfer the paused task, preserving the other owners in the approved plan."""
    frozen = json.loads(room["execution_plan"] or "[]")
    if not frozen:
        return frozen
    index = None
    if room["phase"] == "paused":
        last = current_stage_run(db, room)
        if last and last["status"] in ("failed", "interrupted", "needs_review"):
            rework = review_rework_target(room, last)
            index = rework[1] if rework else last["stage_no"]
    members = {s["id"] for s in seats(db, room["id"])}
    for i, (step, saved) in enumerate(zip(frozen, scoped_steps(settings["steps"], room["scope"]))):
        if (i == index or step["seat"] not in members) and step["role"] == saved["role"] and (
            step.get("instruction", "") == saved.get("instruction", "")
        ):
            step["seat"] = saved["seat"]
    return frozen


def review_stage_files(db, room, run):
    return rows(db, "SELECT * FROM stage_files WHERE room_id=? AND contract_id=? "
                    "AND (stage_no IS NULL OR stage_no<?) ORDER BY path",
                (room["id"], room["contract_id"], run["stage_no"]))


def keeps_main_stage(run):
    return run["role"] == "single" and json.loads(run["params"] or "{}").get("_side_assignment", False)


def code_task_active(db, rid):
    return db.execute("SELECT 1 FROM runs WHERE room_id=? AND role IN ('backend','review','frontend','single','worktree','direct_review') "
                      "AND status IN ('queued','running','stopping','waiting_user') LIMIT 1", (rid,)).fetchone() is not None


def paused_stage(db, room):
    if room["phase"] != "paused" or not room["contract_id"] or not room["discussion"]:
        return None
    run = current_stage_run(db, room)
    if not run or run["review_action_required"] or run["status"] not in ("failed", "interrupted", "needs_review"):
        return None
    cfg = config(room)
    role = run["role"]
    index = run["stage_no"]
    if index is not None:
        frozen = assigned_plan(db, room, cfg)
        if index != room["execution_next"] or index >= len(frozen) or frozen[index]["role"] != role:
            return None
        target = frozen[index]["seat"]
    elif role in ("frontend", "backend", "review"):
        target = cfg["assignments"][role]
    else:
        return None
    return {"run_id": run["id"], "role": role, "seat": run["participant_id"] or run["actor"], "target": target}


def latest(db, rid):
    return db.execute("SELECT coalesce(max(id),0) FROM events WHERE room_id=?", (rid,)).fetchone()[0]


def current_round(db, rid):
    return db.execute(
        "SELECT * FROM discussion_rounds WHERE room_id=? AND status IN "
        "('running','synthesizing','interrupting') ORDER BY id DESC LIMIT 1",
        (rid,),
    ).fetchone()


def proposal_parts(text):
    keys = ("consensus", "conflicts", "assignments", "questions")
    try:
        obj = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
        if isinstance(obj, dict) and all(isinstance(obj.get(k), (str, list, dict)) for k in keys):
            return {k: obj[k] for k in keys}
    except ValueError:
        pass
    names = (
        "已达成共识的设计|已达共识|共识",
        "未决分歧对比表|未决分歧|分歧",
        "建议执行分工|执行分工|分工",
        "待用户拍板问题|待拍板问题|待决定|待拍板",
    )
    parts = {}
    matches = list(re.finditer(r"(?:^|[\n。])[\s#*\d.、-]*(" + ("|".join(names)) + r")[*：:\s]+", text))
    for i, m in enumerate(matches):
        key = next(k for k, n in zip(keys, names) if re.fullmatch(n, m[1]))
        parts[key] = text[m.end() : matches[i + 1].start() if i + 1 < len(matches) else None].strip()
    if len(parts) != 4:
        raise ValueError("汇总缺少共识、分歧、分工或待拍板问题，请重试汇总")
    return parts


def proposals(db, rid):
    result = rows(
        db,
        "SELECT p.*,e.text AS contract_text FROM proposals p LEFT JOIN events e ON e.id=p.contract_id "
        "WHERE p.room_id=? ORDER BY p.version",
        (rid,),
    )
    if not result:
        return []
    notes = {}
    for version, seq, text in db.execute(PROPOSAL_NOTES + " ORDER BY e.proposal_version,e.id", (rid,)):
        notes.setdefault(version, []).append(dict(id=seq, text=text))
    for p in result:
        p["sections"] = json.loads(p["sections"]) if p["sections"] else None
        if p["sections"] is None:
            try:
                p["sections"] = proposal_parts(p["summary_text"])
            except ValueError:
                pass
        p["addenda"] = notes.get(p["version"], [])
        p["user_addendum"] = joined_addendum(p["addenda"], p["user_addendum"]) or None
    return result


def pause_state(db, room):
    statuses = {r[0] for r in db.execute(
        "SELECT DISTINCT status FROM runs WHERE room_id=? AND status IN "
        "('stopping','queued','running','waiting_user','needs_review')", (room["id"],))}
    if "stopping" in statuses:
        return "stopping"
    if statuses.intersection(("queued", "running", "waiting_user")):
        return "active"
    if "needs_review" in statuses and db.execute(
        "SELECT 1 FROM runs old WHERE old.room_id=? AND old.status='needs_review' AND NOT EXISTS "
        "(SELECT 1 FROM runs newer WHERE newer.retry_of=old.id OR (newer.room_id=old.room_id AND newer.id>old.id "
        "AND newer.role=old.role AND newer.source_id=old.source_id AND newer.actor=old.actor)) LIMIT 1",
        (room["id"],)).fetchone():
        return "exit_unknown"
    if room["pause_through"] and not db.execute("SELECT 1 FROM runs WHERE room_id=? AND id>?",
                                                (room["id"], room["pause_through"])).fetchone():
        return "paused"
    return "paused" if room["phase"] == "paused" else "idle"


def execution_trace(db, room, *, pause=None):
    rid, nodes = room["id"], []
    p = db.execute("SELECT p.*,r.params,d.config FROM proposals p LEFT JOIN events e ON e.id=p.event_id "
                   "LEFT JOIN runs r ON r.id=e.run_id LEFT JOIN discussion_rounds d ON d.id=p.round_id "
                   "WHERE p.room_id=? ORDER BY p.version DESC LIMIT 1", (rid,)).fetchone()
    if p:
        nodes.append(dict(kind="proposal", event_id=p["event_id"], version=p["version"], status=p["status"]))
        mode = p["decision_mode"]
        if not mode:
            if p["status"] == "rejected" or json.loads(p["params"] or "{}").get("_manual_summary") or json.loads(p["config"] or "{}").get("manual_approval"):
                mode = "manual"
            elif p["contract_id"] and (p["contract_id"] == p["event_id"] or p["config"] and p["scope"]):
                mode = "automatic"
            else:
                mode = "unknown"
        if mode == "manual" or room["phase"] == "awaiting_approval":
            nodes.append(dict(kind="approval", event_id=p["event_id"], status=p["status"]))
        jobs = rows(db, "SELECT r.id AS run_id,r.role,r.status,r.source_id,r.retry_of,coalesce(r.participant_id,r.actor) AS seat,"
                        "(SELECT max(e.id) FROM events e WHERE e.run_id=r.id AND e.kind='message') AS result_event_id "
                        "FROM runs r WHERE r.room_id=? AND r.visibility!='private' AND r.source_id>=? AND "
                        "r.role IN ('scope_review','backend','frontend','review','worktree','single','direct_review') ORDER BY r.id",
                    (rid, p["event_id"]))
        for j in jobs:
            if j["role"] == "scope_review":
                nodes.append(dict(kind="run", **j))
        if p["contract_id"]:
            nodes.append(dict(kind="contract", event_id=p["contract_id"], scope=p["contract_scope"], decision_mode=mode,
                              mode_source="recorded" if p["decision_mode"] else "inferred", status="frozen"))
            nodes.extend(dict(kind="run", **j) for j in jobs if j["role"] != "scope_review")
            last = next((j["result_event_id"] for j in reversed(jobs) if j["result_event_id"] and j["status"] == "completed"), None)
            ended = room["phase"] == "done"
            action = db.execute("SELECT id FROM events WHERE room_id=? AND id>? AND event_type='stage_advance' "
                                "AND json_extract(stage_action,'$.target')='delivery' ORDER BY id DESC LIMIT 1",
                                (rid, p["contract_id"])).fetchone()
            nodes.append(dict(kind="delivery", status="done" if ended else "pending", event_id=(action[0] if action else last) if ended else None))
    return dict(phase=room["phase"], pause_state=pause or pause_state(db, room), nodes=nodes)


PROPOSAL_NOTES = """
    SELECT e.proposal_version,e.id,CASE WHEN q.id IS NULL THEN e.text ELSE
           '对齐提问 #' || q.id || ' ' || q.text || char(10) || '用户答复：' || e.text END AS text
    FROM events e LEFT JOIN events q ON e.event_type='question_answer'
        AND q.id=json_extract(e.refs,'$[0]') AND q.room_id=e.room_id AND q.visibility='public'
    WHERE e.room_id=? AND e.visibility='public' AND e.proposal_version IS NOT NULL
        AND e.event_type IN ('proposal_addendum','question_answer')
"""


def proposal_notes(db, rid, version):
    return [dict(id=seq, text=text) for _, seq, text in db.execute(
        PROPOSAL_NOTES + " AND e.proposal_version=? ORDER BY e.id", (rid, version))]


def joined_addendum(notes, manual):
    ordinary = "\n".join(note["text"] for note in notes)
    manual = (manual or "").strip()
    if ordinary and (manual == ordinary or manual.startswith(ordinary + "\n")):
        return manual
    return "\n".join(filter(None, (ordinary, manual)))


def pending_supplements(db, room):
    return deliveries.stage_report(db, room)["pending_supplements"]


def received_through(run):
    return max([run["cutoff"], *json.loads(run["supplement_ids"] or "[]")])


def prepare_retry(db, room, run):
    """Only an interrupted public task retries its outstanding broadcasts."""
    if (not run["retry_of"] or run["visibility"] != "public" or keeps_main_stage(run)
            or run["role"] not in STAGES and run["role"] not in DISCUSSION_ROLES):
        return
    # Answering a question also sets retry_of. Keep the conversation intact.
    if not db.execute("SELECT 1 FROM runs WHERE id=? AND room_id=? AND status IN ('failed','interrupted','needs_review')",
                      (run["retry_of"], room["id"])).fetchone():
        return
    if run["round_id"]:
        floor = db.execute("SELECT min(cutoff) FROM discussion_rounds WHERE room_id=? "
                           "AND revision=(SELECT revision FROM discussion_rounds WHERE id=?)",
                           (room["id"], run["round_id"])).fetchone()[0]
    elif room["contract_id"]:
        floor = room["contract_id"]
    else:
        # In a classic debate, a late user note can predate the peer's handoff.
        floor = db.execute("SELECT max(id) FROM events WHERE room_id=? AND id<=? AND kind='user' "
                           "AND visibility='public' AND event_type IS NULL",
                           (room["id"], run["source_id"])).fetchone()[0]
    deliveries.keep_latest(db, room["id"], max(room["history_floor"] or 0, floor or run["source_id"]))


def pending_for_run(db, room, run):
    chosen = json.loads(run["params"]).get("_delivery_followup")
    return [m for m in pending_supplements(db, room) if not chosen or m["id"] in chosen or m["id"] > run["cutoff"]]


def current_stage_run(db, room):
    return db.execute("SELECT * FROM runs WHERE room_id=? AND source_id>=? AND visibility!='private' "
                      "AND coalesce(json_extract(params,'$._side_assignment'),0)=0 "
                      "AND role IN ('backend','review','frontend','single','worktree') ORDER BY id DESC LIMIT 1",
                      (room["id"], room["contract_id"])).fetchone()


def review_rework_target(room, run):
    if (not run or room["phase"] != "paused" or not room["contract_id"] or room["scope"] not in SCOPES
            or run["role"] != "review" or run["status"] != "failed" or not run["review_action_required"]):
        return None
    if not room["execution_plan"]:
        return ("backend", None) if room["scope"] in ("backend", "fullstack") else None
    steps = json.loads(room["execution_plan"])
    index = run["stage_no"]
    if index is None or not 0 <= index < len(steps) or steps[index]["role"] != "review":
        return None
    first = json.loads(run["params"] or "{}").get("_rework_from")
    if first is None and run["error"] == "审查时工作目录版本已改变":
        first = next((i for i in range(index) if steps[i]["role"] in WRITE), None)
    if type(first) is int and 0 <= first < index and steps[first]["role"] in WRITE:
        return steps[first]["role"], first
    return next(((steps[i]["role"], i) for i in range(index - 1, -1, -1) if steps[i]["role"] in WRITE), None)


def review_feedback_id(db, run):
    row = db.execute("SELECT id FROM events WHERE room_id=? AND run_id=? AND kind='message' "
                     "AND visibility='public' ORDER BY id DESC LIMIT 1", (run["room_id"], run["id"])).fetchone()
    return row[0] if row else None


def report_delivery(db, room):
    notes = pending_supplements(db, room)
    completion.classic(db, room, notes)
    if notes:
        tagged(db, room["id"], "system", "system", "交付时仍有未送达的补充，可交原负责人继续。\n" +
               "\n".join(f"#{note['id']} {note['text']}" for note in notes),
               event_type="undelivered_supplements", refs=[note["id"] for note in notes])


def outbound_prompt(db, room, run, prompt, *, classic=False):
    """Collect supplements that arrived between claiming and sending this request."""
    if json.loads(run["params"] or "{}").get("_liaison"):
        return prompt
    if question := json.loads(run["params"] or "{}").get("_deferred_summary"):
        instruction = f"问题 #{question} 已转入待拍板项。请根据现有材料注明暂定假设，提交完整汇总和开发范围。"
        if instruction not in prompt:
            prompt = instruction + "\n" + prompt if classic else prompt + "\n" + instruction
    included = set(json.loads(run["supplement_ids"] or "[]"))
    additions = rows(db, "SELECT id,text FROM events WHERE room_id=? AND id>? AND superseded_by IS NULL "
                         "AND id NOT IN (SELECT value FROM json_each(?)) AND ("
                         "(visibility='public' AND event_type IN ('user_interjection','user_note','question_answer')) OR "
                         "(? AND event_type='workflow_seat_note' AND visibility!='private' "
                         "AND ? IN (SELECT value FROM json_each(targets)))) ORDER BY id",
                     (room["id"], run["cutoff"], run["supplement_ids"] or "[]",
                      bool(run["workflow_entry_id"]), run["participant_id"]))
    if run["role"] in STAGES and run["visibility"] != "private" and not run["workflow_entry_id"]:
        missing = {m["id"]: m for m in pending_for_run(db, room, run) if m["id"] not in included
                   or classic and m["text"] not in prompt}
        missing.update((m["id"], m) for m in additions)
        additions = list(missing.values())
    if additions:
        included.update(m["id"] for m in additions)
        if classic:
            prefix, raw = prompt.rsplit("\n", 1)
            payload = json.loads(raw)
            msgs = {m["id"]: m for m in payload["messages"]}
            msgs.update((m["id"], dict(id=m["id"], text=m["text"], author="user")) for m in additions)
            payload.update(messages=[msgs[k] for k in sorted(msgs)], supplement_ids=sorted(included))
            prompt = prefix + "\n" + json.dumps(payload, ensure_ascii=False)
        else:
            suffix = "\n" + "\n".join(f"[user][#{m['id']}] {m['text']}" for m in additions)
            prompt += suffix
            db.execute("UPDATE runs SET prompt=prompt || ? WHERE id=?", (suffix, run["id"]))
        run["supplement_ids"] = json.dumps(sorted(included))
        if classic:
            db.execute("UPDATE runs SET prompt=? WHERE id=?", (prompt, run["id"]))
    return prompt


def late(db, rid, cutoff):
    return db.execute(
        "SELECT max(id) FROM events WHERE room_id=? AND kind='user' AND id>? AND superseded_by IS NULL", (rid, cutoff)
    ).fetchone()[0]


def tagged(
    db,
    rid,
    kind,
    actor,
    text,
    *,
    event_type=None,
    visibility="public",
    targets=(),
    round_no=0,
    stance=None,
    run_id=None,
    key=None,
    fingerprint=None,
    refs=(),
    version=None,
    file_change_count=None,
):
    tag = db.execute("SELECT display_tag FROM chat_participants WHERE room_id=? AND id=?", (rid, actor)).fetchone()
    tool = text if kind == "tool" and isinstance(text, dict) else None
    if tool:
        text = f"{tool['name']} · {tool['status']}"
    return db.execute(
        "INSERT INTO events(room_id,kind,actor,text,event_type,author_tag,visibility,targets,"
        "round_no,stance,run_id,client_id,request_hash,refs,proposal_version,file_change_count,tool_receipt) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rid,
            kind,
            actor,
            text,
            event_type or kind,
            tag[0] if tag else actor,
            visibility,
            json.dumps(targets),
            round_no,
            stance,
            run_id,
            key,
            fingerprint,
            json.dumps(refs),
            version,
            file_change_count,
            json.dumps(tool, ensure_ascii=False) if tool else None,
        ),
    ).lastrowid


def event_cursor(raw):
    if not re.fullmatch(r"[0-9]{1,19}", raw) or int(raw) > 2**63 - 1:
        raise ApiError(400, "事件游标无效")
    return int(raw)


def event_items(value):
    return [] if not value or value == "[]" else json.loads(value)


def event_data(row, native_approvals=None, *, db=None):
    result = dict(row)
    result.update(
        seq=row["id"],
        author_tag=row["author_tag"] or row["actor"],
        author_id=row["actor"],
        target_agents=event_items(row["targets"]),
        refs=event_items(row["refs"]),
        attachments=event_items(row["attachments"]),
    )
    result.pop("targets")
    if result["tool_receipt"]:
        result["tool_receipt"] = json.loads(result["tool_receipt"])
    elif result["kind"] == "tool":
        parts = result["text"].split(" · ")
        if len(parts) == 2 and parts[1] in {"调用", "返回", "失败", "完成", "success", "error", "completed",
                                            "failed", "in_progress", "pending", "ACTIVE", "DONE", "ERROR"}:
            result["tool_receipt"] = dict(name=parts[0], status=parts[1], paths=[])
    for key in ("request_hash", "client_id", "room_id"):
        result.pop(key, None)
    result["event_type"] = result["event_type"] or result["kind"]
    if db is not None and result.get("superseded_by"):
        result["withdrawn"] = deliveries.is_withdrawal(db, result["superseded_by"])
    if db is not None and result["event_type"] == "workflow_completed":
        if timing := completion.delivery_timing(db, row["room_id"], row["id"]):
            result["timing"] = timing
    if result["event_type"] == "native_approval":
        result["native_approval"] = native_approvals.get(row["id"]) if native_approvals else None
    if result.get("stage_action"):
        result["stage_action"] = json.loads(result["stage_action"])
    if result.get("file_change_count") == 0:
        result["text"] += "\n\n> 工作台提醒 · 本轮检测到 0 个文件变更。"
    return result


def history_previews(events, runs):
    """Keep one expandable tool row per finished run. Live events stay intact."""
    closed = {r["id"] for r in runs if r["status"] in ("completed", "succeeded", "interrupted", "failed", "cancelled", "needs_review")}
    result, previews = [], {}
    for event in events:
        rid = event["run_id"]
        if rid not in closed or event["kind"] not in ("delta", "tool") or event.get("event_type") == "liaison_dispatch":
            result.append(event)
        elif event["kind"] == "tool":
            if rid not in previews:
                preview = {}
                previews[rid] = set(), preview
                result.append(dict(event, text="", tool_receipt=None, worker_preview=preview))
            calls, preview = previews[rid]
            receipt = event.get("tool_receipt") or {}
            key = receipt.get("call_id") or event["id"]
            if key not in calls:
                calls.add(key)
                preview.update(count=len(calls), last=[])
            if not preview["last"] or preview["last"][0].get("call_id") == key:
                preview["last"].append(dict(id=event["id"], call_id=key, kind="tool", run_id=rid,
                                            text=event["text"], event_type=event["event_type"],
                                            tool_receipt={k:v for k,v in receipt.items() if k != "output"} or None))
    return result


def blocked_writer(db, rid):
    return db.execute("SELECT old.id FROM runs old JOIN rooms owner ON owner.id=old.room_id "
                      "JOIN rooms dest ON dest.project_id=owner.project_id WHERE dest.id=? "
                      "AND old.exit_guard IS NOT NULL ORDER BY old.id LIMIT 1", (rid,)).fetchone()


def require_writer_exit(db, rid):
    if old := blocked_writer(db, rid):
        raise ApiError(409, f"正在等待派发 #{old[0]} 的进程树退出，请稍后继续")


def enqueue(
    db, rid, pid, role, source, cutoff, *, board=None, visibility="public", params=None, retry=None, baseline=None,
    supplements=None,
):
    if role in STAGES or role == "direct_review":
        require_writer_exit(db, rid)
    if supplements and supplements != "[]":
        params = dict(params or {})
        params["_carry_supplements"] = sorted(set(params.get("_carry_supplements", ())) | set(json.loads(supplements)))
    run_id = db.execute(
        "INSERT INTO runs(room_id,actor,participant_id,role,source_id,cutoff,round_id,visibility,"
        "params,retry_of,baseline) VALUES(?,?,?,?,?,?,?,?,json_remove(?,'$._native_pid'),?,?)",
        (rid, pid, pid, role, source, cutoff, board, visibility, json.dumps(params or {}), retry, baseline),
    ).lastrowid
    if not (params or {}).get("_smart_followup"):
        media.plan_queued(db, rid, run_id)
    return run_id


def history_filter(run, room):
    scope = "room_id=? AND (id<=? OR id IN (SELECT value FROM json_each(?))) AND id>=? AND kind IN " + CONTENT
    extra = json.loads(run["supplement_ids"] or "[]") + json.loads(run["params"]).get("_answers", [])
    args = [room["id"], run["cutoff"], json.dumps(extra), room["history_floor"] or 0]
    scope += " AND (event_type IS NOT 'workflow_seat_note' OR ? IN (SELECT value FROM json_each(events.targets)))"
    args.append(run["participant_id"])
    # The contact conversation is visible in the timeline. Only the contact
    # consumes it automatically. Explicit quotations still cross into a task.
    scope += (" AND (event_type IS NOT 'liaison_question' AND event_type IS NOT 'liaison_reply' "
              "OR (owner_run_id IS NULL AND ? IN (SELECT value FROM json_each(events.targets))) OR id=? "
              "OR id IN (SELECT j.value FROM events src, json_each(src.refs) j WHERE src.id=?))")
    contact = json.loads(run["params"]).get("_liaison")
    if contact:
        scope += " AND event_type IS NOT 'native_approval'"
    source = run["source_id"] if "source_id" in run.keys() else None
    args.extend((run["participant_id"] if contact else None, source if contact else None, source))
    chosen = json.loads(run["params"]).get("_delivery_followup")
    if chosen:
        scope += " AND (event_type IS NOT 'user_interjection' OR id<=? OR id>? OR id IN (SELECT value FROM json_each(?)))"
        args.extend((room["contract_id"], run["cutoff"], json.dumps(chosen)))
    if run["visibility"] == "private":
        scope += " AND (visibility!='private' OR EXISTS(SELECT 1 FROM json_each(events.targets) WHERE value=?))"
        args.append(run["participant_id"])
    else:
        scope += " AND visibility!='private'"
    return scope, args


def history_receipt(db, room, run, mid, page):
    where, args = history_filter(run, room)
    where += " AND " + NOT_WITHDRAWN
    if mid is None:
        count = db.execute("SELECT count(*) FROM events WHERE " + where, args).fetchone()[0]
        n = (count + 29) // 30
        if 1 <= page <= n:
            data = rows(
                db,
                "SELECT id,coalesce(author_tag,actor) AS author,substr(text,1,100) AS excerpt FROM events "
                "WHERE " + where + " ORDER BY id LIMIT 30 OFFSET ?",
                [*args, (page - 1) * 30],
            )
            return dict(ok=True, page=page, pages=n, messages=data)
    else:
        row = db.execute(
            "SELECT coalesce(author_tag,actor), text FROM events WHERE " + where + " AND id=?", [*args, mid]
        ).fetchone()
        if row and 1 <= page <= (len(row[1]) + 3999) // 4000:
            return dict(
                ok=True,
                id=mid,
                author=row[0],
                page=page,
                pages=(len(row[1]) + 3999) // 4000,
                text=row[1][(page - 1) * 4000 : page * 4000],
            )
    return dict(ok=False, error="本轮不可见的消息或页码")


def board_prompt(db, room, run, tag, cursor, prior=None):
    where, args = history_filter(run, room)
    latest_proposal = db.execute(
        "SELECT * FROM proposals WHERE room_id=? AND event_id BETWEEN ? AND ? ORDER BY version DESC LIMIT 1",
        (room["id"], room["history_floor"], run["cutoff"]),
    ).fetchone()
    anchors = [run["source_id"], room["contract_id"]]
    root = db.execute(
        "SELECT min(id) FROM events WHERE room_id=? AND kind='user' AND id BETWEEN ? AND ?",
        (room["id"], room["history_floor"], run["cutoff"]),
    ).fetchone()[0]
    anchors.append(root)
    if run["role"] in WRITE + ("review", "direct_review") and room["contract_id"]:
        anchors.extend(
            r[0]
            for r in db.execute(
                "SELECT e.id FROM events e LEFT JOIN runs r ON e.run_id=r.id WHERE e.room_id=? "
                "AND e.visibility!='private' AND e.id BETWEEN ? AND ? AND (e.kind IN ('user','note') OR (r.role='review' AND e.kind='message')) "
                "ORDER BY e.id DESC LIMIT 20",
                (room["id"], room["contract_id"], run["cutoff"]),
            )
        )
    focus = db.execute("SELECT refs FROM events WHERE id=?", (run["source_id"],)).fetchone()
    # Keep explicit quotations readable without reviving all earlier broadcasts.
    where += " AND (superseded_by IS NULL OR id=? OR id IN (SELECT value FROM json_each(?)))"
    args.extend((run["source_id"], focus[0]))
    anchors.extend(json.loads(focus[0]))
    board = db.execute("SELECT * FROM discussion_rounds WHERE id=?", (run["round_id"],)).fetchone()
    if board:
        anchors.append(board["source_id"])
        # Even a late sequential speaker gets the whole preceding round's board.
        anchors.extend(
            r[0]
            for r in db.execute(
                "SELECT e.id FROM events e JOIN runs r ON r.id=e.run_id "
                "JOIN discussion_rounds b ON b.id=r.round_id WHERE b.room_id=? AND b.revision=? "
                "AND b.round_no>=? AND e.kind='message' AND e.id<=?",
                (room["id"], board["revision"], board["round_no"] - 1, run["cutoff"]),
            )
        )
    anchors = {a for a in anchors if a}
    if latest_proposal:
        anchors.add(latest_proposal["event_id"])
        if latest_proposal["contract_id"] == room["contract_id"] and latest_proposal["scope_event_id"]:
            anchors.add(latest_proposal["scope_event_id"])
    pinned = sorted(anchors)[-60:] + [run["source_id"], room["contract_id"], root, *json.loads(run["supplement_ids"])]
    projection = "SELECT id,actor,kind,coalesce(author_tag,actor) tag,round_no,stance,text,event_type FROM events WHERE " + where
    selected = db.execute(
        projection
        + " AND (id IN (SELECT value FROM json_each(?)) OR id IN (SELECT id FROM events WHERE "
        + where
        + " AND id>? ORDER BY id DESC LIMIT 36)) ORDER BY id",
        [*args, json.dumps(pinned), *args, cursor],
    ).fetchall()
    if prior:
        refs = set(json.loads(focus[0]))
        if run["retry_of"]:
            refs.add(run["source_id"])
        # A late supplement is an individual delivery. Advancing the whole
        # cursor to its ID would also skip intervening peer messages.
        seen = set(json.loads(prior["supplement_ids"] or "[]"))
        # Only deduplicate live input on this native session. A new session
        # still needs the transcript, and an explicit quote always wins.
        if any(r["event_type"] == "user_command" and r["id"] != run["source_id"] for r in selected):
            steered = {r[0] for r in db.execute(
                "SELECT json_extract(refs,'$[0]') FROM events WHERE room_id=? AND id>? AND run_id=? "
                "AND event_type IN ('mention_accepted','mention_uncertain')", (room["id"], cursor, prior["id"]))}
            selected = [r for r in selected if r["id"] not in steered or r["id"] in refs or r["id"] == run["source_id"]]
        selected = [r for r in selected if r["kind"] not in ("message", "whisper", "published", "user", "note")
                    or r["id"] in refs or (r["id"] > cursor and r["id"] not in seen and r["actor"] != run["participant_id"])]
    budget = max(120, 22000 // max(1, len(selected)))
    parts = [f"你在本群的身份是 [{tag}]。本次职责 {run['role']}。消息原作者以标签和编号为准。"]
    if review_id := json.loads(run["params"]).get("_rework_review_id"):
        review = db.execute("SELECT error FROM runs WHERE room_id=? AND id=? AND role='review'",
                            (room["id"], review_id)).fetchone()
        if review and review["error"]:
            parts.append(f"工作台退回原因：{review['error']}。请核对当前文件，并说明处理结果。")
    if run["retry_of"]:
        previous = db.execute("SELECT coalesce(participant_id,actor),error FROM runs WHERE id=? AND room_id=?",
                              (run["retry_of"], room["id"])).fetchone()
        if previous and previous[0] != run["participant_id"]:
            parts.append(f"你接替 @{previous[0]} 的派发 {run['retry_of']}。先核对工作目录里已有的改动，再继续本阶段。")
        if previous and run["role"] == "review" and (error := retry_error(run["role"], previous[1])):
            parts.append("上次审查执行结果：" + error)
    for r in selected:
        full = ((r["id"] == room["contract_id"] and run["role"] in STAGES)
                or (r["id"] == run["source_id"] and r["event_type"] == "review" and run["role"] in WRITE)
                or r["event_type"] == "user_interjection"
                or r["id"] == run["source_id"] and r["event_type"] == "liaison_question")
        parts.append(
            f"[{r['tag']}][#{r['id']}][R{r['round_no']}][{r['stance'] or '-'}] "
            + (r["text"] if full else excerpt(r["text"], min(5000, budget)))
        )
    contract = room["contract_id"]
    if contract and (room["history_floor"] or 0) <= contract <= run["cutoff"] and room["scope"] in SCOPES:
        parts.append(f"定稿 #{contract} 的实际执行范围：{SCOPES[room['scope']]}。")
        if latest_proposal and latest_proposal["contract_id"] == contract:
            suggestion = latest_proposal["scope"]
            if suggestion in SCOPES and suggestion != room["scope"]:
                parts.append(f"提案 v{latest_proposal['version']} 原建议{SCOPES[suggestion]}。")
        if room["phase"] == "paused" and run["role"] in ("direct", "direct_review"):
            parts.append("当前执行已暂停。最近的公开执行回执：")
            receipts = db.execute(
                "SELECT e.id,r.role,e.text FROM events e JOIN runs r ON r.id=e.run_id "
                "WHERE e.room_id=? AND e.id BETWEEN ? AND ? AND r.source_id>=? AND e.kind='error' "
                "AND e.visibility!='private' AND r.role IN ('backend','frontend','review','single','worktree') "
                "ORDER BY e.id DESC LIMIT 2", (room["id"], contract, run["cutoff"], contract),
            ).fetchall()
            parts.extend(f"[#{r['id']}] {r['role']}：{excerpt(r['text'], 700)}" for r in reversed(receipts))
    if run["role"] == "alignment":
        snapshot = json.loads(run["params"]).get("_proposal_snapshot")
        if snapshot:
            parts.append(snapshot)
    if run["role"] == "summary" and board:
        answers = db.execute("SELECT e.text,q.id,q.text FROM events e JOIN json_each(e.refs) ref "
                             "JOIN events q ON q.id=ref.value JOIN runs a ON a.id=q.run_id "
                             "JOIN discussion_rounds b ON b.id=a.round_id WHERE e.room_id=? AND b.revision=? "
                             "AND a.role IN ('alignment','idea','critique','judge') AND e.event_type='question_answer' ORDER BY e.id",
                             (room["id"], board["revision"]))
        parts.extend(f"对齐提问 #{qid} {question}\n用户答复：{answer}" for answer, qid, question in answers)
    if run["role"] == "scope_review":
        if not latest_proposal or latest_proposal["event_id"] != run["source_id"] or latest_proposal["status"] != "pending":
            raise ValueError("该方案已更新，范围判定已失效")
        parts.append("待确认的完整方案正文：\n" + (latest_proposal["approval_text"] or latest_proposal["summary_text"]))
        addendum = joined_addendum(proposal_notes(db, room["id"], latest_proposal["version"]), latest_proposal["user_addendum"])
        if addendum:
            parts.append("用户拍板附言：\n" + addendum)
    if latest_proposal and latest_proposal["status"] == "rejected":
        parts.append("上一版驳回意见：" + excerpt(latest_proposal["decision_note"], 2400))
    tasks = {
        "intake": "明确目标、限制与验收条件，方案可讨论时末行写 [[PLAN_READY]]。",
        "debate": "对照用户补充评议方案，引用消息编号，指出关键取舍与具体修订。",
        "synthesis": "整合已确认的修订。定稿时写范围 [[SCOPE:BACKEND|FRONTEND|FULLSTACK]]（选一项），末行写 [[CONSENSUS]]。仍有实质分歧时列明争点，末行写 [[DEBATE_MORE]]。",
        "alignment": "请核对用户想法。若需用户决定，说明会影响哪项决定并提出具体问题；已对齐则简短说明结论。",
        "idea": "独立提出实现方案，说明关键取舍和可验证的验收条件，标明假设。",
        "critique": "用消息编号引用各成员观点，不复述已达成的共识。有分歧给证据和具体修订，已收敛简述依据并投 agree。",
        "judge": "对照验收条件裁定是否收敛，引用消息编号说明依据，明确尚未解决的阻塞项。",
        "summary": "输出一个 JSON 对象，含 consensus（共识）、conflicts（各方分歧）、assignments（分工）、questions（待拍板问题）四个字段；也可用对应的四个中文标题。最后单独写 [[SCOPE:BACKEND]]、[[SCOPE:FRONTEND]] 或 [[SCOPE:FULLSTACK]]。",
        "scope_review": "根据待确认正文和用户需求决定哪些实现阶段需要改文件，说明依据。仅在前后端都要改动时选择全栈。最后单独写唯一结论 [[SCOPE:FRONTEND]]、[[SCOPE:BACKEND]] 或 [[SCOPE:FULLSTACK]]。本轮只判定范围。",
        "direct": "只处理发给你的指令并回复。",
        "direct_review": "审查定向任务，给出文件与依据。",
        "backend": "按定稿和最新补充实现后端，交接改动位置、接口变化及验证结果。完成后末行写 [[IMPLEMENTED]]。",
        "frontend": "实现定稿前端，保护已审查的后端文件。交接改动位置、联调结果和未验场景。完成后末行写 [[IMPLEMENTED]]。",
        "review": "逐项说明完成依据、验证方法与结果、遗留问题及影响、未验证事项及建议。阻塞项给复现条件和预期结果。末行写 [[APPROVED]] 或 [[CHANGES_REQUESTED]]。",
        "single": "完成指定写入，交接改动位置、验证结果及遗留问题。完成后末行写 [[IMPLEMENTED]]。",
        "worktree": "只在独立工作树完成本席分工，交接改动位置、接口和待联调项。完成后末行写 [[IMPLEMENTED]]。",
    }
    if json.loads(run["params"]).get("_liaison"):
        tasks["direct"] = "近期公开记录（仅供核对）\n" + liaison.briefing(db, room, run)
    if run["role"] == "review":
        paths = ([f["path"] for f in review_stage_files(db, room, run) if f["digest"] is not None]
                 if run["role"] == "review" and run["stage_no"] is not None else json.loads(room["manifest"] or "[]"))
        parts.append("本次变更文件：" + json.dumps(paths, ensure_ascii=False))
    if run["stage_no"] is not None and room["execution_plan"]:
        parts.append(
            "本阶段的具体任务：" + json.loads(room["execution_plan"])[run["stage_no"]].get("instruction", "")
        )
    if run["role"] == "worktree" and (layer := json.loads(run["params"]).get("_work_scope")):
        parts.append("本席位在独立工作树负责：" + SCOPES[layer] + "。")
    if run["role"] in STAGES or run["role"] == "direct_review":
        parts.append(VERIFICATION_HINT)
    parts.append(tasks[run["role"]])
    if run["role"] in DISCUSSION_ROLES and config(room)["allow_discussion_questions"]:
        parts.append("持续分歧或缺少关键偏好时，引用相关发言编号和备选观点，合并为一个需要用户决定的问题。")
    if run["role"] in ("idea", "critique", "judge"):
        parts.append("单独以 [[STANCE:propose|refine|agree|block|abstain]] 的一个实际值结尾。")
    parts.append(f"本轮聚焦发言 #{run['source_id']}。" + ("" if prior else HISTORY_INSTRUCTION))
    supplements = [r["id"] for r in selected if (r["id"] != run["source_id"] or run["role"] in STAGES)
                   and r["event_type"] in ("user_interjection", "user_note", "question_answer")]
    return "\n".join(parts), supplements


class Framework:
    def __init__(self, service):
        self.s = service
        self.sources = Sources(service)
        self.native_approvals = {}
        self.live_turns = {}

    def settings(self, db, room, patch):
        cfg = config(room)
        fields(patch, cfg)
        value = dict(cfg, **patch)
        if "assignments" in patch:
            if not isinstance(patch["assignments"], dict):
                raise ApiError(400, "分工需要对象")
            fields(patch["assignments"], DEFAULT["assignments"])
            value["assignments"] = dict(cfg["assignments"], **patch["assignments"])
        members = {s["id"]: s for s in seats(db, room["id"])}
        if patch.keys() & POLICY.keys():
            fallbacks = value["fallback_seats"]
            if (type(value["allow_discussion_questions"]) is not bool or type(value["auto_takeover"]) is not bool
                    or not isinstance(fallbacks, dict) or set(fallbacks) - {"discussion", "review", *WRITE}
                    or any(not isinstance(ids, list) or any(not isinstance(pid, str) or pid not in members for pid in ids)
                           or len(ids) != len(set(ids)) for ids in fallbacks.values())):
                raise ApiError(400, "提问和接替需要开关及各阶段有序的本群候补席位")
            db.execute("UPDATE rooms SET interaction=? WHERE id=?",
                       (json.dumps({k: value[k] for k in POLICY}), room["id"]))
            if patch.get("allow_discussion_questions") is False:
                for r in db.execute("SELECT r.*,q.text AS question FROM runs r JOIN events q ON q.id=r.question_id "
                                    "WHERE r.room_id=? AND r.status='waiting_user' ORDER BY r.id", (room["id"],)).fetchall():
                    if r["role"] in DISCUSSION_ROLES:
                        self.defer_question(db, r, r["question"])
            if patch.keys() <= POLICY.keys():
                return value
        if "skill_injections" in patch:
            skills.validate(patch["skill_injections"], self.s.workspace(room["id"]), members, self.s.skill_library)
            db.execute("UPDATE rooms SET skill_injections=? WHERE id=?", (json.dumps(patch["skill_injections"]), room["id"]))
            if patch.keys() <= {"skill_injections", *POLICY}:
                return value
        for key in ("order", "writers"):
            ids = value[key]
            if (
                not isinstance(ids, list)
                or not all(isinstance(i, str) and i in members for i in ids)
                or len(ids) != len(set(ids))
            ):
                raise ApiError(400, "席位列表含未知或重复的成员")
        if not value["order"] or not all(
            isinstance(i, str) and i in members for i in value["assignments"].values()
        ):
            raise ApiError(400, "每个阶段需指定本群席位，且至少有一个讨论成员")
        if (
            value["mode"] not in ("parallel", "sequential", "judge")
            or value["consensus_policy"] not in ("all_agree", "no_block", "synthesizer_decides")
            or value["on_member_error"] not in ("ask", "pause")
            or value["execution"] not in ("serial", "single", "worktree")
            or value["max_rounds"] is not None and (
                type(value["max_rounds"]) is not int or not 1 <= value["max_rounds"] <= 10
            )
            or value["round_timeout_sec"] is not None and (
                type(value["round_timeout_sec"]) is not int or not 1 <= value["round_timeout_sec"] <= 3600
            )
            or type(value["manual_approval"]) is not bool
            or type(value["auto_scope"]) is not bool
        ):
            raise ApiError(400, "讨论模式、轮数、超时或执行配置无效")
        if value["execution"] == "worktree" and len(value["writers"]) < 2:
            raise ApiError(400, "并行工作树需要至少两个写入席位")
        steps = value["steps"]
        if not isinstance(steps, list) or len(steps) > 40:
            raise ApiError(400, "执行阶段需为最多 40 项的有序列表")
        for step in steps:
            if (
                not isinstance(step, dict)
                or set(step) - {"role", "seat", "instruction", "scopes"}
                or step.get("seat") not in members
                or step.get("role") not in ("backend", "frontend", "review", "single")
            ):
                raise ApiError(400, "执行阶段需要有效的 role 和群内 seat")
            if (
                not isinstance(step.get("instruction", ""), str)
                or len(step.get("instruction", "")) > 4000
                or not isinstance(step.get("scopes", []), list)
                or any(v not in ("backend", "frontend", "fullstack") for v in step.get("scopes", []))
            ):
                raise ApiError(400, "阶段任务说明或适用范围无效")
        if steps and value["execution"] != "serial":
            raise ApiError(400, "有序阶段列表用于串行执行模板")
        if (
            not room["discussion"]
            and db.execute(
                "SELECT 1 FROM runs WHERE room_id=? AND participant_id IS NULL "
                "AND status IN ('queued','running','stopping','waiting_user')",
                (room["id"],),
            ).fetchone()
        ):
            raise ApiError(409, "请在当前串行派发完成后切换编排")
        if value["mode"] == "judge" and not any(i != value["assignments"]["synthesis"] for i in value["order"]):
            raise ApiError(400, "裁判模式还需至少一名辩手")
        if "order" in patch:
            db.executemany(
                "UPDATE chat_participants SET in_discussion=? WHERE room_id=? AND id=?",
                [(i in value["order"], room["id"], i) for i in members],
            )
            grant = room["liaison_edit_seat"]
            if grant and grant != coordination.liaison(room, seats(db, room["id"])):
                db.execute("UPDATE rooms SET liaison_edit_seat=NULL WHERE id=?", (room["id"],))
        db.execute("UPDATE rooms SET discussion=? WHERE id=?", (json.dumps({k: v for k, v in value.items() if k not in ("skill_injections", *POLICY)}), room["id"]))
        if "steps" in patch and room["execution_plan"]:
            db.execute("UPDATE rooms SET execution_plan=? WHERE id=?", (json.dumps(assigned_plan(db, room, value)), room["id"]))
        if value["max_rounds"] != cfg["max_rounds"]:
            db.execute("UPDATE discussion_rounds SET config=json_set(config,'$.max_rounds',?) "
                       "WHERE room_id=? AND status='running'", (value["max_rounds"], room["id"]))
        return value

    def start(self, db, room, source, *, last=None, revision=None):
        rid = room["id"]
        cfg = config(room)
        members = {s["id"] for s in seats(db, rid) if s["in_discussion"]}
        order = [
            p
            for p in cfg["order"]
            if p in members and not (cfg["mode"] == "judge" and p == cfg["assignments"]["synthesis"])
        ]
        if not order:
            raise ApiError(409, "至少选择一个参加讨论的席位")
        cfg = dict(cfg, order=order)
        if revision is None:
            revision = db.execute(
                "SELECT coalesce(max(revision),0)+1 FROM discussion_rounds WHERE room_id=?", (rid,)
            ).fetchone()[0]
        n = last + 1 if last else 1
        cutoff = latest(db, rid)
        board = db.execute(
            "INSERT INTO discussion_rounds(room_id,revision,round_no,cutoff,source_id,config) VALUES(?,?,?,?,?,?)",
            (rid, revision, n, cutoff, source, json.dumps(cfg)),
        ).lastrowid
        db.execute("UPDATE rooms SET phase='discussing' WHERE id=?", (rid,))
        tagged(db, rid, "progress", "system", f"第 {n} 轮讨论开始。", event_type="round_started", round_no=n)
        for pid in order[:1] if cfg["mode"] == "sequential" else order:
            enqueue(db, rid, pid, "idea" if n == 1 else "critique", source, cutoff, board=board)

    def advance_board(self, db, board_id):
        board = db.execute("SELECT * FROM discussion_rounds WHERE id=?", (board_id,)).fetchone()
        if not board or board["status"] not in ("running", "interrupting"):
            return
        rid = board["room_id"]
        room = self.s.find(db, rid)
        turns = rows(db, "SELECT * FROM runs WHERE round_id=? ORDER BY id", (board_id,))
        if any(t["status"] in ACTIVE or t["role"] == "alignment" and t["status"] == "waiting_user" for t in turns):
            return
        if board["status"] == "interrupting":
            db.execute("UPDATE discussion_rounds SET status='interrupted' WHERE id=?", (board_id,))
            source = room["replacement_id"] or late(db, rid, board["cutoff"]) or board["source_id"]
            db.execute("UPDATE rooms SET replacement_id=NULL WHERE id=?", (rid,))
            self.start(db, room, source)
            return
        # Retried attempts supersede earlier failed attempts for the same role and seat.
        results = {(t["role"], json.loads(t["params"]).get("_original_seat", t["participant_id"])): t
                   for t in turns if t["role"] != "alignment"}
        if any(t["status"] not in ("completed", "skipped") for t in results.values()):
            return
        cfg, n = json.loads(board["config"]), board["round_no"]
        members = [
            pid for pid in cfg["order"] if any(s["id"] == pid and s["in_discussion"] for s in seats(db, rid))
        ]
        spoken = {p for (role, origin), t in results.items() if role in ("idea", "critique")
                  for p in (origin, t["participant_id"])}
        if cfg["mode"] == "sequential":
            waiting = [p for p in members if p not in spoken]
            if waiting:
                previous = db.execute("SELECT max(e.id) FROM events e JOIN runs r ON r.id=e.run_id "
                                      "WHERE r.round_id=? AND r.status='completed' AND e.kind='message' "
                                      "AND r.role IN ('idea','critique')", (board_id,)).fetchone()[0]
                enqueue(db, rid, waiting[0], "critique", previous or board["source_id"], latest(db, rid), board=board_id)
                return
        judge = cfg["assignments"]["synthesis"]
        can_continue = cfg["max_rounds"] is None or n < cfg["max_rounds"]
        votes = list({r["participant_id"]: r["marker"] for (role, origin), r in results.items()
                      if role in ("idea", "critique") and origin in members}.values())
        if (
            cfg["consensus_policy"] == "synthesizer_decides"
            and can_continue
            and ("judge", judge) not in results
        ):
            enqueue(db, rid, judge, "judge", board["source_id"], latest(db, rid), board=board_id)
            return
        agreed = (
            bool(votes) and all(x == "agree" for x in votes)
            if cfg["consensus_policy"] == "all_agree"
            else (
                bool(votes) and "block" not in votes and votes.count("agree") * 2 >= len(votes)
                if cfg["consensus_policy"] == "no_block"
                else results.get(("judge", judge), {}).get("marker") == "agree"
            )
        )
        if not agreed and can_continue:
            db.execute("UPDATE discussion_rounds SET status='completed' WHERE id=?", (board_id,))
            self.start(
                db,
                room,
                board["source_id"], last=n, revision=board["revision"],
            )
        else:
            db.execute("UPDATE discussion_rounds SET status='synthesizing' WHERE id=?", (board_id,))
            db.execute("UPDATE rooms SET phase='synthesizing' WHERE id=?", (rid,))
            enqueue(db, rid, judge, "summary", board["source_id"], latest(db, rid), board=board_id)

    def proposal(self, db, rid, source, text, scope, cutoff, board=None):
        lower = db.execute("SELECT coalesce(max(event_id),0) FROM proposals WHERE room_id=?", (rid,)).fetchone()[0]
        if board:
            lower = db.execute("SELECT source_id FROM discussion_rounds WHERE id=?", (board,)).fetchone()[0]
        deferred = [r[0] for r in db.execute("SELECT DISTINCT text FROM events WHERE room_id=? AND event_type='question_deferred' "
                                             "AND id BETWEEN ? AND ? ORDER BY id", (rid, lower, source))]
        sections = proposal_parts(text) if board else None
        if deferred:
            if sections:
                old = sections["questions"]
                questions = list(old) if isinstance(old, list) else ([old] if old else [])
                sections["questions"] = questions + [q for q in deferred if q not in questions]
                text = json.dumps(sections, ensure_ascii=False, indent=2)
            else:
                text += "\n\n待拍板问题\n" + "\n".join(deferred)
            db.execute("UPDATE events SET text=? WHERE id=?", (text, source))
        version = db.execute("SELECT coalesce(max(version),0)+1 FROM proposals WHERE room_id=?", (rid,)).fetchone()[
            0
        ]
        db.execute(
            "INSERT INTO proposals(room_id,version,round_id,event_id,cutoff,summary_text,scope) VALUES(?,?,?,?,?,?,?)",
            (rid, version, board, source, late(db, rid, cutoff) or cutoff, text, scope),
        )
        db.execute("UPDATE events SET event_type='proposal',proposal_version=? WHERE id=?", (version, source))
        db.execute("UPDATE events SET kind='note',event_type='proposal_addendum',proposal_version=? "
                   "WHERE room_id=? AND kind='user' AND visibility='public' AND id>? AND superseded_by IS NULL",
                   (version, rid, cutoff))
        if board:
            db.execute(
                "UPDATE proposals SET sections=? WHERE room_id=? AND version=?",
                (json.dumps(sections, ensure_ascii=False), rid, version),
            )
        return version

    def pending_proposal(self, db, room, version):
        p = db.execute("SELECT * FROM proposals WHERE room_id=? AND version=?", (room["id"], version)).fetchone()
        if not p or p["status"] != "pending" or room["phase"] != "awaiting_approval" or late(db, room["id"], p["cutoff"]):
            raise ApiError(409, "该版本已处理或有新插话，请查看最新方案")
        return p

    def decide(self, db, room, version, action, data, *, scope_receipt=None, automatic=False):
        rid = room["id"]
        fields(data, ("note", "fresh", "text", "start", "assignments", "scope", "execution", "writers", "steps", "addendum"))
        p = self.pending_proposal(db, room, version)
        if not scope_receipt:
            db.execute("UPDATE proposals SET decision_mode=? WHERE room_id=? AND version=?",
                       ("automatic" if automatic else "manual", rid, version))
        if action == "reject":
            note = data.get("note")
            if (
                not isinstance(note, str)
                or not 0 < len(note.strip()) <= 12000
                or type(data.get("fresh", False)) is not bool
            ):
                raise ApiError(400, "请提供驳回意见和有效的 fresh 标志")
            source = tagged(
                db, rid, "decision", "user", note, event_type="user_reject", version=version, refs=[p["event_id"]]
            )
            db.execute(
                "UPDATE proposals SET status='rejected', decision_note=?,decided_at=CURRENT_TIMESTAMP WHERE room_id=? AND version=?",
                (note, rid, version),
            )
            if data.get("fresh"):
                db.execute("UPDATE rooms SET history_floor=? WHERE id=?", (source, rid))
                self.new_bindings(db, room)
            self.start(db, self.s.find(db, rid), source)
        else:
            text = data.get("text", p["approval_text"] or p["summary_text"])
            notes = proposal_notes(db, rid, version)
            manual = data.get("addendum", p["user_addendum"] or "")
            if not isinstance(manual, str):
                raise ApiError(400, "拍板附言须为文本")
            if manual == joined_addendum(notes, p["user_addendum"]):
                manual = p["user_addendum"] or ""
            if len(manual) > 12000 and "addendum" in data:
                raise ApiError(400, "拍板附言须为 12000 字以内的文本")
            addendum = joined_addendum(notes, manual)
            scope = data.get("scope", p["scope"])
            if (
                not isinstance(text, str)
                or not 0 < len(text.strip()) <= 64000
                or scope not in ("backend", "frontend", "fullstack", "auto")
                or type(data.get("start", True)) is not bool
            ):
                raise ApiError(400, "确认时需要有效的方案正文和开发范围")
            cfg_patch = {k: data[k] for k in ("assignments", "execution", "writers", "steps") if k in data}
            db.execute("UPDATE proposals SET user_addendum=? WHERE room_id=? AND version=?", (manual or None, rid, version))
            cfg = self.settings(db, room, cfg_patch) if cfg_patch else config(room)
            start = data.get("start", True)
            if scope == "auto":
                reviewer = cfg["assignments"]["review"]
                job = enqueue(db, rid, reviewer, "scope_review", p["event_id"], latest(db, rid),
                              params={"_start": start})
                db.execute("UPDATE proposals SET approval_text=? WHERE room_id=? AND version=?",
                           (text if text != p["summary_text"] else None, rid, version))
                db.execute("UPDATE rooms SET phase='scope_review',auto_dev=CASE WHEN ? THEN 1 ELSE auto_dev END WHERE id=?",
                           (start, rid))
                tagged(db, rid, "handoff", "system", f"方案 v{version} 交给 @{reviewer} 判定开发范围。",
                       run_id=job, refs=[p["event_id"]])
                self.cancel_alignment(db, rid)
                return {"version": version, "phase": "scope_review", "reviewer": reviewer}
            plan = scoped_steps(cfg["steps"], scope)
            if cfg["steps"] and not plan:
                raise ApiError(400, "没有适用于此次开发范围的执行阶段")
            source = tagged(
                db,
                rid,
                "contract",
                "user" if addendum or text != p["summary_text"] or (not scope_receipt and scope != p["scope"]) else "system",
                text + ("\n\n用户拍板附言\n" + addendum if addendum else ""),
                event_type="contract_frozen",
                version=version,
                refs=[p["event_id"], *([scope_receipt] if scope_receipt else []), *(n["id"] for n in notes)],
            )
            db.execute(
                "UPDATE proposals SET status='approved',approval_text=NULL,contract_id=?,contract_scope=?,scope_event_id=?,"
                "decided_at=CURRENT_TIMESTAMP WHERE room_id=? AND version=?",
                (source, scope, scope_receipt, rid, version),
            )
            db.execute(
                "UPDATE rooms SET phase='ready',scope=?,contract_id=?,manifest=NULL,backend_hashes=NULL,fixes=0,ready_role=NULL,"
                "execution_plan=?,execution_next=0 WHERE id=?",
                (scope, source, json.dumps(plan) if plan else None, rid),
            )
            if start:
                db.execute("UPDATE rooms SET auto_dev=1 WHERE id=?", (rid,))
                self.execute(db, self.s.find(db, rid), source)
        self.cancel_alignment(db, rid)
        return {"version": version, "phase": self.s.find(db, rid)["phase"]}

    def execute(self, db, room, source, *, params=None):
        cfg = config(room)
        if room["execution_plan"]:
            stages = assigned_plan(db, room, cfg)
            idx = room["execution_next"]
            if idx >= len(stages):
                db.execute("UPDATE rooms SET phase='done' WHERE id=?", (room["id"],))
                tagged(db, room["id"], "system", "system", "已完成全部指定阶段。", event_type="exec_report")
                report_delivery(db, room)
                return
            step = stages[idx]
            self.participant(db, room, step["seat"])
            if params is None and idx:
                # A manual pause may separate stages. Recover the decision from the last dispatch of this plan.
                prior = db.execute("SELECT r.stage_no,review.id review_id,review.stage_no review_stage "
                                   "FROM runs r LEFT JOIN runs review ON review.id=json_extract(r.params,'$._rework_review_id') "
                                   "WHERE r.room_id=? AND r.source_id>=? AND r.stage_no IS NOT NULL ORDER BY r.id DESC LIMIT 1",
                                   (room["id"], room["contract_id"])).fetchone()
                if prior and prior["review_id"] and prior["stage_no"] < idx <= prior["review_stage"]:
                    params = {"_rework_review_id": prior["review_id"]}
            job = enqueue(db, room["id"], step["seat"], step["role"], source, latest(db, room["id"]), params=params)
            db.execute("UPDATE runs SET stage_no=? WHERE id=?", (idx, job))
            db.execute("UPDATE rooms SET phase=? WHERE id=?", (step["role"], room["id"]))
            return
        template = cfg["execution"]
        reviewed_scope = template != "serial" and db.execute(
            "SELECT 1 FROM proposals WHERE room_id=? AND contract_id=? AND scope_event_id IS NOT NULL",
            (room["id"], room["contract_id"]),
        ).fetchone()
        if template == "serial" or (reviewed_scope and template == "single"):
            return self.s.enqueue(
                db,
                room["id"],
                room["ready_role"] or ("frontend" if room["scope"] == "frontend" else "backend"),
                source,
                params=params,
            )
        writers = cfg["writers"] or [cfg["assignments"]["frontend" if room["scope"] == "frontend" else "backend"]]
        work_scopes = {}
        if reviewed_scope:
            layers = ("backend", "frontend") if room["scope"] == "fullstack" else (room["scope"],)
            for layer in layers:
                pid = cfg["assignments"][layer]
                work_scopes[pid] = "fullstack" if pid in work_scopes else layer
            writers = list(work_scopes)
        for pid in writers if template == "worktree" else writers[:1]:
            enqueue(db, room["id"], pid, template, source, latest(db, room["id"]),
                    params={"_work_scope": work_scopes[pid]} if work_scopes else None)
        db.execute("UPDATE rooms SET phase=? WHERE id=?", (template, room["id"]))

    def new_bindings(self, db, room):
        for m in seats(db, room["id"]):
            chat_index.switch(db, room, (m["id"],), "重建-" + uuid.uuid4().hex[:12], True, latest(db, room["id"]))

    def cancel(self, db, run, disposition="stop"):
        status = run["status"]
        if status in ("queued", "waiting_user"):
            coordination.settle(db, run["id"])
            db.execute(
                "UPDATE runs SET status=?,disposition=?,marker=? WHERE id=?",
                (
                    "skipped" if disposition == "skip" else "interrupted",
                    disposition,
                    "abstain" if disposition == "skip" else None,
                    run["id"],
                ),
            )
            if run["role"] == "scope_review":
                db.execute("UPDATE rooms SET phase='awaiting_approval' WHERE id=? AND phase='scope_review'",
                           (run["room_id"],))
            elif disposition == "stop" and run["role"] in WRITE + ("review", "intake", "debate", "synthesis"):
                db.execute("UPDATE rooms SET phase='paused' WHERE id=? AND phase=?", (run["room_id"], run["role"]))
        elif status in ("running", "stopping"):
            db.execute("UPDATE runs SET status='stopping',disposition=? WHERE id=?", (disposition, run["id"]))
            if signal := self.s.active.get(run["id"]):
                signal.set()

    def offer_supplement(self, db, rid, source, flow):
        for window in self.live_turns.values():
            entry = window.run["workflow_entry_id"]
            if window.key[0] == rid and (entry == flow["current_entry_id"] if flow else not entry and window.broadcast):
                window.offer(db, source)

    def delivery_options(self, db, room, flow=None):
        report = deliveries.workflow_report(db, flow["id"]) if flow else deliveries.stage_report(db, room)
        pending = {m["id"] for m in report["pending_supplements"]}
        if not pending:
            return report
        # Neither a native insert already taken from its queue, nor a frozen
        # prompt awaiting its transport receipt can still be recalled safely.
        rid = room["id"]
        sending = {}
        for window in self.live_turns.values():
            if window.key[0] == rid and window.inflight in pending:
                sending.setdefault(window.inflight, set()).add(window.run["id"])
        for run in self.s.claimed.values():
            if run["room_id"] == rid:
                frozen = pending.intersection(json.loads(run["supplement_ids"] or "[]"))
                for seq in frozen.difference(json.loads(run.get("_sent_ids", "[]"))):
                    sending.setdefault(seq, set()).add(run["id"])
        # A new task or an interruption can also be stored as a user_interjection.
        # Withdrawing a supplement must never cancel the task itself.
        sources = {r[0] for r in db.execute("SELECT source_id FROM runs WHERE room_id=? "
                        "AND source_id IN (SELECT value FROM json_each(?))", (rid, json.dumps(list(pending))))}
        sources.add(room["replacement_id"])
        nodes = json.loads(flow["snapshot"])["nodes"] if flow and sending else {}
        for item in report["supplement_deliveries"]:
            if item["id"] in pending:
                item["withdrawable"] = item["id"] not in sources and item["id"] not in sending
                if item["id"] in sending:
                    item["sending"] = True
                    deliveries.mark_sending(db, item, sending[item["id"]], nodes)
        return report

    def withdraw_supplement(self, db, room, seq, data):
        fields(data, ("workflow_run_id",))
        wid = data.get("workflow_run_id")
        if "workflow_run_id" in data and (type(wid) is not int or wid < 1):
            raise ApiError(400, "工作流运行编号无效")
        rid = room["id"]
        note = db.execute("SELECT superseded_by FROM events WHERE id=? AND room_id=? AND actor='user' "
                          "AND visibility!='private' AND event_type IN ('user_interjection','workflow_seat_note')",
                          (seq, rid)).fetchone()
        if not note:
            raise ApiError(404, "找不到本群的这条补充")
        result = dict(ok=True, seq=seq, withdrawn=True)
        if note[0] and deliveries.is_withdrawal(db, note[0]):
            return result
        state = self.stage_options(db, room)
        if wid != state.get("workflow_run_id"):
            raise ApiError(409, "当前运行已变化，请刷新后核对投递状态")
        item = next((m for m in state["supplement_deliveries"] if m["id"] == seq), {})
        if item.get("sending"):
            raise ApiError(409, "补充正在发送，无法拦回，请等待投递回执")
        if not item.get("withdrawable"):
            raise ApiError(409, "这条消息已发出、已被替代或属于任务本身，没有可撤回的投递")
        if state.get("workflow_status") == "waiting_human" or not wid and room["phase"] == "paused":
            # Commit the paused preview before withdrawing the last item, or an
            # older discarded note would silently become the latest one again.
            floor = json.loads(self.s.workflows.active(db, rid)["snapshot"])["input_cutoff"] if wid else room["contract_id"]
            deliveries.keep_latest(db, rid, floor)
        marker = tagged(db, rid, "progress", "system", f"已撤回 #{seq} 的待发补充，已发出的请求不受影响",
                        event_type="supplement_withdrawn", refs=[seq])
        db.execute("UPDATE events SET superseded_by=? WHERE id=? AND room_id=?", (marker, seq, rid))
        return result

    def input(self, db, room, data, *, forward=None):
        rid = room["id"]
        ids = data.get("attachment_ids", [])
        text, key = data.get("text", ""), data.get("client_request_id", data.get("client_id"))
        if (
            not isinstance(text, str)
            or len(text.strip()) > 12000 or not text.strip() and not ids
            or not isinstance(key, str)
            or not 0 < len(key) <= 128
        ):
            raise ApiError(400, "需要正文和 client_request_id")
        text = text.strip()
        mode, targets = data.get("mode", "soft"), data.get("targets", [])
        contact = data.get("task") == "liaison"
        resume = data.get("resume_task_id")
        continuation = data.get("continuation")
        if not contact and mode != "note" and not targets and not forward:
            targets = addressed_seats(db, rid, text)
        vis = data.get("visibility", "directed" if targets or contact else "public")
        refs = data.get("refs", [])
        cfg = data.get("overrides", {})
        if (
            mode not in ("soft", "interrupt", "note")
            or vis not in ("public", "private", "directed")
            or not isinstance(targets, list)
            or not all(isinstance(x, str) for x in targets)
            or len(set(targets)) != len(targets)
            or vis == "private"
            and len(targets) != 1
            or vis == "directed"
            and not (targets or contact)
            or contact and (vis != "directed" or mode != "soft" or len(targets) > 1 or forward or "review_run_id" in data)
            or "resume_task_id" in data and (type(resume) is not int or resume <= 0 or mode != "soft"
                or vis != "public" or targets or forward or data.get("task") or "review_run_id" in data)
            or "continuation" in data and (not isinstance(continuation, str) or not continuation or mode != "soft"
                or vis != "public" or targets or forward or data.get("task") or "review_run_id" in data or resume)
            or not isinstance(cfg, dict)
            or not isinstance(refs, list)
            or not all(type(x) is int and x > 0 for x in refs)
        ):
            raise ApiError(400, "插话模式、收件人或引用格式无效")
        if cfg:
            self.sources.validate_options(cfg)
        task_key = ("continue", continuation) if continuation else ("resume", resume) if resume else data.get("task")
        signature = input_fingerprint(text, mode, targets, vis, cfg, refs, task_key, ids, forward)
        prior = db.execute(
            "SELECT id,kind,text,request_hash,event_type,superseded_by FROM events WHERE room_id=? AND client_id=?", (rid, key)
        ).fetchone()
        if prior:
            plain_replay = (not ids and forward is None and prior["request_hash"] is None and prior["kind"] == "user" and prior["text"] == text
                            and (mode, targets, vis, cfg, refs) == ("soft", [], "public", {}, []))
            if prior["request_hash"] != signature and not plain_replay:
                raise ApiError(409, "消息 ID 已用于其他请求")
            if prior["superseded_by"] is not None:
                if deliveries.is_withdrawal(db, prior["superseded_by"]):
                    return dict(ok=True, seq=prior["id"], delivery="withdrawn", status_text="已撤回，不会自动重发")
                return dict(ok=True, seq=prior["id"], delivery="superseded", status_text="仅保留记录，未重发")
            if prior["event_type"] == "user_prompt":
                started = db.execute("SELECT id FROM workflow_runs WHERE room_id=? AND request_id=?",
                                     (rid, f"group-{prior['id']}")).fetchone()
                if started:
                    return dict(ok=True, seq=prior["id"], workflow_run_id=started[0])
            if prior["event_type"] in ("user_interjection", "workflow_seat_note"):
                flow = self.s.workflows.active(db, rid) or self.s.workflows.completed(db, room)
                if flow and prior["id"] > json.loads(flow["snapshot"])["input_cutoff"]:
                    pending = any(m["id"] == prior["id"] for m in deliveries.workflow_pending(db, flow["id"]))
                    return dict(ok=True, seq=prior["id"], workflow_run_id=flow["id"],
                                delivery="pending" if pending else "delivered")
            if prior["event_type"] == "user_interjection" and room["contract_id"] and prior["id"] > room["contract_id"]:
                pending = any(m["id"] == prior["id"] for m in pending_supplements(db, room))
                return dict(ok=True, seq=prior["id"], delivery_status="received" if pending else "delivered",
                            status_text="补充已保存，待带入下一次请求" if pending else "已送达")
            return dict(ok=True, seq=prior["id"])
        if resume and self.s.workflows.resumable_task(db, self.s.workflows.active(db, rid)) != resume:
            raise ApiError(409, "工作流停点已变化，请刷新后再发送")
        choice = None
        if continuation:
            choice = next((a for a in self.stage_options(db, room)["continuations"] if a["token"] == continuation), None)
            if not choice:
                raise ApiError(409, "当前步骤已变化，请确认新的发送位置")
        participants = seats(db, rid)
        members = {s["id"] for s in participants}
        if contact:
            chosen = coordination.liaison(room, participants)
            if not chosen or targets and targets != [chosen]:
                raise ApiError(409, "对接人已变更，请重新选择收件人")
            targets = [chosen]
            cfg = dict(cfg, _liaison=True)
            if room["liaison_edit_seat"] == chosen:
                cfg["_liaison_edit"] = True
        if any(i not in members for i in targets):
            raise ApiError(400, "收件人不在本群")
        for ref in refs:
            found = db.execute(
                "SELECT visibility,targets FROM events WHERE room_id=? AND id=?", (rid, ref)
            ).fetchone()
            if not found or found[0] == "private" and (vis != "private" or json.loads(found[1]) != targets):
                raise ApiError(400, "消息引用超出可见范围")
        if not ids and not forward and mode == "soft" and text and text.split(maxsplit=1)[0] in CHAT_ACTIONS:
            return self.chat_action(db, room, text, targets, vis, key, signature)
        if targets:
            task = "direct" if contact else data.get("task", "direct")
            flow = self.s.workflows.active(db, rid)
            if flow and mode == "soft" and vis != "private" and task in ("write", "review"):
                source = tagged(db, rid, "command", "user", text, event_type="workflow_seat_note",
                                visibility=vis, targets=targets, key=key, fingerprint=signature, refs=refs)
                if ids:
                    media.bind(db, rid, source, ids, ids if forward else ())
                return dict(ok=True, seq=source, workflow_run_id=flow["id"], delivery="pending")
            if flow and (len(targets) != 1 or vis == "private"):
                raise ApiError(409, "工作流内的公开定向对话需要点名一个席位")
            if not flow and task in ("write", "review") and self.s.workflows.completed(db, room) and vis != "private":
                task = "direct"
            if (
                task not in ("direct", "review", "write")
                or mode != "soft"
                or (
                    task != "direct"
                    and (
                        vis == "private"
                        or len(targets) != 1
                        or not room["contract_id"]
                        or room["phase"] not in ("ready", "paused", "done")
                    )
                )
            ):
                raise ApiError(409, "定向写入或审查需要已冻结定稿和空闲的执行阶段")
            if task != "direct" and code_task_active(db, rid):
                raise ApiError(409, "当前已有代码任务")
            source = tagged(
                db,
                rid,
                "whisper" if vis == "private" else "command",
                "user",
                text,
                event_type="liaison_question" if contact else "user_command",
                visibility=vis,
                targets=targets,
                key=key,
                fingerprint=signature,
                refs=refs,
            )
            if ids:
                media.bind(db, rid, source, ids, ids if forward else ())
            if task == "write" and room["phase"] == "paused":
                cfg = dict(cfg, _side_assignment=True)
            if contact:
                if room["title"] == "新题目":
                    db.execute("UPDATE rooms SET title=? WHERE id=?", (" ".join(text.split())[:42] or "附件", rid))
                liaison.bind_question(db, rid, chosen, source, flow or self.s.workflows.completed(db, room))
                window = self.live_turns.get((rid, chosen))
                if window and not ids and not refs and not data.get("overrides") and window.offer(db, source):
                    return dict(ok=True, seq=source)
            for pid in targets:
                if (not contact and task == "direct" and vis != "private" and not cfg
                        and liaison.offer_mention(self, db, rid, pid, source)):
                    continue
                enqueue(
                    db,
                    rid,
                    pid,
                    {"write": "single", "review": "direct_review"}.get(task, task),
                    source,
                    source,
                    visibility=vis,
                    params=cfg,
                )
        else:
            if vis != "public":
                raise ApiError(400, "全群插话应公开")
            followup = text in WORKFLOW_FOLLOWUPS and self.s.workflows.completed(db, room)
            revision = choice.get("canvas_revision") if choice else None
            if mode == "soft" and not choice and not resume and not followup:
                revision = self.s.workflows.start_revision(db, room)
            source = tagged(
                db,
                rid,
                "note" if mode == "note" else "user",
                "user",
                text,
                event_type=(
                    "user_note"
                    if mode == "note"
                    else "user_interjection" if room["phase"] != "intake" and not revision else "user_prompt"
                ),
                key=key,
                fingerprint=signature,
                refs=refs,
            )
            if ids:
                media.bind(db, rid, source, ids, ids if forward else ())
            if mode == "note":
                return dict(ok=True, seq=source)
            if room["title"] == "新题目":
                db.execute("UPDATE rooms SET title=? WHERE id=?", (" ".join(text.split())[:42] or "附件", rid))
            if choice and not revision:
                return self.continue_group(db, room, choice, source, text, cfg)
            if flow := self.s.workflows.active(db, rid):
                # A bare legacy command resumes the existing request. It must
                # never displace the last actual supplement or its attachment.
                command = mode == "soft" and text == "继续" and not (ids or refs) and flow["status"] == "waiting_human"
                if command:
                    db.execute("UPDATE events SET event_type='workflow_resume' WHERE id=?", (source,))
                else:
                    deliveries.bind_workflow_owner(db, flow, source)
                    if flow["status"] != "running":
                        deliveries.keep_latest(db, rid, json.loads(flow["snapshot"])["input_cutoff"])
                if resume:
                    result = self.s.workflows.action(db, rid, flow["id"], dict(request_id=f"supplement-{source}",
                        entry_id=flow["current_entry_id"], action="resume"))
                    return dict(ok=True, seq=source, workflow_run_id=flow["id"], delivery="pending",
                                resumed=result["status"] == "running")
                if mode == "interrupt":
                    self.s.workflows.action(db, rid, flow["id"], dict(request_id="message-" + key,
                        entry_id=flow["current_entry_id"], action="pause"))
                elif command:
                    try:
                        self.s.workflows.action(db, rid, flow["id"], dict(request_id="message-" + key,
                            entry_id=flow["current_entry_id"], action="resume"))
                    except ApiError as exc:
                        if exc.code != 409:
                            raise
                        return dict(ok=True, seq=source, workflow_run_id=flow["id"], delivery="pending", status_text=str(exc))
                elif flow["status"] == "running" and not refs:
                    self.offer_supplement(db, rid, source, flow)
                return dict(ok=True, seq=source, workflow_run_id=flow["id"], delivery="pending")
            if revision:
                # The new event owns the attachment and the text. Include it once,
                # instead of inheriting an earlier contract or copying its body.
                try:
                    started = self.s.workflows.start(db, room, dict(request_id=f"group-{source}", revision=revision,
                                                                    refs=list(dict.fromkeys([source, *refs]))))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from None
                return dict(ok=True, seq=source, workflow_run_id=started["id"])
            if (flow := self.s.workflows.completed(db, room)) and (flow["revision"] or followup):
                destination = self.s.workflows.followup(db, flow, text, source=source,
                                                        target="current" if text == "继续" else "smart")
                return dict(ok=True, workflow_run_id=flow["id"], **destination)
            board = current_round(db, rid)
            if mode == "soft" and not refs and (board or room["phase"] in STAGES or room["phase"] in DISCUSSION_ROLES):
                self.offer_supplement(db, rid, source, None)
            if board and mode == "interrupt":
                db.execute("UPDATE rooms SET replacement_id=? WHERE id=?", (source, rid))
                db.execute("UPDATE discussion_rounds SET status='interrupting' WHERE id=?", (board["id"],))
                for run in rows(
                    db,
                    "SELECT * FROM runs WHERE round_id=? AND status IN ('queued','running','stopping','waiting_user')",
                    (board["id"],),
                ):
                    self.cancel(db, run, "restart")
                self.advance_board(db, board["id"])
            elif mode == "interrupt" and (room["phase"] in WRITE + ("review",) or room["replacement_id"]):
                db.execute("UPDATE rooms SET replacement_id=?,phase='stopping' WHERE id=?", (source, rid))
                for run in rows(db, "SELECT * FROM runs WHERE room_id=? AND visibility!='private' "
                                "AND role IN ('backend','review','frontend','single','worktree') "
                                "AND status IN ('queued','running','stopping','waiting_user')", (rid,)):
                    self.cancel(db, run, "replace")
                self.start_replacement(db, rid)
            elif mode == "soft" and room["contract_id"] and room["phase"] in (*STAGES, "ready", "paused", "handoff", "stopping", "merge_conflict"):
                owner = current_stage_run(db, room)
                if owner:
                    db.execute("UPDATE events SET owner_run_id=? WHERE id=?", (owner["id"], source))
                return dict(ok=True, seq=source, delivery_status="received", status_text="补充已保存，待带入下一次请求")
            elif not board and room["phase"] not in (
                "backend",
                "frontend",
                "review",
                "single",
                "worktree",
                "paused",
                "stopping",
                "merge_conflict",
                "handoff",
            ):
                if room["phase"] in ("awaiting_approval", "scope_review") and mode == "soft":
                    proposal = db.execute(
                        "SELECT version,user_addendum FROM proposals WHERE room_id=? AND status='pending'", (rid,)
                    ).fetchone()
                    if proposal is None:
                        raise ApiError(409, "方案已更新，请刷新后补充")
                    db.execute("UPDATE events SET kind='note',event_type='proposal_addendum',proposal_version=? WHERE id=?",
                               (proposal["version"], source))
                    return dict(ok=True, seq=source)
                if room["phase"] == "scope_review":
                    for run in db.execute("SELECT * FROM runs WHERE room_id=? AND role='scope_review' "
                                          "AND status IN ('queued','running','stopping','waiting_user')", (rid,)).fetchall():
                        self.cancel(db, run, "restart")
                self.cancel_alignment(db, rid)
                db.execute("UPDATE proposals SET status='superseded' WHERE room_id=? AND status='pending'", (rid,))
                self.s.reset_plan(db, rid)
                self.start(db, self.s.find(db, rid), source)
        return dict(ok=True, seq=source)

    def chat_action(self, db, room, text, targets, visibility, key, signature):
        rid = room["id"]
        command, *args = text.split(maxsplit=1)
        arg = args[0] if args else ""
        if command == "/回答":
            match = re.fullmatch(r"#([0-9]{1,18})\s+(.+)", arg, re.S)
            if not match:
                raise ApiError(400, "用法：/回答 #问题编号 你的回答")
            question = int(match[1])
            event = db.execute("SELECT actor,visibility FROM events WHERE room_id=? AND id=? AND event_type IN ('agent_question','native_approval')",
                               (rid, question)).fetchone()
            if (not event or (event["visibility"] == "private") != (visibility == "private")
                    or targets and targets != [event["actor"]]):
                raise ApiError(404, "当前对话中找不到该问题")
            result = self.answer(db, room, event["actor"], question, {"text": match[2]}, key=key, signature=signature)
            return dict(ok=True, **result)
        if visibility != "public" or targets:
            raise ApiError(400, "请在全群输入框发送这个设置命令")
        if command == "/权限":
            receipt = "工具权限由各席位的原生客户端管理。在成员卡点「原生权限」可按项目或席位设置。「/原生权限 @席位」打开客户端配置文件。"
        elif command == "/原生权限":
            if not (match := re.fullmatch(r"@([\w.-]+)", arg)):
                raise ApiError(400, "用法：/原生权限 @席位ID")
            result = self.open_native_settings(db, room, match[1])
            receipt = f"已打开 @{match[1]} 的原生配置 · {result['path']}"
        else:
            match = re.fullmatch(r"v([0-9]{1,18})\s+(.+)", arg, re.S)
            if not match:
                raise ApiError(400, "用法：/附言 v版本号 用户补充")
            version, note = int(match[1]), match[2].strip()
            self.pending_proposal(db, room, version)
            db.execute("UPDATE proposals SET user_addendum=? WHERE room_id=? AND version=?", (note, rid, version))
            receipt = f"已保存方案 v{version} 的拍板附言 · {note}"
        seq = tagged(db, rid, "control", "user", receipt, key=key, fingerprint=signature)
        return {"ok": True, "seq": seq}

    def start_replacement(self, db, rid):
        room = self.s.find(db, rid)
        if not room["replacement_id"] or db.execute("SELECT 1 FROM runs WHERE room_id=? AND disposition='replace' "
                                                   "AND status='stopping'", (rid,)).fetchone():
            return
        db.execute("UPDATE rooms SET replacement_id=NULL WHERE id=?", (rid,))
        self.s.reset_plan(db, rid)
        self.start(db, self.s.find(db, rid), room["replacement_id"])

    def refresh_summary(self, db, room, proposal):
        board = db.execute("SELECT * FROM discussion_rounds WHERE id=?", (proposal["round_id"],)).fetchone()
        rid = room["id"]
        db.execute("UPDATE proposals SET status='superseded' WHERE room_id=? AND version=?", (rid, proposal["version"]))
        if proposal["approval_text"] or proposal["user_addendum"]:
            tagged(db, rid, "decision", "user", "\n".join(filter(None, (proposal["approval_text"], proposal["user_addendum"]))),
                   event_type="approval_note", refs=[proposal["event_id"]])
        db.execute("UPDATE discussion_rounds SET status='synthesizing' WHERE id=?", (board["id"],))
        db.execute("UPDATE rooms SET phase='synthesizing' WHERE id=?", (rid,))
        enqueue(db, rid, config(room)["assignments"]["synthesis"], "summary", board["source_id"], latest(db, rid), board=board["id"])

    def participant(self, db, room, pid):
        r = db.execute(
            "SELECT * FROM chat_participants WHERE room_id=? AND id=? AND removed=0", (room["id"], pid)
        ).fetchone()
        if not r:
            raise ApiError(404, "该席位不在本群")
        return dict(r)

    def ask_native(self, run, request, cancel):
        pid = run.get("participant_id") or run["actor"]
        rid, visibility = run["room_id"], run.get("visibility") or "public"
        labels = [drivers._diagnostic(str(label), limit=None) for label in request["options"]]
        detail = drivers._diagnostic(request["detail"], limit=None)
        options = "\n".join(f"{i}. {label}" for i, label in enumerate(labels, 1))
        with self.s.condition:
            if cancel.is_set():
                raise InterruptedError("本轮已取消")
            with self.s.tx() as db:
                qid = tagged(db, rid, "whisper" if visibility == "private" else "message", pid, "",
                             event_type="native_approval", run_id=run["id"], visibility=visibility, targets=[pid])
                db.execute("UPDATE events SET text=? WHERE id=?",
                           (f"原生客户端请求确认 · {detail}\n{options}\n回复 /回答 #{qid} 选项编号", qid))
            self.native_approvals[qid] = dict(detail=detail, options=labels)
            try:
                while not cancel.is_set() and not self.s.stop.is_set():
                    if not request["connected"]():
                        raise RuntimeError("原生客户端已断开，本次确认已失效")
                    row = self.s.db.execute("SELECT text FROM events WHERE room_id=? AND event_type='native_approval_answer' "
                                            "AND refs=?", (rid, json.dumps([qid]))).fetchone()
                    if row:
                        return int(row["text"]) - 1
                    self.s.condition.wait(0.5)
                raise InterruptedError("本轮已取消，原生确认已失效")
            finally:
                self.native_approvals.pop(qid, None)

    def answer(self, db, room, pid, question, data, *, key=None, signature=None):
        fields(data, ("text",))
        text = data.get("text")
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 12000:
            raise ApiError(400, "请填写 12000 字以内的回答")
        run = db.execute("SELECT r.*,e.event_type AS question_kind FROM events e JOIN runs r ON r.id=e.run_id WHERE e.room_id=? "
                         "AND e.actor=? AND e.id=? AND e.event_type IN ('agent_question','native_approval')",
                         (room["id"], pid, question)).fetchone()
        if not run:
            raise ApiError(404, "找不到该席位的问题")
        if run["question_kind"] == "native_approval":
            previous = db.execute("SELECT id,text FROM events WHERE room_id=? AND event_type='native_approval_answer' AND refs=?",
                                  (room["id"], json.dumps([question]))).fetchone()
            choice = text.strip()
            if previous and previous["text"] == choice:
                return {"seq": previous["id"], "run_id": run["id"]}
            if previous or run["status"] != "running" or question not in self.native_approvals:
                raise ApiError(409, "原生确认已结束")
            if not re.fullmatch(r"[1-9][0-9]{0,3}", choice) or int(choice) > len(self.native_approvals[question]["options"]):
                raise ApiError(400, "请输入原生确认中列出的选项编号")
            seq = tagged(db, room["id"], "control", "user", choice, event_type="native_approval_answer", run_id=run["id"],
                         visibility=run["visibility"], targets=[pid], refs=[question], key=key, fingerprint=signature)
            return {"seq": seq, "run_id": run["id"]}
        peers = db.execute("SELECT * FROM runs WHERE room_id=? AND question_id=? AND status='waiting_user' ORDER BY id",
                           (room["id"], question)).fetchall()
        if run["status"] != "waiting_user" and not peers:
            previous = db.execute("SELECT id,text FROM events WHERE room_id=? AND event_type='question_answer' "
                                  "AND refs=?", (room["id"], json.dumps([question]))).fetchone()
            if previous and previous["text"] == text.strip():
                if key:
                    seq = tagged(db, room["id"], "control", "user", f"已回答 #{question}", visibility=run["visibility"],
                                 targets=[pid], refs=[question], key=key, fingerprint=signature)
                    return {"seq": seq}
                return {"seq": previous["id"]}
            raise ApiError(409, "该提问已处理或任务已停止")
        channel = "whisper" if run["visibility"] == "private" else "command" if run["participant_id"] else "user"
        params = json.loads(run["params"])
        if params.get("_classic_turn"):
            channel = "user"
        version = params.get("_proposal_version") if run["role"] == "alignment" else None
        if version:
            self.pending_proposal(db, room, version)
        answer = tagged(db, room["id"], channel, "user",
                        text.strip(), event_type="question_answer", visibility=run["visibility"], targets=[pid], refs=[question],
                        key=key, fingerprint=signature, version=version)
        resumed = []
        for r in peers or [run]:
            db.execute("UPDATE runs SET status='answered' WHERE id=?", (r["id"],))
            if not r["participant_id"]:
                self.s.enqueue(db, room["id"], r["role"], r["source_id"], r["baseline"], retry_of=r["id"])
                resumed.append(db.execute("SELECT id FROM runs WHERE retry_of=?", (r["id"],)).fetchone()[0])
                continue
            params = json.loads(r["params"])
            params["_answers"] = [*params.get("_answers", []), question, answer]
            next_id = enqueue(db, room["id"], r["participant_id"], r["role"], r["source_id"], r["cutoff"], board=r["round_id"],
                              visibility=r["visibility"], params=params, retry=r["id"], baseline=r["baseline"], supplements=r["supplement_ids"])
            db.execute("UPDATE runs SET stage_no=? WHERE id=?", (r["stage_no"], next_id))
            resumed.append(next_id)
        return {"seq": answer, "run_id": resumed[0], "run_ids": resumed}

    @staticmethod
    def seat_rows(db, rid, pid=None):
        query = ("SELECT s.*,coalesce((SELECT r.status FROM runs r WHERE r.room_id=s.room_id "
                 "AND coalesce(r.participant_id,r.actor)=s.id AND r.visibility!='private' "
                 "ORDER BY r.id DESC LIMIT 1),'idle') AS status "
                 "FROM chat_participants s WHERE s.room_id=? AND s.removed=0")
        if pid:
            return rows(db, query + " AND s.id=?", (rid, pid))
        return rows(db, query + " ORDER BY s.rowid", (rid,))

    def participant_views(self, db, room, pid=None):
        rid = room["id"]
        result = self.seat_rows(db, rid, pid)
        if pid and not result:
            raise ApiError(404, "该席位不在本群")
        layers = dict(db.execute("SELECT agent_id,overrides FROM agent_project_settings WHERE project_id=?",
                                 (room["project_id"],)))
        profiles = {}
        for m in result:
            m["overrides"] = json.loads(m["overrides"])
            aid = m["agent_id"]
            if aid in chat_index.ACTORS:
                if aid not in profiles:
                    profiles[aid] = self.s.workbench.member_settings(room["project_id"], aid, rid)
                aid = profiles[aid][0]["agent_id"]
            m["project_agent_id"] = aid
            m["project_overrides"] = json.loads(layers[aid]) if aid in layers else {}
        return result, profiles

    def seat(self, db, room, method, pid, data):
        rid = room["id"]
        if method == "GET":
            result, _ = self.participant_views(db, room, pid)
            return {"participants": result} if not pid else result[0]
        fields(data, ("id", "agent_id", "display_tag", "in_discussion", "overrides", "role_in_chat"))
        if method == "POST":
            pid = data.get("id", uuid.uuid4().hex[:12])
            if not isinstance(pid, str) or not re.fullmatch(r"[\w.-]{1,60}", pid) or pid in ("system", "user"):
                raise ApiError(400, "席位 ID 需要字母、数字、点、横线或下划线")
            if db.execute("SELECT 1 FROM chat_participants WHERE room_id=? AND id=?", (rid, pid)).fetchone():
                raise ApiError(409, "席位 ID 已使用")
            self.sources.one("agents", data.get("agent_id"))
            db.execute(
                "INSERT INTO chat_participants(room_id,id,agent_id,display_tag) VALUES(?,?,?,?)",
                (rid, pid, data["agent_id"], pid),
            )
        m = self.participant(db, room, pid)
        cfg = config(room)
        board = current_round(db, rid)
        if method == "DELETE":
            if (
                pid in cfg["assignments"].values()
                or pid in cfg["writers"]
                or any(step["seat"] == pid for step in cfg.get("steps", []))
                or (room["contract_id"] and room["phase"] != "done" and
                    any(step["seat"] == pid for step in assigned_plan(db, room, cfg)))
            ):
                raise ApiError(409, "请先为该席位负责的阶段指定接替成员")
            if db.execute(
                "SELECT 1 FROM runs WHERE room_id=? AND coalesce(participant_id,actor)=? AND status IN "
                "('queued','running','stopping','waiting_user')",
                (rid, pid),
            ).fetchone():
                raise ApiError(409, "请先停止该席位当前任务")
            db.execute(
                "UPDATE chat_participants SET removed=1,in_discussion=0 WHERE room_id=? AND id=?", (rid, pid)
            )
            db.execute("UPDATE rooms SET liaison_id=nullif(liaison_id,?),liaison_edit_seat=nullif(liaison_edit_seat,?) "
                       "WHERE id=?", (pid, pid, rid))
            patch = {"order": [i for i in cfg["order"] if i != pid]}
            if any(pid in group for group in cfg["fallback_seats"].values()):
                patch["fallback_seats"] = {role: [i for i in group if i != pid] for role, group in cfg["fallback_seats"].items()}
            self.settings(db, room, patch)
            return {"removed": True}
        aid = data.get("agent_id", m["agent_id"])
        self.sources.one("agents", aid)
        changing = aid != m["agent_id"]
        if (
            changing
            and db.execute(
                "SELECT 1 FROM runs WHERE room_id=? AND coalesce(participant_id,actor)=? AND status IN ('running','stopping','waiting_user')",
                (rid, pid),
            ).fetchone()
        ):
            raise ApiError(409, "请在当前发言结束后更换该席位成员")
        overrides = data.get("overrides", {})
        if not isinstance(overrides, dict):
            raise ApiError(400, "席位覆盖需要对象")
        self.sources.validate_options(overrides)
        selected = data.get("in_discussion", bool(m["in_discussion"]))
        description = data.get("role_in_chat", m["role_in_chat"])
        if not isinstance(description, str) or len(description) > 4000:
            raise ApiError(400, "席位职责说明限 4000 字")
        db.execute("UPDATE chat_participants SET role_in_chat=? WHERE room_id=? AND id=?", (description, rid, pid))
        if type(selected) is not bool:
            raise ApiError(400, "in_discussion 需要布尔值")
        db.execute(
            "UPDATE chat_participants SET agent_id=?,display_tag=?,in_discussion=?,overrides=? WHERE room_id=? AND id=?",
            (
                aid,
                label(data.get("display_tag", m["display_tag"]), "席位标签"),
                selected,
                json.dumps(
                    {k: v for k, v in dict(json.loads(m["overrides"]), **overrides).items() if v is not None}
                ),
                rid,
                pid,
            ),
        )
        order = list(cfg["order"])
        if selected and pid not in order:
            order.append(pid)
        if not selected and pid in order:
            order.remove(pid)
        if changing and pid == room["liaison_edit_seat"]:
            db.execute("UPDATE rooms SET liaison_edit_seat=NULL WHERE id=?", (rid,))
        if order != cfg["order"] or changing or method == "POST":
            self.settings(db, room, {"order": order})
        if "provider_id" in overrides:
            self.effective(db, room, self.participant(db, room, pid), {})
        if board and m["in_discussion"] and not selected:
            turn = db.execute(
                "SELECT id FROM runs WHERE room_id=? AND round_id=? AND participant_id=? AND role IN ('idea','critique','judge') "
                "ORDER BY id DESC LIMIT 1",
                (rid, board["id"], pid),
            ).fetchone()
            if turn:
                self.member_action(db, room, pid, "skip", {"run_id": turn[0]}, optional=True)
        return self.seat(db, room, "GET", pid, {})

    def sessions(self, db, room, pid, method, data):
        m = self.participant(db, room, pid)
        channel = data.get("channel", "group")
        if channel not in ("group", "private"):
            raise ApiError(400, "会话频道无效")
        key = pid if channel == "group" else "private:" + pid
        rid = room["id"]
        native_runner = native_account = native_route = None
        legacy = False
        if method == "GET" or data.get("action") == "bind":
            try:
                _, src = self.effective(db, room, m, {})
                native_route, legacy = src["route"], src["legacy"]
                if src["kind"] in ("cli", "local_profile") or src.get("borrow_runner"):
                    native_runner = "antigravity" if src["connection"] == "account" else src["runner"]
                    native_account = src.get("account_id") if src.get("account", {}).get("config_dir") else None
            except (ApiError, OSError, ValueError):
                if method == "POST":
                    raise
        if method == "POST":
            fields(data, ("channel", "action", "name", "native"))
            if db.execute(
                "SELECT 1 FROM runs WHERE room_id=? AND coalesce(participant_id,actor)=? "
                "AND (visibility='private')=? AND status IN ('queued','running','stopping','waiting_user')",
                (rid, pid, channel == "private"),
            ).fetchone():
                raise ApiError(409, "该成员仍有未完成的派发")
            action = data.get("action", "new")
            if action not in ("new", "switch", "rebuild", "bind"):
                raise ApiError(400, "会话操作无效")
            name = label(data.get("name") or ("新聊天-" + uuid.uuid4().hex[:8]), "聊天")
            try:
                chat_index.switch(db, room, (key,), name, action != "switch", latest(db, rid))
            except ValueError as exc:
                raise ApiError(409, str(exc)) from exc
            if action == "bind":
                from backend.agents.agent_sources import native_sessions

                native = data.get("native")
                if db.execute("SELECT 1 FROM rooms r JOIN chats c ON c.room_id=r.id WHERE r.library_deleting=1 AND "
                              "(? IN (c.native,c.account_native) OR EXISTS(SELECT 1 FROM session_routes s WHERE "
                              "s.binding_id=c.id AND s.native=?) OR EXISTS(SELECT 1 FROM native_mirrors m WHERE "
                              "m.binding_id=c.id AND m.native=?)) LIMIT 1", (native, native, native)).fetchone():
                    raise ApiError(409, "该原生会话正在清理，暂时不能绑定")
                if channel != "group" or not any(
                    x["native"] == native
                    and x["runner"] == native_runner and x.get("account_id") == native_account
                    for x in native_sessions(self.s.workspace(rid), [src["account"]] if src.get("account") else [])
                ):
                    raise ApiError(409, "只可绑定当前项目与账号可识别的群聊会话")
                # A native private conversation must never become a public binding, including in another room.
                if db.execute(
                    "SELECT 1 FROM session_routes s JOIN chats c ON c.id=s.binding_id "
                    "WHERE s.native=? AND c.actor LIKE 'private:%'",
                    (native,),
                ).fetchone():
                    raise ApiError(409, "私聊原生会话不能绑定到群聊")
                bid = db.execute(
                    "SELECT id FROM chats WHERE room_id=? AND actor=? AND active=1", (rid, key)
                ).fetchone()[0]
                self.save_native(db, bid, src, native, 0)
        return {
            "native_runner": native_runner,
            "native_account_id": native_account,
            "native_route": native_route,
            "legacy_native": legacy,
            "sessions": [
                dict(
                    r,
                    routes=rows(
                        db, "SELECT route,native,cursor FROM session_routes WHERE binding_id=?", (r["id"],)
                    ),
                )
                for r in db.execute(
                    "SELECT id,name,active,native,account_native FROM chats WHERE room_id=? AND actor=? ORDER BY id",
                    (rid, key),
                )
            ]
        }

    def member_action(self, db, room, pid, action, data, optional=False):
        rid = room["id"]
        run_id = data.get("run_id")
        stage = paused_stage(db, room) if action in ("retry", "skip") else None
        current = stage and stage["seat"] == pid and run_id in (None, stage["run_id"])
        handoff = current and stage["target"] != pid
        if data.get("to") is not None and (not handoff or data["to"] != stage["target"]):
            raise ApiError(409, "阶段或接手席位已变化，请刷新后重试")
        target = stage["target"] if handoff else pid
        self.participant(db, room, target)
        if current:
            run_id = stage["run_id"]
        run = db.execute(
            "SELECT * FROM runs WHERE room_id=? AND coalesce(participant_id,actor)=? AND (? IS NULL OR id=?) "
            "ORDER BY CASE status WHEN 'stopping' THEN 0 WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,id DESC LIMIT 1",
            (rid, pid, run_id, run_id),
        ).fetchone()
        if not run or (not run["participant_id"] and not current):
            if optional:
                return {}
            raise ApiError(409, "该席位没有可操作的派发")
        if run["workflow_entry_id"]:
            if optional:
                return {}
            flow = self.s.workflows.active(db, rid)
            if not flow or flow["current_entry_id"] != run["workflow_entry_id"]:
                raise ApiError(409, "这条工作流派发已结束，可在群里发送新要求")
            entry, _, _, node = self.s.workflows.context(db, run["workflow_entry_id"])
            if not self.s.workflows.current_task(db, entry, node, run):
                raise ApiError(409, "工作流已有新的派发，请查看当前步骤")
            if data.get("overrides"):
                raise ApiError(409, "工作流重试使用当前步骤的配置")
            if action not in ("retry", "stop"):
                raise ApiError(409, "工作流步骤需要选择已配置的出口")
            return self.s.workflows.action(db, rid, flow["id"], dict(request_id=uuid.uuid4().hex,
                entry_id=run["workflow_entry_id"], action="resume" if action == "retry" else "pause"))
        if run["disposition"] == "advance" or room["phase"] == "handoff" and run["role"] in STAGES:
            raise ApiError(409, "该阶段正在交接或已被越过，请查看当前阶段")
        board = current_round(db, rid)
        if action in ("retry", "skip") and db.execute(
            "SELECT 1 FROM runs WHERE room_id=? AND retry_of=?", (rid, run["id"])
        ).fetchone():
            if optional:
                return {}
            raise ApiError(409, "该轮已有后续派发，请查看最新一轮")
        if handoff:
            action = "retry"
        if action == "skip" and run["role"] not in ("idea", "critique", "judge"):
            if optional:
                return {}
            raise ApiError(409, "写入和汇总任务无法以弃权代替完成")
        if action == "retry":
            if pin := json.loads(run["params"]).get("_smart_followup"):
                if handoff or workflow_followup.pending(db, rid):
                    raise ApiError(409, "接续选块仅由本群对接人执行一次，请检查当前派发")
                try:
                    workflow_followup.validate(self.s.workflows, db, run, pin)
                except ValueError as exc:
                    raise ApiError(409, str(exc)) from None
            if keeps_main_stage(run) and code_task_active(db, rid):
                raise ApiError(409, "已有代码任务，请等待退出后重试")
            if (
                run["status"] not in ("failed", "interrupted", "needs_review")
                or run["round_id"]
                and (not board or board["id"] != run["round_id"])
            ):
                raise ApiError(409, "该轮不可重试")
            if run["review_action_required"]:
                raise ApiError(409, "审查要求先修改后端或重新讨论")
            if (run["role"] in ("frontend", "backend", "review") or run["stage_no"] is not None) and not current:
                raise ApiError(409, "该派发已处理或已不属于当前暂停阶段")
            if run["role"] == "alignment":
                params = json.loads(run["params"])
                if self.active_alignment(db, rid):
                    raise ApiError(409, "已有审查对齐任务")
                if params.get("_proposal_version"):
                    self.pending_proposal(db, room, params["_proposal_version"])
                if params.get("_classic_turn") and room["phase"] not in ("intake", "debate"):
                    raise ApiError(409, "原讨论阶段已结束")
            if run["role"] == "scope_review":
                if room["phase"] != "awaiting_approval" or not db.execute(
                    "SELECT 1 FROM proposals p WHERE p.room_id=? AND p.event_id=? AND p.status='pending' "
                    "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.room_id=p.room_id AND r.source_id=p.event_id "
                    "AND r.role='scope_review' AND r.id>?)", (rid, run["source_id"], run["id"]),
                ).fetchone():
                    raise ApiError(409, "该方案已处理或已有范围审查在进行")
                db.execute("UPDATE rooms SET phase='scope_review' WHERE id=?", (rid,))
            overrides = data.get("overrides", {})
            self.sources.validate_options(overrides)
            params = json.loads(run["params"])
            if handoff:
                params = {k: params[k] for k in ("_rework_review_id",) if k in params}
            params.update(overrides)
            new_id = enqueue(
                db,
                rid,
                target,
                run["role"],
                run["source_id"],
                latest(db, rid) if handoff else run["cutoff"],
                board=run["round_id"],
                visibility=run["visibility"],
                params=params,
                retry=run["id"],
                baseline=run["baseline"],
                supplements=run["supplement_ids"],
            )
            prompt = run["prompt"] if not handoff and run["participant_id"] and run["invoked_ms"] else None
            db.execute("UPDATE runs SET prompt=?,stage_no=?,worktree=? WHERE id=?", (prompt, run["stage_no"], run["worktree"], new_id))
            if run["role"] in WRITE + ("review", "intake", "debate", "synthesis") and not keeps_main_stage(run):
                db.execute("UPDATE rooms SET phase=? WHERE id=?", (run["role"], rid))
            if handoff:
                if run["stage_no"] is not None:
                    plan = json.loads(room["execution_plan"])
                    plan[run["stage_no"]]["seat"] = target
                    db.execute("UPDATE rooms SET execution_plan=? WHERE id=?", (json.dumps(plan), rid))
                tagged(db, rid, "handoff", "system",
                       f"{run['role']} · {pid} → {target} · 接手派发 {run['id']}，阅读发言 #{run['source_id']}",
                       run_id=new_id, refs=[run["source_id"]])
                return {"ok": True, "run_id": new_id, "participant_id": target, "retry_of": run["id"]}
        elif run["status"] in ACTIVE + ("waiting_user",):
            self.cancel(db, run, action)
        elif (
            action == "skip"
            and board
            and run["round_id"] == board["id"]
            and run["role"] in ("idea", "critique", "judge")
        ):
            db.execute("UPDATE runs SET status='skipped',marker='abstain' WHERE id=?", (run["id"],))
        elif not optional:
            raise ApiError(409, "该席位没有可停止或跳过的轮次")
        if board:
            self.advance_board(db, board["id"])
        tagged(
            db,
            rid,
            "progress",
            "system",
            f"{pid} · {action}",
            event_type="workflow_status" if json.loads(run["params"]).get("_smart_followup") else "member_status",
            visibility=run["visibility"],
            targets=[pid],
        )
        return {"ok": True}

    def effective(self, db, room, member, once, *, catalog_only=False):
        from backend.agents.agent_sources import merged, read_profile

        wb = self.s.workbench
        a = self.sources.one("agents", member["agent_id"])
        src = dict(a["source_config"], kind=a["source_kind"], runner=a["runner"], agent_id=a["id"])
        native = src["kind"] in ("cli", "local_profile")
        inherited = {}
        if native and a["core"]:
            inherited = wb.settings(room["project_id"], a["runner"], room["id"])
            a = self.sources.one("agents", inherited["agent_id"])
            src.update(a["source_config"], agent_id=a["id"], kind=a["source_kind"], runner=a["runner"])
        if src["kind"] == "acp":
            src["agent_name"] = a["name"]
        profile = {}
        if src.get("follow_source") and src.get("discovered_from"):
            if src["discovered_from"].endswith(".md"):
                profile = read_profile({"path": src["discovered_from"]})
            elif src.get("profile"):
                import tomllib

                with Path(src["discovered_from"]).open("rb") as f:
                    p = tomllib.load(f).get("profiles", {}).get(src["profile"], {})
                profile = {k: p[v] for k, v in (("model", "model"), ("effort", "model_reasoning_effort")) if v in p}
        if "role_prompt" in profile:
            profile["source_role_prompt"] = profile.pop("role_prompt")
        project = db.execute(
            "SELECT overrides FROM agent_project_settings WHERE project_id=? AND agent_id=?",
            (room["project_id"], a["id"]),
        ).fetchone()
        opts = merged(
            {"model": a["model"], "effort": a["effort"], "role_prompt": a["role_prompt"]},
            profile,
            inherited,
            {k: src[k] for k in ("permissions", "tools", "account_id", "provider_id") if k in src},
            src.get("params", {}),
            json.loads(project[0]) if project else {},
            json.loads(member["overrides"]),
            once,
        )
        self.sources.validate_options({k: v for k, v in opts.items() if k in OPTIONS})
        account_id = opts.get("account_id")
        if account_id:
            account = self.sources.one("auth_accounts", account_id)
            if account["runner"] != src["runner"]:
                raise ApiError(400, "账号不属于该运行器")
            src.update(account_id=account_id, account=account)
        if provider_id := opts.get("provider_id"):
            src["provider"] = self.sources.one("providers", provider_id)
            if not src["provider"]["enabled"]:
                raise ApiError(409, "提供方已禁用")
            if native and not src.get("borrow_runner"):
                native = False
                src.update(kind="api", runner="api")
        src["connection"] = (
            "account"
            if src["runner"] == "gemini"
            and (
                src.get("account", {}).get("mode") == "account"
                or src.get("account", {}).get("mode", "default") == "default"
                and wb.gemini_mode == "account"
            )
            else "cli"
        )
        src["route"] = "|".join([a["id"], src["runner"], account_id or "", provider_id or "", src["connection"]])
        src["legacy"] = (
            native
            and a["id"] == member["id"]
            and a["id"] in chat_index.ACTORS
            and (not account_id or src["account"]["mode"] == "default")
            and not provider_id
        )
        opts["permissions"] = "native"
        opts.pop("tools", None)
        if catalog_only:
            return opts, src
        if src["kind"] == "api" and not opts.get("model"):
            raise ApiError(400, "API 成员需选择或手填模型")
        if src.get("provider"):
            if src["kind"] in ("acp", "custom_cli"):
                if src["kind"] != "custom_cli" or src.get("adapter") != "pi":
                    raise ApiError(400, "此客户端不支持工作台 API 覆盖")
                from backend.agents import pi_provider
                pi_provider.validate(src["provider"], opts.get("model"), opts)
                src["pi_data_root"] = str(self.s.root / "pi-sessions")
            proto = src["provider"]["protocol"]
            if (
                opts.get("thinking_budget") is not None
                and proto not in ("anthropic", "gemini_api")
                or opts.get("api")
                and proto != "openai_compatible"
            ):
                raise ApiError(400, "当前协议不支持该参数")
            declared = src["provider"]["models"].get(opts.get("model"), {})
            if declared and opts.get("effort", "auto") not in ("auto", *declared):
                raise ApiError(400, "提供方未声明支持该推理档位")
        if native or src.get("borrow_runner"):
            unsupported = set(opts) & {
                "temperature",
                "top_p",
                "max_tokens",
                "thinking_budget",
                "extra_body",
                "extra_headers",
                "stream",
                "api",
            }
            if unsupported:
                raise ApiError(400, "原生 CLI 不支持这些参数：" + ", ".join(sorted(unsupported)))
        return opts, src

    def claim(self, db, row):
        if row["workflow_entry_id"]:
            return self.s.workflows.claim(db, row)
        row = dict(row)
        room = self.s.find(db, row["room_id"])
        m = self.participant(db, room, row["participant_id"])
        params = json.loads(row["params"])
        opts, src = self.effective(db, room, m, {k: v for k, v in params.items() if not k.startswith("_")})
        if permission := native_modes.effective(db, room, m["id"], src):
            opts["native_permissions"] = permission
        if "_takeover_limits" in params:
            limit_takeover(row["role"], opts, params["_takeover_limits"])
        contact = params.get("_liaison")
        # Resolve edit permission again at dequeue. Neither later opt-in nor a
        # client-supplied model override may authorize an earlier message.
        opts.pop("liaison_edit", None)
        if contact and params.get("_liaison_edit") and row["role"] == "direct" and row["visibility"] == "directed":
            row["liaison_edit_block"] = liaison.edit_blocker(self.s, db, room, row, src, opts)
            if not row["liaison_edit_block"]:
                opts["liaison_edit"] = True
        routes = self.s.workflows.session_routes(db, src) if contact else (src["route"], src["route"])
        bound = contact and liaison.binding(db, row, src, routes)
        if bound:
            bind, native = bound
            registered = True
        else:
            key = ("private:" if row["visibility"] == "private" else "") + m["id"]
            db.execute(
                "INSERT OR IGNORE INTO chats(room_id,actor,name,active) "
                "SELECT ?,?,'初始',1 WHERE NOT EXISTS(SELECT 1 FROM chats WHERE room_id=? AND actor=? AND active=1)",
                (room["id"], key, room["id"], key),
            )
            bind = db.execute(
                "SELECT * FROM chats WHERE room_id=? AND actor=? AND active=1", (room["id"], key)
            ).fetchone()
            route = db.execute(
                "SELECT native FROM session_routes WHERE binding_id=? AND route=?", (bind["id"], src["route"])
            ).fetchone()
            native = route["native"] if route else None
            registered = bool(route)
            if not native and src["legacy"] and row["visibility"] != "private":
                native = bind["account_native" if src["connection"] == "account" else "native"]
        is_api = src["kind"] == "api" and not src.get("borrow_runner")
        # A session id can be registered before a failed turn. Only a successful
        # dispatch in this exact conversation is a reliable read cursor.
        prior = None
        if registered and native and not is_api:
            prior = db.execute("SELECT id,cutoff,supplement_ids,effective_params FROM runs WHERE chat_id=? "
                               "AND (status='completed' OR (? AND status='succeeded' AND marker='workflow' AND participant_id=?)) "
                               "AND json_extract(params,'$._discussion_native')=? "
                               "AND json_extract(params,'$._discussion_route') IN (?,?) ORDER BY id DESC LIMIT 1",
                               (bind["id"], bool(bound), m["id"], native, *routes)).fetchone()
        cursor = prior["cutoff"] if prior else bind["since"]
        opts["context_origin"] = prior["id"] if prior else None
        prepare_retry(db, room, row)
        prompt = row["prompt"]
        selection = params.get("_smart_followup")
        if selection:
            prompt = workflow_followup.prepare(self.s.workflows, db, row, selection, opts)
        elif prompt and row["retry_of"]:
            attempt = db.execute("SELECT supplement_ids,effective_params FROM runs WHERE id=?", (row["retry_of"],)).fetchone()
            row["supplement_ids"] = attempt["supplement_ids"]
            old = json.loads(attempt["effective_params"] or "{}")
            # The cached body can be a delta. Rebuild it against the original
            # cutoff if the conversation changed or it could contain retired text.
            length = old.get("context_length")
            # Regenerate review instructions so retries cannot retain obsolete read requirements.
            if (contact or row["role"] == "review" or old.get("context_origin") != opts["context_origin"]
                    or type(length) is not int or not 0 <= length <= len(prompt)
                    or db.execute("SELECT 1 FROM events WHERE room_id=? AND id>=? AND event_type IN ('user_interjection','workflow_seat_note') "
                                  "AND superseded_by IS NOT NULL LIMIT 1", (room["id"], room["history_floor"] or 0)).fetchone()):
                prompt = None
            else:
                prompt = prompt[length:]
        if carried := params.get("_carry_supplements"):
            row["supplement_ids"] = json.dumps(sorted(set(carried) | set(json.loads(row["supplement_ids"] or "[]"))))
        added = [] if contact else db.execute("SELECT id,text FROM events WHERE room_id=? AND id>? AND visibility!='private' "
                           "AND superseded_by IS NULL "
                           "AND event_type IN ('user_interjection','user_note','question_answer') ORDER BY id",
                           (room["id"], received_through(row))).fetchall()
        if not prompt:
            # Parallel peers share the same board snapshot. Only later user input crosses that boundary.
            exclusive = json.loads(row["params"]).get("_answers", [])
            if row["round_id"]:
                waiting = db.execute("SELECT e.id FROM events e JOIN discussion_rounds b ON b.id=? "
                                     "WHERE e.room_id=b.room_id AND e.visibility='public' AND e.event_type='user_interjection' "
                                     "AND e.superseded_by IS NULL "
                                     "AND e.id>(SELECT min(cutoff) FROM discussion_rounds WHERE room_id=b.room_id AND revision=b.revision) "
                                     "AND NOT EXISTS (SELECT 1 FROM runs r JOIN json_each(r.supplement_ids) s "
                                     "WHERE r.room_id=b.room_id AND r.round_id IS NOT NULL AND s.value=e.id)",
                                     (row["round_id"],))
                exclusive = [*exclusive, *(s[0] for s in waiting)]
            row["supplement_ids"] = json.dumps(sorted({*(r[0] for r in added), *exclusive,
                                                       *json.loads(row["supplement_ids"] or "[]")}))
            prompt, included = board_prompt(db, room, row, m["display_tag"], cursor, prior)
            row["supplement_ids"] = json.dumps(included)
        elif added:
            prompt += "\n此次重试新增的用户补充\n" + "\n".join(f"[user][#{m['id']}] {m['text']}" for m in added)
            row["supplement_ids"] = json.dumps([*json.loads(row["supplement_ids"] or "[]"), *(m["id"] for m in added)])
        if row["visibility"] != "private" and row["role"] in STAGES:
            included = set(json.loads(row["supplement_ids"] or "[]"))
            for note in pending_for_run(db, room, row):
                if note["id"] not in included or note["text"] not in prompt:
                    prompt += f"\n[user][#{note['id']}] {note['text']}"
                included.add(note["id"])
            row["supplement_ids"] = json.dumps(sorted(included))
            handoff = db.execute("SELECT text FROM events WHERE room_id=? AND id=? AND event_type='stage_advance'",
                                 (room["id"], row["source_id"])).fetchone()
            if handoff and handoff[0] not in prompt:
                prompt += "\n用户选择的阶段操作：" + handoff[0]
        previous = json.loads(prior["effective_params"] or "{}") if prior else {}
        opts["role_in_chat"] = m["role_in_chat"]
        context = [] if selection else role_updates(opts, previous)
        if not selection:
            project_sync.append_instructions(context, db, room["project_id"], self.s.workspace(room["id"]),
                                             opts, previous, coding=row["role"] in WRITE or bool(opts.get("liaison_edit")))
        prefix = "\n\n".join(context) + "\n\n" if context else ""
        opts["context_length"] = len(prefix)
        prompt = prefix + prompt
        if row["role"] in WRITE + ("review", "direct_review"):
            db.execute("UPDATE projects SET writer_chat=? WHERE id=?", (room["id"], room["project_id"]))
        client = "antigravity" if src["connection"] == "account" else src["runner"]
        db.execute(
            "UPDATE runs SET status='running',prompt=?,chat_id=?,agent_id=?,model_requested=?,effort_requested=?,native_client=?,"
            "effective_params=?,dispatched_ms=? WHERE id=?",
            (
                prompt,
                bind["id"],
                src["agent_id"],
                opts.get("model"),
                opts.get("effort"),
                client,
                json.dumps({k: v for k, v in opts.items() if k != "sources"}),
                time.time_ns() // 1_000_000,
                row["id"],
            ),
        )
        tagged(
            db,
            room["id"],
            "progress",
            m["id"],
            "正在选择接续步骤" if selection else "已派发 " + row["role"],
            event_type="workflow_status" if selection else "member_status",
            run_id=row["id"],
            visibility=row["visibility"],
            targets=[m["id"]],
        )
        return dict(row, chat_id=bind["id"], source=src, settings=opts, native_client=client, smart_followup=selection,
                    discussion_delta=bool(prior)), prompt, native

    def save_native(self, db, bid, src, native, cursor):
        if (
            native
            and db.execute(
                "SELECT 1 FROM session_routes s JOIN chats c ON c.id=s.binding_id JOIN chats target ON target.id=? "
                "WHERE s.native=? AND s.route=? AND (c.actor LIKE 'private:%')!=(target.actor LIKE 'private:%')",
                (bid, native, src["route"]),
            ).fetchone()
        ):
            raise ValueError("运行器返回了另一个频道的会话 ID，请重建该成员会话")
        db.execute(
            "INSERT INTO session_routes(binding_id,route,native,cursor) VALUES(?,?,?,?) ON CONFLICT(binding_id,route) "
            "DO UPDATE SET native=coalesce(excluded.native,native),cursor=max(cursor,excluded.cursor)",
            (bid, src["route"], native, cursor),
        )
        if native and src["legacy"]:
            column = "account_native" if src["connection"] == "account" else "native"
            db.execute(f"UPDATE chats SET {column}=? WHERE id=?", (native, bid))

    def native_settings(self, run, cwd):
        from backend.agents.agent_sources import profile_env

        src, opts, role = run["source"], run["settings"], run["role"]
        runner = src["runner"]
        if not src.get("borrow_runner") and src["kind"] not in ("cli", "local_profile"):
            return None
        cfg = dict(model=opts.get("model"), effort=opts.get("effort", "auto"), mcp_servers={},
                   workflow_step=bool(run.get("workflow_entry_id")))
        if opts.get("native_permissions"):
            cfg["native_permissions"] = opts["native_permissions"]
        if src.get("profile") and src.get("follow_source"):
            cfg["profile"] = src["profile"]
        if src.get("extension"):
            if src["connection"] == "account":
                raise ValueError("Gemini CLI 扩展需要使用 Gemini CLI 账号 Profile")
            cfg["extension"] = src["extension"]
        if src.get("borrow_runner"):
            p = src["provider"]
            key = model_providers.secret(p.get("secret_ref"))
            cfg["borrow_url"] = p["base_url"] + model_providers.prefix(p)
            cfg["process_env"] = (
                {
                    "ANTHROPIC_BASE_URL": p["base_url"].removesuffix("/v1"),
                    "ANTHROPIC_AUTH_TOKEN": key or "local",
                    "ANTHROPIC_API_KEY": None,
                    "CLAUDE_CODE_OAUTH_TOKEN": None,
                }
                if runner == "claude"
                else {"ROOM_PROVIDER_KEY": key or "local"}
            )
            cfg["native_effort"] = None if cfg["effort"] == "auto" else cfg["effort"]
        elif src.get("account") and src["account"]["mode"] != "default":
            a = src["account"]
            if src["connection"] == "account":
                # A queued turn may predate the result of the startup quota check.
                with self.s.condition:
                    a = self.sources.one("auth_accounts", a["id"])
            if not a.get("dispatch_ready", a["status"] == "logged_in"):
                raise RuntimeError(a["detail"] or f"请在 Agent 中心检查 {a['client_name']} 登录状态。")
            cfg["process_env"] = profile_env(a)
            cfg["connection_mode"] = src["connection"]
            if src["connection"] == "account":
                cfg["model"], cfg["native_effort"] = antigravity.turn_selection(
                    cfg["model"], cfg["effort"], a["models"])
            else:
                choices = a["models"].get(cfg["model"], {})
                if cfg["effort"] != "auto" and cfg["effort"] not in choices:
                    raise ValueError("该账号未声明此强度")
                cfg["native_effort"] = choices.get(cfg["effort"])
            if runner == "gemini" and cfg["native_effort"] and src["connection"] != "account":
                project_sync.prepare(cwd, runner, {}, {cfg["model"]: {cfg["effort"]: cfg["native_effort"]}}, {})
        else:
            info = self.s.workbench.turn_login(runner)
            ready = (info["installed"] and info["login"] in runner_catalog.READY_LOGINS
                     and info["cli_status"] != "blocked" and not info.get("reauth_pending"))
            if src["connection"] == "account":
                ready = antigravity.can_dispatch(info["login"], info["cli_status"], info["installed"],
                                                 info.get("login_pending") or info.get("reauth_pending"))
            if not ready:
                raise RuntimeError(info.get("cli_detail") or "当前账号尚未可用，请检查登录")
            if src["connection"] == "account":
                cfg["connection_mode"] = "account"
            self.s.workbench.prepare_turn_model(runner, cfg, cwd)
        if cfg.get("connection_mode") == "account":
            with self.s.condition:
                pid = self.s.find(self.s.db, run["room_id"])["project_id"]
                cfg["native_project_id"] = self.s.workbench.native_project_id(pid)
        if "mcp" in opts:
            with self.s.condition:
                servers = json.loads(
                    self.s.workbench._project(self.s.find(self.s.db, run["room_id"])["project_id"])["mcp_servers"]
                )
            if any(name not in servers for name in opts["mcp"]):
                raise ValueError("项目未注册该 MCP")
            cfg["mcp_servers"] = {name: servers[name] for name in opts["mcp"]}
        return cfg

    @contextmanager
    def dispatch(self, run, cwd, cancel, cfg):
        from backend.agents import local_agents

        src, opts = run["source"], run["settings"]
        if cfg is not None:
            with drivers.dispatch_runner(self.s.runner, src["runner"]) as cli:
                yield lambda prompt, native, notify: cli(
                    src["runner"], run["role"], prompt, native, cwd, notify, cancel, settings=cfg
                )
        elif src["kind"] in ("api", "webhook"):
            yield lambda prompt, native, notify: model_providers.generate(
                src["provider"], dict(opts, session_id=native), prompt, notify, cancel
            )
        else:
            with local_agents.dispatch(src, cwd, opts, cancel, role=run["role"]) as send:
                yield send

    def work(self, run, prompt, native, cancel):
        from backend.projects import worktree_runs

        rid, pid, role = run["room_id"], run["participant_id"], run["role"]
        src, opts = run["source"], run["settings"]
        starting_native = native
        mask = dict(visibility=run["visibility"], targets=[pid], run_id=run["id"])
        used_api = src["kind"] in ("api", "webhook") and not src.get("borrow_runner")
        tick = self.s.run_clock(run["id"])
        started = time.monotonic()
        expired = threading.Event()

        def timeout():
            expired.set()
            cancel.set()

        limits = [opts.get("timeout_sec")]
        with self.s.condition:
            room = self.s.find(self.s.db, rid)
            if run["round_id"]:
                limits.append(self.s.db.execute(
                    "SELECT json_extract(config,'$.round_timeout_sec') FROM discussion_rounds WHERE id=?",
                    (run["round_id"],),
                ).fetchone()[0])
        seconds = min((limit for limit in limits if limit is not None), default=None)
        timer = None
        if seconds is not None:
            timer = threading.Timer(seconds, timeout)
            timer.daemon = True
            timer.start()

        def notify(kind, value):
            if kind == "native_approval":
                return self.ask_native(run, value, cancel)
            if kind == "request_sent":
                self.s.record_delivery(run)
                return
            if cancel.is_set() and kind != "process_started" and not terminal_tool_event(kind, value):
                return
            tick(kind, value)
            if kind == "process_started":
                return
            with self.s.tx() as db:
                if kind == "workflow_tool" and run["workflow_entry_id"]:
                    self.s.workflows.tool(db, run, value)
                elif kind == "model":
                    db.execute(
                        "UPDATE runs SET model_used=?,model_source=? WHERE id=?",
                        (value, "api_response" if used_api else "cli_event", run["id"]),
                    )
                elif kind == "native_modes" and src["kind"] == "acp":
                    db.execute("INSERT OR REPLACE INTO acp_mode_catalog(agent_id,modes) VALUES(?,?)",
                               (src["agent_id"], json.dumps(value)))
                elif kind == "session":
                    self.s.library.remember(db, run["chat_id"], src, value, cwd)
                    self.save_native(db, run["chat_id"], src, value, 0)
                elif kind == "usage":
                    old = db.execute("SELECT token_usage FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
                    totals = json.loads(old or "{}")
                    for k, v in value.items():
                        if type(v) is int:
                            totals[k] = totals.get(k, 0) + v
                        elif isinstance(v, dict):
                            totals[k] = v
                    db.execute("UPDATE runs SET token_usage=? WHERE id=?", (json.dumps(totals), run["id"]))
                elif kind == "read":
                    tagged(db, rid, "review_read", pid, Path(value).as_posix(), **mask)
                elif kind in ("tool", "progress", "delta", "reasoning_delta"):
                    tagged(db, rid, kind, pid, value if kind == "tool" else str(value), **mask)

        try:
            cwd = (Path(run["workflow_workspace"]) if run.get("workflow_workspace") else
                   Path(run["worktree"]) if run["worktree"] and role != "worktree" else self.s.workspace(rid))
            if role == "worktree" or run.get("workflow_base"):
                with self.s.tx() as db:
                    baseline = run.get("workflow_base")
                    if baseline:
                        work_id = db.execute("SELECT min(id) FROM runs WHERE workflow_entry_id=? AND participant_id=?",
                                             (run["workflow_entry_id"], run.get("workflow_seat_owner", pid))).fetchone()[0]
                    else:
                        saved = db.execute("SELECT json_extract(params,'$._base') FROM runs WHERE room_id=? AND role='worktree' "
                                           "AND source_id=? AND json_extract(params,'$._base') IS NOT NULL LIMIT 1",
                                           (rid, run["source_id"])).fetchone()
                        if saved:
                            baseline = saved[0]
                        else:
                            baseline = worktree_runs.snapshot(self.s.root, cwd, rid)
                        prior = db.execute("SELECT worktree FROM runs WHERE id=?", (run["retry_of"],)).fetchone()
                        work_id = Path(prior[0]).name if prior and prior[0] else run["id"]
                    cwd, _ = worktree_runs.checkout(self.s.root, cwd, rid, work_id, baseline)
                    db.execute(
                        "UPDATE runs SET worktree=?,params=json_set(params,'$._base',?) WHERE id=?",
                        (str(cwd), baseline, run["id"]),
                    )
            cli_settings = self.native_settings(run, cwd)
            local_history = None
            if self.s.library.store and (cli_settings is None or self.s.runner is drivers.run_agent):
                local_history = session_storage.prepare(self.s, run, native, cli_settings)
            applied_model = cli_settings.get("model") if cli_settings else opts.get("model")
            applied_effort = cli_settings.get("native_effort") if cli_settings else opts.get("effort")
            before = None
            if role in WRITE or opts.get("liaison_edit"):
                before = (json.loads(run["baseline"]) if run["baseline"] and role in WRITE
                          else self.s.file_state(cwd))
                with self.s.tx() as db:
                    db.execute("UPDATE runs SET baseline=? WHERE id=?", (json.dumps(before), run["id"]))
            elif run.get("review_can_finish"):
                # Hash tracked contents outside the transaction. Each seat must
                # approve the same revision, even across pauses and restarts.
                before = self.s.file_state(cwd)
                run["review_digest"] = completion.workspace_digest(before)
            header = prompt
            if role == "worktree":
                header += "\n只在本席位的独立工作树内修改，由工作台合并写回本地项目。不要推送远端或发布。"
            selection = run.get("smart_followup")
            if not selection:
                with self.s.condition:
                    header += coordination.instructions(self.s.db, room, run, service=self.s)
            if not selection and not used_api and not (src["kind"] == "mcp" and src.get("provider")):
                header = skills.inject(header, run.get("workflow_skills", config(room)["skill_injections"]),
                                       self.s.workspace(rid), run, self.s.skill_library)
            if skill_dirs := run.get("_skill_read_dirs"):
                if cli_settings is not None:
                    cli_settings["skill_read_dirs"] = skill_dirs
                else:
                    opts["skill_read_dirs"] = skill_dirs
            if used_api and role in WRITE:
                header += "\n本席位通过文本 API 参与，实际写入项目文件需要原生 CLI。"
            if not selection:
                header += "\n" + question_instruction(may_ask(room, role, opts))
            transcript = deque(maxlen=8)
            library_request = None
            recent_parts = []
            streamed_any = False
            target = opts if src["kind"] == "acp" else cli_settings
            can_resume = cli_settings is not None or src["kind"] == "acp" or src.get("adapter") == "dsh"
            with (workflow_tools.grant(opts, target) as route_result,
                  self.dispatch(run, cwd, cancel, cli_settings) as send):
                while True:
                    if cancel.is_set():
                        raise InterruptedError("本轮已取消")
                    step_delta = False

                    def step_notify(kind, value):
                        nonlocal step_delta, streamed_any
                        if kind == "delta" and isinstance(value, str) and value:
                            if not step_delta and streamed_any:
                                notify("delta", "\n\n")
                            step_delta = True
                            streamed_any = True
                        return notify(kind, value)

                    if run["visibility"] != "private" and not selection:
                        step_notify.steering = liaison.LiveTurn(self, run, cancel).open
                    resumes = native and can_resume
                    with self.s.tx() as db:
                        if cancel.is_set():
                            raise InterruptedError("本轮已取消")
                        previous = header
                        header = outbound_prompt(db, room, run, header)
                        if not selection:
                            header += coordination.inbox(db, run)
                        references = "" if selection else media.reference_note(db, room, run)
                        latest = None
                        if library_request:
                            result = file_library.tool_receipt(self.s, db, room, run, library_request)
                            latest = file_library.receipt_text(result, None if resumes else recent_parts)
                            tagged(db, rid, "tool", pid, file_library.read_notice(result), **mask)
                            library_request = None
                    if selection and transcript:
                        query = transcript[-1]
                    elif (transcript or latest) and resumes:
                        query = "继续本次任务。" + header[len(previous):] + references + "\n本次工具回执\n" + (latest or transcript[-1])
                        if run.get("workflow_turn"):
                            query += "\n" + run["workflow_turn"]
                    else:
                        query = header + references
                        if transcript:
                            query += "\n本次工具回执\n" + "\n".join(transcript)
                        if latest:
                            query += "\n本次工具回执\n" + latest
                    tick("invoke")
                    if cli_settings is not None and self.s.runner is not drivers.run_agent:
                        notify("request_sent", "")
                    reply, session = send(query, native, step_notify)
                    if selection and transcript and session != native and not cancel.is_set():
                        raise ValueError("智能接续选块失败，原交付保留。补交时未能确认原会话，可重试或指定块继续。")
                    if "report_versions" in run and session != native and not cancel.is_set():
                        raise ValueError("报告复核时原审查会话已变更，请重新审查。")
                    if session:
                        native = session
                    if cancel.is_set():
                        raise InterruptedError("本轮已取消")
                    stripped = reply.strip()
                    selected_reply = route_result(reply) if route_result else None
                    if selected_reply:
                        reply = selected_reply
                    if selection:
                        # Only a confirmed native conversation can supply a missing receipt without replaying the task.
                        if (not transcript and not selected_reply and stripped and "[[" not in stripped and "]]" not in stripped
                                and session and (not starting_native or session == starting_native)
                                and (can_resume or src.get("adapter") in ("opencode", "pi", "qwen"))):
                            with self.s.tx() as db:
                                transcript.append(workflow_followup.correction(self.s.workflows, db, run, selection))
                            continue
                        break
                    last_line = stripped.rsplit("\n", 1)[-1].strip() if stripped else ""
                    if request := coordination.REQUEST.fullmatch(last_line):
                        # Check outside the DB transaction. A direct edit and a team
                        # dispatch must not both execute the same user message.
                        if opts.get("liaison_edit") and not run.get("liaison_edited"):
                            run["liaison_edited"] = self.s.file_state(cwd) != before
                        receipt = coordination.receipt(self.s, run, request, cancel, notify)
                        # Stop a contact stuck requesting the same confirmed action.
                        # A steered question must never replace the original turn's result.
                        if (transcript and receipt == transcript[-1] and role == "direct"
                                and run["source_id"] in run.get("_contact_pins", {})):
                            result = json.loads(receipt)
                            if result.get("replayed") and result["question_id"] == run["source_id"]:
                                reply = result["summary"]
                                break
                        transcript.append(receipt)
                        continue
                    if request := skill_reader.REQUEST.fullmatch(last_line):
                        if not skill_dirs:
                            raise ValueError("本轮未分发可读取的 Skill 文件夹")
                        transcript.append(skill_reader.receipt(skill_dirs, request))
                        notify("tool", "按需读取本轮 Skill 资料")
                        continue
                    if LIBRARY_COMMAND.fullmatch(last_line):
                        library_request = last_line
                        continue
                    read = re.fullmatch(
                        r"\[\[(?:READ_MESSAGE (\d{1,12}) (\d{1,8})|LIST_MESSAGES (\d{1,8}))\]\]", last_line
                    )
                    if not read:
                        if last_line.startswith("[[TOOL ") and last_line.endswith("]]"):
                            raise ValueError("工作台文件工具已停用，请使用该席位的原生文件工具")
                        if (role == "review" and session and can_resume
                                and (check := self.s.report_recheck(run, reply))):
                            transcript.append(check)
                            continue
                        if run["workflow_entry_id"]:
                            with self.s.tx() as db:
                                correction = self.s.workflows.correction(db, run, reply)
                            if correction:
                                if selected_reply:
                                    correction += "\n本次已暂存选线，无需重复选线或补写结果标记。核对后请提交完整公开结论。"
                                transcript.append(correction)
                                continue
                        if stripped and not step_delta:
                            thought = re.sub(
                                r"\s*\[\[(?:ASK_USER|IMPLEMENTED|APPROVED|CHANGES_REQUESTED|PLAN_READY|CONSENSUS|DEBATE_MORE|STANCE:[^\]]+|SCOPE:[^\]]+)\]\]\s*$",
                                "",
                                stripped,
                            ).strip()
                            if thought:
                                notify("delta", ("\n\n" if streamed_any else "") + thought)
                                streamed_any = True
                        break
                    mid = int(read[1]) if read[1] else None
                    page = int(read[2] or read[3])
                    with self.s.tx() as db:
                        result = history_receipt(db, room, run, mid, page)
                        db.execute(
                            "INSERT INTO reference_reads(run_id,message_id,page,receipt) VALUES(?,?,?,?)",
                            (run["id"], mid or 0, page, json.dumps(result, ensure_ascii=False)),
                        )
                    notify("tool", "回读公开或本频道记录")
                    transcript.extend([excerpt(reply, 1500), excerpt(json.dumps(result, ensure_ascii=False), 8000)])
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("没有有效答复")
            if local_history is not None and not cancel.is_set():
                session_storage.record(self.s, local_history, run, reply, notify)
            after = self.s.file_state(cwd) if before is not None else None
            changes = (
                sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
                if before is not None
                else None
            )
            if run.get("review_can_finish"):
                run["review_changes"], changes = changes, None
            self.s.prepare_review_files(run, changes)
            if (
                role == "worktree"
                and not run["workflow_entry_id"]
                and split_reply(reply)[1] == "[[IMPLEMENTED]]"
                and not cancel.is_set()
            ):
                tip = worktree_runs.commit(cwd)
                with self.s.tx() as db:
                    db.execute("UPDATE runs SET params=json_set(params,'$._tip',?) WHERE id=?", (tip, run["id"]))
            with self.s.finish_task(run, started) as db:
                if cancel.is_set():
                    raise InterruptedError("本轮已取消")
                self.sources.record_local_result(db, src)
                self.s.library.remember(db, run["chat_id"], src, native, cwd)
                if selection:
                    self.save_native(db, run["chat_id"], src, native, 0)
                    workflow_followup.finish(self.s.workflows, db, run, selection, reply)
                    return
                self.save_native(db, run["chat_id"], src, native, run["cutoff"])
                if (native and (not run.get("discussion_delta") or native == starting_native)
                        and (cli_settings is not None or src["kind"] == "acp"
                             or src.get("adapter") in ("opencode", "pi", "qwen", "dsh"))):
                    db.execute("UPDATE runs SET params=json_set(params,'$._discussion_native',?,'$._discussion_route',?) "
                               "WHERE id=?", (native, src["route"], run["id"]))
                if run["visibility"] != "private":
                    db.execute(
                        "UPDATE chat_participants SET read_up_to_seq=max(read_up_to_seq,?) WHERE room_id=? AND id=?",
                        (run["cutoff"], rid, pid),
                    )
                db.execute(
                    "UPDATE runs SET model_used=coalesce(model_used,?),model_source=coalesce(model_source,?),effort_used=? WHERE id=?",
                    (
                        applied_model,
                        ("api_argument" if used_api else "cli_argument") if applied_model else None,
                        applied_effort if applied_effort != "auto" else None,
                        run["id"],
                    ),
                )
                self.finish(db, run, reply, changes, after)
        except Exception as exc:
            with self.s.finish_task(run, started) as db:
                error = "成员运行超时" if expired.is_set() else drivers._diagnostic(str(exc)) or type(exc).__name__
                availability = availability_error(error)
                if isinstance(exc, drivers.ProcessExitUnknown):
                    self.s.guard_process_exit(db, run, exc)
                if not cancel.is_set():
                    self.sources.record_local_result(db, src, availability, error,
                                                     workbuddy_account=getattr(exc, "workbuddy_account", None))
                self.fail(
                    db,
                    run,
                    error,
                    "needs_review" if isinstance(exc, drivers.ProcessExitUnknown)
                    else "interrupted" if cancel.is_set() and not expired.is_set() else "failed",
                    availability=availability,
                )
        finally:
            if timer is not None:
                timer.cancel()

    def active_alignment(self, db, rid):
        return db.execute("SELECT id FROM runs WHERE room_id=? AND role='alignment' AND "
                          "status IN ('queued','running','stopping','waiting_user') LIMIT 1", (rid,)).fetchone()

    def cancel_alignment(self, db, rid):
        for run in rows(db, "SELECT * FROM runs WHERE room_id=? AND role='alignment' "
                            "AND status IN ('queued','running','waiting_user','stopping')", (rid,)):
            self.cancel(db, run, "advance")

    def alignment_action(self, db, room):
        rid = room["id"]
        if room["phase"] == "discussing":
            board = current_round(db, rid)
            origin = ("round", board["id"]) if board and board["status"] == "running" else None
        elif room["phase"] == "awaiting_approval":
            p = db.execute("SELECT version FROM proposals WHERE room_id=? AND status='pending'", (rid,)).fetchone()
            origin = ("proposal", p[0]) if p else None
        elif not room["discussion"] and room["phase"] in ("intake", "debate"):
            turn = db.execute("SELECT id FROM runs WHERE room_id=? AND participant_id IS NULL "
                              "AND role=? ORDER BY id DESC LIMIT 1", (rid, room["phase"])).fetchone()
            origin = ("turn", turn[0]) if turn else None
        else:
            return None
        if not origin:
            return None
        last = db.execute("SELECT id,status FROM runs WHERE room_id=? AND role='alignment' ORDER BY id DESC LIMIT 1",
                          (rid,)).fetchone()
        if last and last["status"] in (*ACTIVE, "waiting_user"):
            return None
        seat = config(room)["assignments"]["review"]
        token = hashlib.sha256(json.dumps([rid, origin, seat, last[0] if last else 0]).encode()).hexdigest()
        return dict(origin=origin[0], id=origin[1], seat=seat, token=token)

    def align(self, db, room, data):
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise ApiError(400, "缺少对齐操作编号")
        rid = room["id"]
        prior = db.execute("SELECT run_id FROM events WHERE room_id=? AND event_type='alignment_requested' "
                           "AND request_hash=?", (rid, token)).fetchone()
        if prior:
            return dict(run_id=prior[0])
        action = self.alignment_action(db, room)
        if not action or token != action["token"]:
            raise ApiError(409, "对齐对象已变化，请刷新后重试")
        origin, origin_id, pid = action["origin"], action["id"], action["seat"]
        params = {}
        board = None
        if origin == "proposal":
            p = self.pending_proposal(db, room, origin_id)
            source = p["event_id"]
            body = p["approval_text"] or p["summary_text"]
            notes = joined_addendum(proposal_notes(db, rid, origin_id), p["user_addendum"])
            params.update(_proposal_version=origin_id, _proposal_snapshot=f"对齐方案 v{origin_id}\n{body}\n{notes}")
        elif origin == "round":
            board = origin_id
            source = current_round(db, rid)["source_id"]
        else:
            source = db.execute("SELECT source_id FROM runs WHERE id=?", (origin_id,)).fetchone()[0]
            params["_classic_turn"] = origin_id
        run = enqueue(db, rid, pid, "alignment", source, latest(db, rid), board=board, params=params)
        tagged(db, rid, "control", "user", "请审查席位对齐想法", event_type="alignment_requested",
               fingerprint=token, refs=[source], run_id=run, targets=[pid])
        return dict(run_id=run)

    def group_continuations(self, db, room):
        """Bind the composer's destination to this exact stop, not to words in the message."""
        rid, phase, contract = room["id"], room["phase"], room["contract_id"]
        board = current_round(db, rid)
        if (not board and phase not in ("paused", "done")) or blocked_writer(db, rid):
            return []
        if db.execute("SELECT 1 FROM runs WHERE room_id=? AND role NOT IN ('direct','direct_review','alignment') "
                      "AND status IN ('queued','running','stopping','waiting_user') LIMIT 1", (rid,)).fetchone():
            return []
        choices = []

        def offer(target, label, tasks, *, canvas_revision=None):
            ids = [r["id"] for r in tasks]
            parts = [rid, phase, contract, anchor, target, ids]
            option = dict(target=target, label=label, tasks=ids)
            if canvas_revision:
                parts.append(canvas_revision)
                option["canvas_revision"] = canvas_revision
            option["token"] = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
            choices.append(option)

        if board:
            if board["status"] == "interrupting":
                return []
            tasks = rows(db, "SELECT id,role FROM runs r WHERE round_id=? AND status IN ('failed','interrupted') "
                         "AND role IN ('idea','critique','judge','summary') AND disposition IS NOT 'advance' "
                         "AND NOT EXISTS (SELECT 1 FROM runs n WHERE n.retry_of=r.id) ORDER BY id", (board["id"],))
            if tasks:
                anchor = board["id"]
                offer("resume", "继续定稿" if board["status"] == "synthesizing" else "继续讨论", tasks)
            return choices
        if not contract or room["scope"] not in SCOPES:
            if phase == "paused" and not room["discussion"]:
                prior = db.execute("SELECT id,role,status FROM runs WHERE room_id=? AND participant_id IS NULL "
                                   "ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
                if prior and prior["role"] in DISCUSSION_ROLES and prior["status"] in ("failed","interrupted"):
                    anchor = prior["id"]
                    offer("resume", "继续讨论", [prior])
            return choices
        last = current_stage_run(db, room)
        if not last or last["workflow_entry_id"] or last["status"] == "needs_review":
            return []
        anchor = last["id"]
        # A manual delivery closes the decision even if the last reviewer rejected the work.
        decision = phase == "paused" and last["review_action_required"]
        if not decision and (phase == "done" or last["status"] in ("interrupted", "failed") or last["role"] == "worktree"):
            tasks = [last]
            if last["role"] == "worktree":
                tasks = rows(db, "SELECT id,status FROM runs WHERE id IN (SELECT max(id) FROM runs WHERE room_id=? "
                             "AND role='worktree' AND source_id=? GROUP BY actor) ORDER BY id", (rid, last["source_id"]))
                if phase == "paused":
                    tasks = [r for r in tasks if r["status"] in ("interrupted", "failed")]
            if tasks:
                offer("resume", "继续" + STAGES[last["role"]], tasks)
        if last["role"] == "review":
            writer = db.execute("SELECT * FROM runs WHERE room_id=? AND id<? AND source_id>=? AND visibility='public' "
                                "AND workflow_entry_id IS NULL AND role IN ('backend','frontend','single') "
                                "AND coalesce(json_extract(params,'$._side_assignment'),0)=0 ORDER BY id DESC LIMIT 1",
                                (rid, anchor, contract)).fetchone()
            if writer:
                rework = review_rework_target(room, last) if decision else None
                if not decision or rework:
                    offer("write", "直接改代码 · " + STAGES[rework[0] if rework else writer["role"]], [writer])
        if choices:
            offer("discuss", "重新讨论", [])
            # A paused basic writer has no canvas node ID to carry forward.
            # Keep resume first and let the user explicitly switch to the new graph.
            if (phase == "paused" and not decision and last["role"] in ("backend", "frontend", "single")
                    and (revision := self.s.workflows.saved_revision(db, rid))):
                offer("canvas", f"从头运行工作流 v{revision}", [], canvas_revision=revision)
        return choices

    def continue_group(self, db, room, choice, source, text, overrides):
        rid = room["id"]
        if "workflow_run_id" in choice:
            return self.s.workflows.continue_group(db, room, choice, source, text)
        if choice["target"] == "discuss":
            self.s.reset_plan(db, rid)
            if room["discussion"]:
                self.start(db, self.s.find(db, rid), source)
            else:
                self.s.enqueue(db, rid, "intake", source)
            return dict(ok=True, seq=source, status_text="已重新讨论")

        tasks = [db.execute("SELECT * FROM runs WHERE room_id=? AND id=?", (rid, i)).fetchone() for i in choice["tasks"]]
        old = tasks[0]
        if room["contract_id"]:
            deliveries.keep_latest(db, rid, room["contract_id"])
        if choice["target"] == "resume" and room["phase"] != "done":
            for task in tasks:
                if task["participant_id"]:
                    self.member_action(db, room, task["participant_id"], "retry",
                                       dict(run_id=task["id"], overrides=overrides))
                else:
                    self.s.control(db, room, task, "继续", overrides=overrides)
        elif choice["target"] == "write" and self.review_decision(db, room):
            if room["discussion"]:
                self.control(db, room, "继续修改", overrides=overrides)
            else:
                self.s.control(db, room, current_stage_run(db, room), "修改后端", overrides=overrides)
        else:
            if code_task_active(db, rid):
                raise ApiError(409, "当前代码任务仍在退出，请稍后发送")
            # A delivered or skipped stage is closed. Start a fresh turn on its
            # native seat, keeping the approved scope, plan and subsequent stages.
            db.execute("UPDATE rooms SET phase=?,execution_next=?,ready_role=NULL,fixes=0 WHERE id=?",
                       (old["role"], old["stage_no"] or 0, rid))
            for task in tasks:
                params = dict(overrides)
                if scope := json.loads(task["params"]).get("_work_scope"):
                    params["_work_scope"] = scope
                if task["participant_id"]:
                    self.participant(db, room, task["participant_id"])
                    job = enqueue(db, rid, task["participant_id"], task["role"], source, source, params=params)
                    db.execute("UPDATE runs SET stage_no=? WHERE id=?", (task["stage_no"], job))
                else:
                    self.s.enqueue(db, rid, task["role"], source, params=params)
        return dict(ok=True, seq=source, resumed=True, status_text="已发送 · " + choice["label"])

    def stage_options(self, db, room):
        rid, phase, contract = room["id"], room["phase"], room["contract_id"]
        if flow := self.s.workflows.active(db, rid):
            return dict(phase="workflow", actions=[], workflow_id=flow["workflow_id"],
                        timing=completion.workflow_timing(db, flow),
                        workflow_revision=flow["revision"], saved_revision=self.s.workflows.saved_revision(db, rid),
                        continuations=self.s.workflows.group_continuations(db, flow),
                        workflow_status=flow["status"], resume_task_id=self.s.workflows.resumable_task(db, flow),
                        wait_reason=workflow_status.wait_reason(db, flow),
                        **self.delivery_options(db, room, flow))
        if revision := self.s.workflows.start_revision(db, room):
            return dict(phase=phase, actions=[], stopping=[], status_text="", continuations=[],
                        start_workflow_revision=revision, **self.delivery_options(db, room))
        if (completed := self.s.workflows.completed(db, room)) and completed["revision"]:
            return dict(phase=phase, actions=[], stopping=[], status_text="", workflow_status="completed",
                        continuations=self.s.workflows.group_continuations(db, completed),
                        **self.delivery_options(db, room, completed))
        cfg = config(room)
        board = current_round(db, rid)
        result = dict(phase=phase, actions=[], stopping=[], status_text="", alignment=self.alignment_action(db, room),
                      continuations=self.group_continuations(db, room),
                      **self.delivery_options(db, room))
        notes = result["pending_supplements"]

        def offer(target, label_text, origin, recipients, skipped=(), **extra):
            details = dict(target=target, label=label_text, seats=recipients, skipped=[s["role"] for s in skipped],
                           skipped_steps=skipped, **extra)
            token = hashlib.sha256(json.dumps([origin, details], sort_keys=True).encode()).hexdigest()
            result["actions"].append(dict(details, token=token))

        if phase == "handoff":
            waiting = rows(db, "SELECT id,role,actor,status FROM runs WHERE room_id=? AND advance_id=? "
                               "AND status IN ('running','stopping','needs_review') ORDER BY id", (rid, room["stage_advance_id"]))
            result["stopping"] = waiting
            if any(r["status"] == "needs_review" for r in waiting):
                result["status_text"] = "旧任务退出状态待核对，后续阶段正在等待"
            else:
                names = dict.fromkeys(STAGES.get(r["role"], "讨论") for r in waiting)
                result["status_text"] = "正在停止" + "、".join(names) if names else "正在交接"
            return result

        if board and board["status"] == "running":
            judge = json.loads(board["config"])["assignments"]["synthesis"]
            offer("summary", "结束讨论并生成定稿", board["id"], [judge],
                  [dict(role="discussion", seats=json.loads(board["config"])["order"])])
            return result
        if not room["discussion"] and phase in ("intake", "debate"):
            old = db.execute("SELECT id,role FROM runs WHERE room_id=? AND participant_id IS NULL AND json_extract(params,'$._after_alignment') IS NULL ORDER BY id DESC LIMIT 1",
                             (rid,)).fetchone()
            if old and old["role"] in ("intake", "debate"):
                offer("summary", "结束讨论并生成定稿", old["id"], [cfg["assignments"]["synthesis"]],
                      [dict(role="discussion", seats=cfg["order"])])
            return result
        if phase == "awaiting_approval":
            p = db.execute("SELECT * FROM proposals WHERE room_id=? AND status='pending'", (rid,)).fetchone()
            if p:
                if cfg["auto_scope"] or p["scope"] not in SCOPES:
                    offer("scope_review", "确认并交审查席位判定开发范围", p["version"], [cfg["assignments"]["review"]])
                else:
                    custom = scoped_steps(cfg["steps"], p["scope"])
                    if custom or not cfg["steps"]:
                        first = stage_plan(cfg, p["scope"], custom, cfg["execution"])[0]
                        offer(first["role"], "确认并开始" + STAGES[first["role"]], p["version"], first["seats"])
            return result
        if not contract or room["scope"] not in SCOPES:
            return result
        last = current_stage_run(db, room)
        current = room["ready_role"] if phase == "ready" else last["role"] if phase == "paused" and last else phase
        custom = assigned_plan(db, room, cfg)
        reviewed = db.execute("SELECT scope_event_id FROM proposals WHERE room_id=? AND contract_id=?", (rid, contract)).fetchone()
        template = current if current in ("single", "worktree") else "serial" if current in STAGES else cfg["execution"]
        plan = stage_plan(cfg, room["scope"], custom, template, bool(reviewed and reviewed[0]))
        if phase == "done":
            groups = {}
            for note in notes:
                groups.setdefault(note["owner_run_id"], []).append(note["id"])
            for owner_id, ids in groups.items():
                old = db.execute("SELECT * FROM runs WHERE room_id=? AND id=?", (rid, owner_id)).fetchone() if owner_id else last
                owners = [old] if old else []
                if old and old["role"] == "worktree":
                    owners = rows(db, "SELECT max(id) AS id,actor,role FROM runs WHERE room_id=? AND source_id=? "
                                      "AND role='worktree' GROUP BY actor", (rid, old["source_id"]))
                for owner in owners or [dict(id=None, role=plan[0]["role"], actor=s) for s in plan[0]["seats"]]:
                    seat = owner["actor"]
                    outstanding = [m["id"] for m in notes if m["id"] in ids and (not m["targets"] or seat in m["targets"])]
                    if not outstanding:
                        continue
                    offer("continue_owner", f"将未送达补充交给 @{seat} 继续", contract, [seat], role=owner["role"],
                          owner_run_id=owner["id"], supplement_ids=outstanding)
            return result
        if phase not in (*STAGES, "ready", "paused") or phase == "paused" and not last:
            return result
        if phase == "paused" and last["status"] == "needs_review" and last["role"] in WRITE:
            result["status_text"] = "旧写任务退出状态待核对"
            return result
        roles = [s["role"] for s in plan]
        index = room["execution_next"] if custom else roles.index(current) if current in roles else 0
        if phase != "ready" and last and index < len(plan) and last["role"] == roles[index]:
            running_seats = [last["actor"]]
            if current == "worktree":
                running_seats = [r[0] for r in db.execute("SELECT DISTINCT actor FROM runs WHERE room_id=? "
                                     "AND role='worktree' AND source_id=? ORDER BY id", (rid, last["source_id"]))]
            plan[index] = dict(role=roles[index], seats=running_seats)
        for dest in range(index + (phase != "ready"), len(plan) + 1):
            skipped = plan[index:dest]
            target = roles[dest] if dest < len(plan) else "delivery"
            names = [STAGES[s["role"]] for s in skipped]
            via = "和".join(names) if len(names) < 3 else "、".join(names[:-1]) + "和" + names[-1]
            prefix = f"跳过{via}，" if via else ""
            label_text = prefix + ("直接交付" if target == "delivery" else "开始" + STAGES[target])
            offer(target, label_text, [contract, phase, index, last["id"] if last else 0],
                  plan[dest]["seats"] if dest < len(plan) else [], skipped, step=dest)
        return result

    def advance_stage(self, db, room, data):
        rid, phase = room["id"], room["phase"]
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise ApiError(400, "缺少阶段操作编号")
        prior = db.execute("SELECT id,stage_action FROM events WHERE room_id=? AND event_type='stage_advance' AND request_hash=?",
                           (rid, token)).fetchone()
        if prior:
            if "target" in data and prior["stage_action"] and data["target"] != json.loads(prior["stage_action"])["target"]:
                raise ApiError(409, "该操作编号对应其他去向")
            return dict(ok=True, seq=prior[0], phase=phase)
        action = next((a for a in self.stage_options(db, room)["actions"] if a["token"] == token), None)
        if not action or action["target"] != data.get("target", action["target"]):
            raise ApiError(409, "阶段或分工已变化，请刷新可用操作")
        target = action["target"]
        board = current_round(db, rid)
        pending = db.execute("SELECT * FROM proposals WHERE room_id=? AND status='pending'", (rid,)).fetchone()
        anchor = board["source_id"] if board else pending["event_id"] if pending else room["contract_id"]
        detail = action["label"]
        if action["skipped_steps"]:
            detail += "\n越过的环节：" + " → ".join(STAGES.get(s["role"], "讨论") + "（" + "、".join(s["seats"]) + "）"
                                               for s in action["skipped_steps"])
        source = tagged(db, rid, "decision", "user", detail, event_type="stage_advance", fingerprint=token,
                        refs=([anchor] if anchor else []) + action.get("supplement_ids", []), targets=action["seats"])
        db.execute("UPDATE events SET stage_action=? WHERE id=?",
                   (json.dumps({k: v for k, v in action.items() if k != "token"}, ensure_ascii=False), source))
        active = rows(db, "SELECT * FROM runs WHERE room_id=? AND visibility!='private' AND "
                          "role NOT IN ('direct','direct_review') AND status IN ('queued','running','stopping','waiting_user')", (rid,))
        if phase == "awaiting_approval":
            self.decide(db, room, pending["version"], "approve",
                        dict(scope="auto" if target == "scope_review" else pending["scope"], start=True))
        elif target == "continue_owner":
            pid, role = action["seats"][0], action["role"]
            old = db.execute("SELECT * FROM runs WHERE room_id=? AND id=?", (rid, action["owner_run_id"])).fetchone()
            params = dict(json.loads(old["params"]) if old else {}, _delivery_followup=action["supplement_ids"])
            reuse_tree = old and role == "worktree" and old["status"] != "completed"
            if role == "worktree" and not reuse_tree:
                params.pop("_base", None)
                params.pop("_tip", None)
            job = enqueue(db, rid, pid, role, source, latest(db, rid), params=params,
                          retry=old["id"] if reuse_tree else None, baseline=old["baseline"] if reuse_tree else None)
            if old and old["stage_no"] is not None:
                db.execute("UPDATE runs SET stage_no=? WHERE id=?", (old["stage_no"], job))
            db.execute("UPDATE rooms SET phase=? WHERE id=?", (role, rid))
        elif board and target == "summary":
            db.execute("UPDATE discussion_rounds SET status='synthesizing' WHERE id=?", (board["id"],))
            db.execute("UPDATE rooms SET phase='synthesizing' WHERE id=?", (rid,))
            for run in active:
                if run["round_id"] == board["id"]:
                    self.cancel(db, run, "advance")
            enqueue(db, rid, action["seats"][0], "summary", board["source_id"], source, board=board["id"],
                    params={"_manual_summary": True})
        else:
            db.execute("UPDATE rooms SET phase='handoff',stage_advance_id=?,ready_role=? WHERE id=?", (source, target, rid))
            if phase == "paused" and not active:
                old = current_stage_run(db, room)
                if old and old["status"] != "needs_review":
                    db.execute("UPDATE runs SET advance_id=? WHERE id=?", (source, old["id"]))
            for run in active:
                db.execute("UPDATE runs SET advance_id=? WHERE id=?", (source, run["id"]))
                self.cancel(db, run, "advance")
            self.finish_handoff(db, rid)
        return dict(ok=True, seq=source, phase=self.s.find(db, rid)["phase"])

    def finish_handoff(self, db, rid):
        room = self.s.find(db, rid)
        if room["phase"] != "handoff" or blocked_writer(db, rid):
            return
        source = room["stage_advance_id"]
        if not source:
            return
        retired = db.execute("SELECT id,status FROM runs WHERE room_id=? AND advance_id=?", (rid, source))
        if any(r["id"] in self.s.active or r["status"] in (*ACTIVE, "needs_review") for r in retired):
            return
        target = room["ready_role"]
        if target == "pause":
            db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (rid,))
        elif target == "delivery":
            db.execute("UPDATE rooms SET phase='done',ready_role=NULL WHERE id=?", (rid,))
            tagged(db, rid, "system", "system", "已按用户选择交付，可在项目目录验收。", event_type="exec_report", refs=[source])
            report_delivery(db, room)
        elif target == "summary":
            self.s.enqueue(db, rid, "synthesis", source)
        else:
            if target == "review":
                self.capture_interrupted_changes(db, room, source)
            db.execute("UPDATE rooms SET auto_dev=1,execution_next=coalesce((SELECT json_extract(stage_action,'$.step') "
                       "FROM events WHERE id=?),execution_next) WHERE id=?", (source, rid))
            if not room["execution_plan"] and target in ("backend", "review", "frontend"):
                self.s.enqueue(db, rid, target, source)
            else:
                self.execute(db, self.s.find(db, rid), source)
        db.execute("UPDATE rooms SET stage_advance_id=NULL,ready_role=NULL WHERE id=?", (rid,))

    def capture_interrupted_changes(self, db, room, source):
        writer = db.execute("SELECT role,baseline,stage_no FROM runs WHERE room_id=? AND advance_id=? "
                            "AND role IN ('backend','frontend','single') AND baseline IS NOT NULL ORDER BY id DESC LIMIT 1",
                            (room["id"], source)).fetchone()
        if not writer:
            return
        before = json.loads(writer["baseline"])
        after = self.s.file_state(self.s.workspace(room["id"]))
        changed = {p: after.get(p) for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
        if not changed:
            return
        hashes = dict(json.loads(room["backend_hashes"] or "{}"), **changed)
        db.execute("UPDATE rooms SET manifest=?,backend_hashes=? WHERE id=?",
                   (json.dumps(sorted(set(json.loads(room["manifest"] or "[]")) | set(changed))), json.dumps(hashes), room["id"]))
        if room["execution_plan"]:
            db.executemany("INSERT OR REPLACE INTO stage_files(room_id,contract_id,path,digest,role,stage_no) VALUES(?,?,?,?,?,?)",
                           [(room["id"], room["contract_id"], p, digest, writer["role"], writer["stage_no"]) for p, digest in changed.items()])

    def takeover(self, db, run_id, reason):
        if not reason or self.s.stop.is_set():
            return False
        run = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        rid, role, actor = run["room_id"], run["role"], run["participant_id"] or run["actor"]
        room = self.s.find(db, rid)
        cfg = config(room)
        if (not cfg["auto_takeover"] or run["visibility"] != "public" or run["disposition"] or run_id <= (room["pause_through"] or 0)
                or room["phase"] in ("handoff", "paused", "done", "stopping") or run["status"] != "failed"
                or run["review_action_required"] or db.execute("SELECT 1 FROM runs WHERE retry_of=?", (run_id,)).fetchone()):
            return False
        if db.execute("SELECT 1 FROM events WHERE id=? AND event_type='user_command'", (run["source_id"],)).fetchone():
            return False
        if run["round_id"] and not db.execute("SELECT 1 FROM discussion_rounds WHERE id=? AND status IN ('running','synthesizing')",
                                              (run["round_id"],)).fetchone():
            return False
        params = {k: v for k, v in json.loads(run["params"]).items() if k.startswith("_")}
        key = "discussion" if role in DISCUSSION_ROLES else "review" if role == "scope_review" else role
        tried = [*params.get("_attempted", []), actor]
        members = {s["id"] for s in seats(db, rid)}
        candidates = cfg["fallback_seats"].get(key, cfg["fallback_seats"].get(params.get("_work_scope"), []))
        target = next((pid for pid in candidates if pid in members and pid not in tried), None)
        if not target:
            return False
        params.update(_original_seat=params.get("_original_seat", actor), _attempted=tried)
        if "_takeover_limits" not in params:
            previous = json.loads(run["effective_params"] or run["params"])
            params["_takeover_limits"] = {k: previous[k] for k in ("ask_user",) if k in previous}
        job = enqueue(db, rid, target, role, run["source_id"], run["cutoff"], board=run["round_id"], params=params,
                      retry=run_id, baseline=run["baseline"], supplements=run["supplement_ids"])
        folder = run["worktree"]
        if not folder and not run["participant_id"]:
            binding = db.execute("SELECT legacy_dir FROM chats WHERE id=?", (run["chat_id"],)).fetchone()
            folder = binding[0] if binding else None
        db.execute("UPDATE runs SET stage_no=?,worktree=? WHERE id=?", (run["stage_no"], folder, job))
        tagged(db, rid, "handoff", "system", f"@{actor} → @{target} · {role} · {reason}，接续运行 #{run_id}",
               event_type="member_takeover", run_id=job, refs=[run["source_id"]])
        return True

    def fail(self, db, run, error, status="failed", review_action_required=False, availability=None):
        coordination.settle(db, run["id"])
        if run["workflow_entry_id"]:
            return self.s.workflows.failed(db, run, error, status)
        rid = run["room_id"]
        disposition = db.execute("SELECT disposition FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        if disposition == "advance":
            db.execute("UPDATE runs SET status=?,error=?,marker=NULL WHERE id=?",
                       ("needs_review" if status == "needs_review" else "interrupted", error, run["id"]))
            return
        if disposition == "skip" and status != "needs_review":
            status = "skipped"
        db.execute(
            "UPDATE runs SET status=?,error=?,marker=?,review_action_required=? WHERE id=?",
            (status, error, "abstain" if status == "skipped" else None, review_action_required, run["id"]),
        )
        tagged(
            db,
            rid,
            "error",
            run["participant_id"],
            error,
            event_type="workflow_followup_error" if json.loads(run["params"]).get("_smart_followup") else "member_status",
            run_id=run["id"],
            visibility=run["visibility"],
            targets=[run["participant_id"]],
        )
        acct = run.get("source", {}).get("account_id") if isinstance(run, dict) else None
        state = {"authentication":"expired", "quota":"quota_exhausted"}.get(availability)
        if acct and state and status == "failed":
            db.execute("UPDATE auth_accounts SET status=?,detail=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                       (state, error, acct))
        if keeps_main_stage(run) or self.takeover(db, run["id"], availability):
            return
        if run["role"] in ("intake", "debate", "synthesis"):
            db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (rid,))
        if run["role"] in WRITE + ("review",):
            db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (rid,))
            if disposition == "replace":
                if status == "needs_review":
                    db.execute("UPDATE rooms SET replacement_id=NULL WHERE id=?", (rid,))
                else:
                    self.start_replacement(db, rid)
        elif run["role"] == "scope_review":
            db.execute("UPDATE rooms SET phase='awaiting_approval' WHERE id=? AND phase='scope_review' "
                       "AND EXISTS (SELECT 1 FROM proposals WHERE room_id=? AND event_id=? AND status='pending')",
                       (rid, rid, run["source_id"]))
        if run["round_id"]:
            board = db.execute("SELECT * FROM discussion_rounds WHERE id=?", (run["round_id"],)).fetchone()
            if (
                status == "failed"
                and board["status"] == "running"
                and json.loads(board["config"])["on_member_error"] == "pause"
            ):
                for t in rows(
                    db, "SELECT * FROM runs WHERE round_id=? AND status IN ('queued','running')", (board["id"],)
                ):
                    self.cancel(db, t)
            if (disposition in ("skip", "restart") or run["role"] == "alignment") and status != "needs_review":
                self.advance_board(db, run["round_id"])

    def finish(self, db, run, reply, changes, after):
        if run["workflow_entry_id"]:
            return self.s.workflows.finish(db, run, reply, changes)
        retired = db.execute("UPDATE runs SET status='interrupted' WHERE id=? AND disposition='advance'",
                             (run["id"],))
        if retired.rowcount:
            return
        rid, pid, role = run["room_id"], run["participant_id"], run["role"]
        room = self.s.find(db, rid)
        board = db.execute("SELECT * FROM discussion_rounds WHERE id=?", (run["round_id"],)).fetchone()
        n = board["round_no"] if board else 0
        public, marker = split_reply(reply)
        if marker == "[[ASK_USER]]":
            self.wait_for_answer(db, run, public, n)
            return
        stance = None
        if role in ("idea", "critique", "judge"):
            m = re.search(r"(?:^|\n)\s*\[\[STANCE:(propose|refine|agree|block|abstain)\]\]\s*$", public, re.I)
            if not m:
                raise ValueError("成员需要给出有效的 STANCE 表态，请重试或跳过")
            stance = marker = m[1].lower()
            public = public[: m.start()].strip()
        if role in ("summary", "scope_review") or role == "synthesis" and marker == "[[CONSENSUS]]":
            public, scope = split_scope(public)
        if role == "scope_review":
            if marker or not scope or re.search(r"(?m)^\s*\[\[SCOPE:", public):
                raise ValueError("范围审查需要一个明确的开发范围；可重试或在方案卡中手动指定。")
            public = f"开发范围：{SCOPES[scope]}。" + ("\n" + public if public else "")
        if not public:
            raise ValueError("成员缺少发言正文")
        source = tagged(
            db,
            rid,
            "whisper" if run["visibility"] == "private" else "message",
            pid,
            public,
            event_type="liaison_reply" if role == "direct" and json.loads(run["params"]).get("_liaison") else role,
            run_id=run["id"],
            visibility=run["visibility"],
            targets=[pid] if run["visibility"] != "public" else [],
            round_no=n,
            stance=stance,
            refs=[run["source_id"]],
            file_change_count=len(changes) if changes is not None and (role != "direct" or changes) else None,
        )
        db.execute("UPDATE runs SET status='completed',marker=? WHERE id=?", (marker, run["id"]))
        if role == "direct":
            coordination.settle(db, run["id"], public)
            if changes and run["settings"].get("liaison_edit"):
                tagged(db, rid, "progress", pid, "\n".join(changes), event_type="exec_report",
                       run_id=run["id"], visibility=run["visibility"], targets=[pid])
        if role in ("idea", "critique", "judge", "alignment") and board:
            self.advance_board(db, board["id"])
        elif role == "summary":
            db.execute("UPDATE discussion_rounds SET status='completed' WHERE id=?", (board["id"],))
            version = self.proposal(db, rid, source, public, scope, received_through(run), board["id"])
            db.execute("UPDATE rooms SET phase='awaiting_approval' WHERE id=?", (rid,))
            cfg = config(room)
            if (cfg["auto_scope"] or scope) and not (cfg["manual_approval"] or json.loads(run["params"]).get("_manual_summary")):
                self.decide(db, self.s.find(db, rid), version, "approve",
                            {"scope": "auto" if cfg["auto_scope"] else scope, "start": bool(room["auto_dev"])}, automatic=True)
        elif role == "scope_review":
            p = db.execute("SELECT * FROM proposals WHERE room_id=? AND event_id=? AND status='pending'",
                           (rid, run["source_id"])).fetchone()
            if not p or room["phase"] != "scope_review":
                raise ValueError("该方案已更新，范围结论已失效")
            if extra := late(db, rid, p["cutoff"]):
                if p["round_id"]:
                    self.refresh_summary(db, room, p)
                else:
                    db.execute("UPDATE proposals SET status='superseded' WHERE room_id=? AND version=?", (rid, p["version"]))
                    self.start(db, room, extra)
                return
            db.execute("UPDATE rooms SET phase='awaiting_approval' WHERE id=?", (rid,))
            self.decide(db, self.s.find(db, rid), p["version"], "approve",
                        dict(scope=scope, start=json.loads(run["params"])["_start"] and bool(room["auto_dev"])),
                        scope_receipt=source)
        elif run["stage_no"] is not None:
            self.finish_stage(db, room, run, source, marker, changes, after)
        elif role in ("intake", "debate", "synthesis"):
            self.s.advance(db, run, source, marker, None, scope if marker == "[[CONSENSUS]]" else None, None)
        elif role in ("backend", "frontend", "review"):
            self.s.advance(db, run, source, marker, changes, None, after)
        elif role in ("single", "worktree"):
            if error := write_failure(marker):
                self.fail(db, run, error)
                return
            if changes:
                tagged(db, rid, "progress", pid, "\n".join(changes), event_type="exec_report", run_id=run["id"])
            if role == "single":
                if not keeps_main_stage(run):
                    db.execute("UPDATE rooms SET phase='done' WHERE id=?", (rid,))
                    report_delivery(db, room)
            else:
                self.merge(db, room, run["source_id"])

    def wait_for_answer(self, db, run, text, round_no=0):
        room = self.s.find(db, run["room_id"])
        if run["role"] in DISCUSSION_ROLES and not may_ask(room, run["role"], run["settings"]):
            self.defer_question(db, run, text)
            return
        if not run["settings"].get("ask_user", True) or not text.strip():
            raise ValueError("该派发不能提交空问题或未获准的用户提问")
        pid = run["participant_id"] or run["actor"]
        if run["round_id"] and run["role"] in DISCUSSION_ROLES:
            pending = db.execute("SELECT DISTINCT e.id,e.text FROM runs r JOIN events e ON e.id=r.question_id "
                                 "WHERE r.round_id=? AND r.status='waiting_user' AND e.visibility='public'", (run["round_id"],))
            duplicate = next((r[0] for r in pending if "".join(r[1].split()) == "".join(text.split())), None)
            if duplicate:
                db.execute("UPDATE runs SET status='waiting_user',question_id=? WHERE id=?", (duplicate, run["id"]))
                tagged(db, room["id"], "progress", pid, "等待同一问题的答复", event_type="question_joined",
                       run_id=run["id"], refs=[duplicate, run["source_id"]])
                return
        question = tagged(db, run["room_id"], "whisper" if run["visibility"] == "private" else "message", pid, text,
                          event_type="agent_question", run_id=run["id"], visibility=run["visibility"],
                          targets=[pid], round_no=round_no, refs=[run["source_id"]])
        tagged(db, run["room_id"], "system", "system", f"回复 @{pid} 的问题可发送「/回答 #{question} 你的回答」。",
               visibility=run["visibility"], targets=[pid], refs=[question])
        db.execute("UPDATE runs SET status='waiting_user',question_id=? WHERE id=?", (question, run["id"]))

    def defer_question(self, db, run, text):
        rid, role = run["room_id"], run["role"]
        qid = run["question_id"]
        if qid:
            db.execute("UPDATE events SET event_type='question_deferred' WHERE id=?", (qid,))
        else:
            qid = tagged(db, rid, "note", run["actor"], text, event_type="question_deferred",
                         run_id=run["id"], refs=[run["source_id"]])
        db.execute("UPDATE runs SET status='completed',marker='abstain' WHERE id=?", (run["id"],))
        if role in ("summary", "synthesis"):
            params = json.loads(run["params"])
            if params.get("_deferred_summary"):
                self.s.fail(db, run, "汇总席位重复提交提问，尚未给出可拍板的完整方案。")
            elif run["participant_id"]:
                enqueue(db, rid, run["participant_id"], role, run["source_id"], latest(db, rid), board=run["round_id"],
                        params=dict(params, _deferred_summary=qid), retry=run["id"])
            else:
                job = self.s.enqueue(db, rid, role, run["source_id"], retry_of=run["id"])
                db.execute("UPDATE runs SET params=json_set(params,'$._deferred_summary',?) WHERE id=?", (qid, job))
        elif run["round_id"]:
            self.advance_board(db, run["round_id"])
        else:
            self.s.enqueue(db, rid, "debate" if role == "intake" else "synthesis", qid)

    def finish_stage(self, db, room, run, source, marker, changes, after):
        rid, contract, role = room["id"], room["contract_id"], run["role"]
        if role == "review":
            previous = review_stage_files(db, room, run)
            if marker == "[[CHANGES_REQUESTED]]":
                self.fail(db, run, "审查要求修改，请在群聊内确认后修订。", review_action_required=True)
                return
            if marker != "[[APPROVED]]":
                self.fail(db, run, "审查缺少有效的通过或退回标记。")
                return
            actual = self.s.file_state(self.s.workspace(rid))
            drift = [f for f in previous if actual.get(f["path"]) != f["digest"]]
            if drift:
                steps = json.loads(room["execution_plan"])
                owners = [f["stage_no"] if f["stage_no"] is not None else
                          next((i for i in reversed(range(run["stage_no"])) if steps[i]["role"] == f["role"]), None)
                          for f in drift]
                first = min((i for i in owners if i is not None), default=None)
                paths = sorted(f["path"] for f in drift)
                db.execute("UPDATE runs SET params=json_set(params,'$._review_drift',json(?),'$._rework_from',?) WHERE id=?",
                           (json.dumps(paths), first, run["id"]))
                self.fail(db, run, "审查时工作目录版本已改变：" + "、".join(paths), review_action_required=True)
                return
            db.execute("UPDATE stage_files SET reviewed=1 WHERE room_id=? AND contract_id=? AND (stage_no IS NULL OR stage_no<?)",
                       (rid, contract, run["stage_no"]))
        else:
            if error := write_failure(marker):
                self.fail(db, run, error)
                return
            previous = rows(db, "SELECT * FROM stage_files WHERE room_id=? AND contract_id=?", (rid, contract))
            if role == "frontend" and any(
                f["role"] == "backend" and f["reviewed"] and after.get(f["path"]) != f["digest"] for f in previous
            ):
                self.fail(db, run, "前端阶段修改了已审查的后端文件", review_action_required=True)
                return
            tracked = set(changes)
            if review_id := json.loads(run["params"]).get("_rework_review_id"):
                review = db.execute("SELECT params,error FROM runs WHERE id=? AND room_id=? AND role='review' AND status='failed'",
                                    (review_id, rid)).fetchone()
                if review and (review["error"] or "").startswith("审查时工作目录版本已改变"):
                    affected = json.loads(review["params"]).get("_review_drift")
                    # Old rejected reviews stored only the reason. Refresh only this writer's tracked files.
                    tracked.update(f["path"] for f in previous if f["role"] == role
                                   and f["stage_no"] in (None, run["stage_no"])
                                   and (affected is None or f["path"] in affected))
            db.executemany(
                "INSERT OR REPLACE INTO stage_files(room_id,contract_id,path,digest,role,stage_no) VALUES(?,?,?,?,?,?)",
                [(rid, contract, path, after.get(path), role, run["stage_no"]) for path in tracked],
            )
            paths = [
                r[0]
                for r in db.execute(
                    "SELECT path FROM stage_files WHERE room_id=? AND contract_id=?", (rid, contract)
                )
            ]
            db.execute("UPDATE rooms SET manifest=? WHERE id=?", (json.dumps(paths), rid))
            if changes:
                tagged(db, rid, "progress", run["participant_id"], "\n".join(changes),
                       event_type="exec_report", run_id=run["id"])
        if json.loads(run["params"]).get("_delivery_followup"):
            db.execute("UPDATE rooms SET phase='done' WHERE id=?", (rid,))
            report_delivery(db, room)
            return
        db.execute("UPDATE rooms SET execution_next=execution_next+1 WHERE id=?", (rid,))
        if room["auto_dev"] or run["stage_no"] + 1 >= len(json.loads(room["execution_plan"])):
            self.execute(db, self.s.find(db, rid), source)
        else:
            db.execute("UPDATE rooms SET phase='ready' WHERE id=?", (rid,))

    def merge(self, db, room, source):
        from backend.projects import worktree_runs

        rid = room["id"]
        tasks = {
            json.loads(r["params"]).get("_original_seat", r["participant_id"]): r
            for r in rows(
                db,
                "SELECT * FROM runs WHERE room_id=? AND source_id=? AND role='worktree' ORDER BY id",
                (rid, source),
            )
        }
        if not tasks or any(r["status"] != "completed" for r in tasks.values()):
            return
        params = [json.loads(r["params"]) for r in tasks.values()]
        try:
            tip = worktree_runs.integrate(
                self.s.root, self.s.workspace(rid), rid, source, params[0]["_base"], [p["_tip"] for p in params],
                seats=[r["participant_id"] for r in tasks.values()],
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            db.execute("UPDATE rooms SET phase='merge_conflict' WHERE id=?", (rid,))
            label, message, action = workflow_status.merge_feedback(str(exc))
            staging = worktree_runs.worktree_path(self.s.root, rid, f"merge-{source}")
            location = f"\n暂存目录：{staging}" if staging.is_dir() else ""
            tagged(db, rid, "error", "system", f"{label}：{message}\n{action}{location}", event_type="merge_conflict")
        else:
            db.execute("UPDATE rooms SET phase='done' WHERE id=?", (rid,))
            tagged(db, rid, "progress", "system", tip, event_type="exec_report")
            report_delivery(db, room)

    def pause_all(self, db, room):
        rid = room["id"]
        if flow := self.s.workflows.active(db, rid):
            return self.s.workflows.action(db, rid, flow["id"], dict(request_id=uuid.uuid4().hex,
                entry_id=flow["current_entry_id"], action="pause"))
        jobs = rows(db, "SELECT * FROM runs WHERE room_id=? AND status IN ('queued','running','stopping','waiting_user')", (rid,))
        if jobs:
            board = current_round(db, rid)
            if board and board["status"] == "interrupting":
                db.execute("UPDATE discussion_rounds SET status='interrupted' WHERE id=?", (board["id"],))
                db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (rid,))
            db.execute("UPDATE rooms SET pause_through=(SELECT max(id) FROM runs WHERE room_id=?),replacement_id=NULL,"
                       "ready_role=CASE WHEN phase='handoff' THEN 'pause' ELSE ready_role END WHERE id=?", (rid,rid))
            for job in jobs:
                if job["disposition"] != "advance":
                    self.cancel(db, job, "stop")
            if not room["discussion"] and any(not j["participant_id"] for j in jobs) and room["phase"] != "handoff":
                db.execute("UPDATE rooms SET phase=? WHERE id=?",
                           ("stopping" if any(j["status"] in ("running","stopping") for j in jobs) else "paused",rid))
            if room["phase"] == "handoff":
                self.finish_handoff(db,rid)
            if not room["pause_through"] or any(j["id"] > room["pause_through"] for j in jobs):
                tagged(db,rid,"control","user","全部暂停",event_type="pause_requested")
        return dict(pause_state=pause_state(db,self.s.find(db,rid)))

    def control(self, db, room, command, *, overrides=None):
        rid = room["id"]
        if command in ("暂停", "停止"):
            return self.pause_all(db, room)
        if room["phase"] == "handoff":
            raise ApiError(409, "旧任务退出前请等待阶段交接")
        board = current_round(db, rid)
        if command in ("只讨论", "恢复自动开发"):
            db.execute("UPDATE rooms SET auto_dev=? WHERE id=?", (command == "恢复自动开发", rid))
            if command == "只讨论" and room["phase"] in ("backend", "review", "frontend", "single", "worktree"):
                jobs = rows(
                    db,
                    "SELECT * FROM runs WHERE room_id=? AND role IN ('backend','review','frontend','single','worktree') "
                    "AND status IN ('queued','running','stopping')",
                    (rid,),
                )
                if jobs and all(j["status"] == "queued" for j in jobs):
                    for j in jobs:
                        self.cancel(db, j)
                    db.execute("UPDATE rooms SET phase='ready',ready_role=? WHERE id=?", (jobs[0]["role"], rid))
        elif command == "开始开发" and room["phase"] == "ready" and room["contract_id"]:
            db.execute("UPDATE rooms SET auto_dev=1 WHERE id=?", (rid,))
            self.execute(db, room, room["contract_id"])
        elif command == "重新讨论":
            jobs = rows(
                db,
                "SELECT * FROM runs WHERE room_id=? AND status IN ('queued','running','stopping','waiting_user') AND role!='direct'",
                (rid,),
            )
            if jobs:
                raise ApiError(409, "请先暂停当前任务，等待退出后修订方案")
            if board:
                db.execute("UPDATE discussion_rounds SET status='interrupted' WHERE id=?", (board["id"],))
            db.execute("UPDATE proposals SET status='superseded' WHERE room_id=? AND status='pending'", (rid,))
            source = late(db, rid, 0)
            if not source:
                raise ApiError(409, "请先输入题目")
            self.s.reset_plan(db, rid)
            self.start(db, self.s.find(db, rid), source)
        elif command in ("修改后端", "继续修改") and room["phase"] == "paused" and room["contract_id"]:
            if code_task_active(db, rid):
                raise ApiError(409, "已有代码任务，请等待退出后返工")
            last = current_stage_run(db, room)
            target = review_rework_target(room, last)
            source = room["contract_id"]
            if target and (command == "继续修改" or target[0] == "backend"):
                role, index = target
                source = review_feedback_id(db, last) or source
            elif command == "修改后端" and room["scope"] in ("backend", "fullstack"):
                role, index = "backend", None
                if room["execution_plan"]:
                    steps = json.loads(room["execution_plan"])
                    index = next((i for i in range(min(room["execution_next"], len(steps) - 1), -1, -1)
                                  if steps[i]["role"] == "backend"), None)
                    if index is None:
                        raise ApiError(409, "当前执行计划没有可重做的后端阶段")
            else:
                raise ApiError(409, "当前审查没有可返工的写入步骤")
            params = dict(overrides or {})
            if target:
                params["_rework_review_id"] = last["id"]
            db.execute("UPDATE rooms SET fixes=0,auto_dev=1 WHERE id=?", (rid,))
            if index is not None:
                db.execute("UPDATE rooms SET execution_next=? WHERE id=?", (index, rid))
                self.execute(db, self.s.find(db, rid), source, params=params)
            else:
                self.s.enqueue(db, rid, role, source, params=params)
        elif command == "继续" and not board:
            last = db.execute(
                "SELECT * FROM runs WHERE room_id=? AND role NOT IN ('direct','direct_review') "
                "AND coalesce(json_extract(params,'$._side_assignment'),0)=0 "
                "ORDER BY id DESC LIMIT 1",
                (rid,),
            ).fetchone()
            if not last:
                raise ApiError(409, "没有可继续的派发")
            self.member_action(db, room, last["participant_id"] or last["actor"], "retry", {"run_id": last["id"]})
        else:
            raise ApiError(409, "请按当前阶段操作，讨论中可对指定成员重试、跳过或更换会话")
        tagged(db, rid, "system", "system", command, event_type="control")
        return {"ok": True}

    def review_decision(self, db, room):
        if room["phase"] != "paused" or not room["contract_id"]:
            return None
        if blocked_writer(db, room["id"]):
            return None
        run = current_stage_run(db, room)
        if (not run or run["role"] != "review" or run["status"] != "failed" or not run["review_action_required"]
                or run["workflow_entry_id"] or self.s.workflows.active(db, room["id"])):
            return None
        if code_task_active(db, room["id"]):
            return None
        actions = []
        target = review_rework_target(room, run)
        if target:
            role, _ = target
            label = {"backend": "修改后端", "frontend": "修改前端"}.get(role, "修改实现")
            actions.append(dict(command="修改后端" if role == "backend" else "继续修改", label=label))
        actions.append(dict(command="重新讨论", label="重新讨论"))
        return dict(run_id=run["id"], actions=actions)

    def review_message(self, db, room, data):
        """Apply a decision to its review. Free text outside a review follows normal chat routing."""
        text = data.get("text")
        text = text.strip() if isinstance(text, str) else ""
        bound = "review_run_id" in data
        expected = data.get("review_run_id")
        if bound and (type(expected) is not int or expected <= 0):
            raise ApiError(400, "请提供有效的审查派发编号")
        if (data.get("mode", "soft") != "soft" or data.get("visibility", "public") != "public"
                or any(data.get(field) for field in ("targets", "refs", "attachment_ids", "task"))):
            if bound:
                raise ApiError(400, "审查操作需在全群单独提交")
            return None
        key = data.get("client_request_id", data.get("client_id"))
        if not isinstance(key, str) or not 0 < len(key) <= 128:
            raise ApiError(400, "需要消息 ID")
        overrides = data.get("overrides", {})
        if not isinstance(overrides, dict):
            raise ApiError(400, "临时参数需要对象")
        self.sources.validate_options(overrides)
        signature = input_fingerprint(text, "soft", [], "public", overrides, [], None, [], None)
        prior = db.execute("SELECT id,text,run_id,event_type,request_hash FROM events WHERE room_id=? AND client_id=?",
                           (room["id"], key)).fetchone()
        if prior:
            if prior["event_type"] == "review_decision":
                if (prior["text"] != text or bound and prior["run_id"] != expected or
                        (prior["request_hash"] != signature and (prior["request_hash"] is not None or overrides))):
                    raise ApiError(409, "消息 ID 已用于其他审查操作")
                return dict(ok=True, seq=prior["id"])
            if bound:
                raise ApiError(409, "消息 ID 已用于其他请求")
            return None
        decision = self.review_decision(db, room)
        if not decision or bound and expected != decision["run_id"]:
            if bound:
                raise ApiError(409, "这次审查已不在等待处理，请查看当前状态")
            return None
        commands = [a["command"] for a in decision["actions"]]
        command = "修改后端" if text == "继续修改" and "修改后端" in commands else text
        if command not in commands:
            if not bound and text != "继续修改":
                return None
            raise ApiError(409, "当前审查没有此返工路径，可选择重新讨论")
        run_id = decision["run_id"]
        seq = tagged(db, room["id"], "control", "user", text, event_type="review_decision", run_id=run_id, key=key,
                     fingerprint=signature)
        if room["discussion"]:
            self.control(db, room, command, overrides=overrides)
        else:
            run = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            self.s.control(db, room, run, command, overrides=overrides)
        return dict(ok=True, seq=seq)

    def open_native_settings(self, db, room, pid):
        from backend.agents import native_history
        _, src = self.effective(db, room, self.participant(db, room, pid), {})
        if src["kind"] not in ("cli", "local_profile") and not src.get("borrow_runner"):
            raise ApiError(400, "此席位没有原生 CLI 配置")
        client = "antigravity" if src["connection"] == "account" else src["runner"]
        home = native_history.client_home(client, src.get("account", {}).get("config_dir"))
        if not home.is_dir():
            raise ApiError(409, "该账号尚未初始化原生配置目录")
        path = home / ("config.toml" if client == "gpt" else "settings.json")
        editor = str(Path(os.environ["SystemRoot"]) / "System32/notepad.exe") if os.name == "nt" else (
            "open" if sys.platform == "darwin" else "xdg-open")
        subprocess.Popen([editor, str(path)])
        return {"client": client, "path": str(path)}

    def view_events(self, db, rid, after, before=None, *, run_id=None):
        # Read narrow rows for streamed text. Fetch full metadata only for the first
        # row of each visible group, retaining the last fragment's cursor for SSE.
        ids, groups, fragments = [], {}, []
        previous = None
        last = after
        scope = "AND run_id=? " if run_id is not None else ""
        params = (rid, after, before - 1 if before else 2**63 - 1)
        stream = db.execute(
            "SELECT id,actor,run_id,CASE WHEN kind='delta' THEN text END "
            "FROM events WHERE room_id=? AND id>? AND id<=? AND visibility!='private' "
            "AND kind NOT IN ('reasoning_delta','review_read') AND event_type IS NOT 'reasoning_delta' "
            + scope + "ORDER BY id",
            params + ((run_id,) if run_id is not None else ()),
        )
        stream.row_factory = None
        for seq, actor, run_id, fragment in stream:
            key = (actor, run_id) if fragment is not None else None
            if key and key == previous:
                fragments.append(fragment)
                last = seq
            else:
                if fragments:
                    groups[ids[-1]] = last, "".join(fragments)
                    fragments.clear()
                ids.append(seq)
                previous = key
        if fragments:
            groups[ids[-1]] = last, "".join(fragments)
        events = []
        if not ids:
            return events
        for row in db.execute("SELECT * FROM events WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
                              (json.dumps(ids),)):
            event = event_data(row, self.native_approvals, db=db)
            if group := groups.get(row["id"]):
                event["id"] = event["seq"] = group[0]
                event["text"] += group[1]
            events.append(event)
        return events

    @staticmethod
    def discussion_view(db, room):
        return dict(config(room), configured=bool(room["discussion"]), rounds=rows(
            db, "SELECT id,revision,round_no,cutoff,status FROM discussion_rounds WHERE room_id=? ORDER BY id",
            (room["id"],)))

    def chat_view(self, rid, query):
        after = event_cursor(query.get("after", "0"))
        before = event_cursor(query["before"]) if "before" in query else None
        limit = event_cursor(query["limit"]) if "limit" in query else None
        include = event_cursor(query["include"]) if "include" in query else None
        compact = query.get("compact") == "1"
        if limit is not None and not 1 <= limit <= 200:
            raise ApiError(400, "每页消息数应为 1 至 200")
        if before == 0 or before and after or include is not None and (not include or after or not limit):
            raise ApiError(400, "历史消息游标组合无效")
        with self.s.tx() as db:
            room = self.s.find(db, rid)
            if after and not db.execute(
                "SELECT 1 FROM events WHERE room_id=? AND id=? AND visibility!='private' "
                "AND kind NOT IN ('reasoning_delta','review_read') AND event_type IS NOT 'reasoning_delta'", (rid, after)
            ).fetchone():
                after = 0
            floor = after
            if limit and not after:
                # Count conversation entries, not raw fragments. End the preceding
                # page on a complete message so a delta group cannot straddle pages.
                upper = before - 1 if before else 2**63 - 1
                if include:
                    upper = min(upper, include)
                if not before:
                    active = db.execute("SELECT min(cutoff) FROM runs WHERE room_id=? AND visibility!='private' "
                                        "AND status IN ('running','stopping','waiting_user')", (rid,)).fetchone()[0]
                    if active:
                        upper = min(upper, active)
                boundary = db.execute(
                    "SELECT id FROM events WHERE room_id=? AND id<=? AND kind IN " + CONTENT +
                    " AND visibility!='private' AND event_type IS NOT 'reasoning_delta' ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (rid, upper, limit)).fetchone()
                floor = boundary[0] if boundary else 0
            history_before = floor + 1 if floor and not after else None
            if before:
                page = self.s.room_snapshot(room, floor, before=before)
                events = history_previews(page["events"], page["runs"]) if compact else page["events"]
                return dict(events=events, history_before=history_before)
            view = self.s.workbench.chat(room, floor)
            cursor = view["events"][-1]["id"] if view["events"] else after
            if compact and not after:
                view["events"] = history_previews(view["events"], view["runs"])
            # Addenda and deferred questions can be reclassified after insertion.
            # Native decisions also expire without changing the original event id.
            updates = [event_data(e, self.native_approvals, db=db) for e in db.execute(
                "SELECT * FROM events WHERE room_id=? AND id<=? AND visibility!='private' "
                "AND event_type IN ('native_approval','question_deferred','proposal_addendum') "
                "UNION ALL SELECT * FROM events WHERE room_id=? AND id<=? AND visibility!='private' "
                "AND event_type IN ('user_interjection','workflow_seat_note') AND superseded_by>? ORDER BY id",
                (rid, after, rid, after, after)
            )] if after else []
            return dict(view, after=after, updates=updates, history_before=history_before, compact=compact,
                        cursor=cursor, **trigger_presets.summary(db, rid),
                        discussion=self.discussion_view(db, room),
                        stage_actions=self.stage_options(db, room),
                        execution_trace=execution_trace(db, room, pause=view["chat"]["pause_state"]))

    def route(self, method, path, data, *, query=None):
        address = urlsplit(path)
        if query is None:
            query = {key: values[-1] for key, values in parse_qs(address.query).items()}
        parts = address.path.strip("/").split("/")
        if parts[0] != "api":
            return None
        workflow = self.s.workflows.route(method, parts, data, query=query)
        if workflow is not None:
            return workflow
        if method == "GET" and parts[1:] == ["skills"]:
            return 200, skills.catalog(None, self.s.skill_library)
        if method == "POST" and parts[1:] == ["skills", "import"]:
            return 201, skills.import_skill(self.s.skill_library, data)
        if len(parts) < 3 or parts[1] != "chats":
            return self.sources.route(method, parts[1:], data)
        rid = parts[2]
        tail = parts[3:]
        if method == "GET" and tail == ["view"]:
            return 200, self.chat_view(rid, query)
        if (method == "DELETE" and not tail) or tail in (["native-sync"], ["folder"]):
            return None
        with self.s.tx() as db:
            room = self.s.find(db, rid)
            if method == "GET" and len(tail) == 3 and tail[0] == "runs" and tail[2] == "activity":
                run_id = event_cursor(tail[1])
                if not db.execute("SELECT 1 FROM runs WHERE id=? AND room_id=? AND visibility!='private'",
                                  (run_id, rid)).fetchone():
                    raise ApiError(404, "找不到这次公开派发")
                return 200, dict(events=self.view_events(db, rid, 0, run_id=run_id))
            if tail == ["coordination"] and method in ("POST", "GET"):
                if method == "POST":
                    coordination.configure(self.s, db, room, data)
                return 200, coordination.view(db, rid)
            if method == "GET" and tail == ["completion-reports"]:
                return 200, dict(reports=completion.history(db, rid))
            if method == "POST" and tail == ["messages"] and (
                    data.get("task") == "liaison" or "resume_task_id" in data or "continuation" in data):
                return 200, self.input(db, room, data)
            if method == "GET" and len(tail) == 2 and tail[0] == "completion-reports":
                return 200, dict(report=completion.get(db, rid, event_cursor(tail[1])))
            if method == "POST" and tail == ["messages"] and (
                "review_run_id" in data or str(data.get("text", "")).strip() in ("继续修改", "修改后端", "重新讨论")
            ):
                result = self.review_message(db, room, data)
                if result is not None:
                    return 200, result
            if method == "POST" and tail == ["messages"] and data.get("mode") == "note":
                return 200, self.input(db, room, data)
            if method == "GET" and tail == ["stage-actions"]:
                return 200, self.stage_options(db, room)
            if method == "POST" and len(tail) == 3 and tail[0] == "events" and tail[2] == "withdraw":
                return 200, self.withdraw_supplement(db, room, event_cursor(tail[1]), data)
            if flow := self.s.workflows.active(db, rid):
                if method == "POST" and tail == ["messages"]:
                    if not data.get("targets") and str(data.get("text", "")).strip() in ("停止", "暂停"):
                        return 200, self.pause_all(db, room)
                    return 200, self.input(db, room, data)
                if (method == "POST" and len(tail) == 3 and tail[0] == "participants"
                        and tail[2] in ("retry", "stop") and "run_id" in data):
                    task_id = data["run_id"]
                    task = type(task_id) is int and db.execute(
                        "SELECT role,workflow_entry_id FROM runs WHERE id=? AND room_id=? AND participant_id=?",
                        (task_id, rid, tail[1])).fetchone()
                    if task and task["role"] == "direct" and not task["workflow_entry_id"]:
                        return 200, self.member_action(db, room, tail[1], tail[2], data)
                    if not task or task["workflow_entry_id"] != flow["current_entry_id"]:
                        raise ApiError(409, "该派发不属于此席位的当前工作流步骤")
                    return 200, self.member_action(db, room, tail[1], tail[2], data)
                if method == "POST" and (tail and tail[0] in ("advance", "alignment", "execution", "proposals") or
                                        len(tail) == 3 and tail[0] == "participants" and tail[2] in ("retry", "skip")):
                    raise ApiError(409, "请使用工作流的节点操作接口，旧阶段操作不能推进工作流")
                if method == "POST" and len(tail) == 3 and tail[0] == "participants" and tail[2] == "stop":
                    return 200, self.pause_all(db, room)
            match method, tail:
                case ("GET" | "PATCH"), ["discussion"]:
                    if method == "PATCH":
                        self.settings(db, room, data)
                        room = self.s.find(db, rid)
                    return 200, self.discussion_view(db, room)
                case ("GET" | "POST" | "PATCH" | "DELETE"), ["participants", *p] if len(p) <= 1:
                    if method in ("PATCH", "DELETE") and not p or method == "POST" and p:
                        raise ApiError(405, "需要指定正确的席位接口")
                    return (201 if method == "POST" else 200), self.seat(
                        db, room, method, p[0] if p else None, data
                    )
                case ("POST" | "GET"), ["participants", pid, "sessions"]:
                    return 200, self.sessions(db, room, pid, method, data)
                case "GET", ["participants", pid, "models"]:
                    opts, src = self.effective(db, room, self.participant(db, room, pid), {}, catalog_only=True)
                    return 200, self.sources.agent_catalog(src["agent_id"], opts)
                case "POST", ["participants", pid, "questions", q, "answer"] if q.isdigit():
                    return 200, self.answer(db, room, pid, int(q), data)
                case ("GET" | "PATCH"), ["participants", pid, "native-permissions"]:
                    _, src = self.effective(db, room, self.participant(db, room, pid), {}, catalog_only=True)
                    return 200, native_modes.settings(db, room, pid, src, data if method == "PATCH" else None)
                case "POST", ["participants", pid, "native-settings"]:
                    fields(data, ())
                    return 200, self.open_native_settings(db, room, pid)
                case "POST", ["runs", run_id, "visible"] if run_id.isdigit():
                    seen, error = data.get("visible_ms"), data.get("clock_error_ms")
                    now = time.time_ns() // 1_000_000
                    first = db.execute("SELECT first_output_ms FROM runs WHERE room_id=? AND id=? AND visibility!='private'",
                                       (rid, int(run_id))).fetchone()
                    if not first:
                        raise ApiError(404, "运行不存在")
                    if (type(seen) is not int or type(error) is not int or not 0 <= error <= 30000 or not first[0]
                            or seen < first[0] - error or seen > now + error):
                        raise ApiError(400, "首屏回执或校时误差无效")
                    db.execute("UPDATE runs SET visible_ms=?,clock_error_ms=? WHERE id=? AND (visible_ms IS NULL OR visible_ms>?)",
                               (max(seen, first[0]), error, int(run_id), max(seen, first[0])))
                    return 200, {"ok": True}
                case ("POST" | "GET"), ["sessions"]:
                    targets = data.get("targets", [s["id"] for s in seats(db, rid)])
                    if (
                        not isinstance(targets, list)
                        or not targets
                        or not all(isinstance(i, str) for i in targets)
                        or len(set(targets)) != len(targets)
                    ):
                        raise ApiError(400, "会话操作需要有效的席位列表")
                    options = {k: v for k, v in data.items() if k != "targets"}
                    return 200, {pid: self.sessions(db, room, pid, method, options) for pid in targets}
                case "POST", ["participants", pid, ("stop" | "retry" | "skip") as action]:
                    if not room["discussion"]:
                        legacy = db.execute(
                            "SELECT * FROM runs WHERE room_id=? AND actor=? AND participant_id IS NULL "
                            "ORDER BY id DESC LIMIT 1",
                            (rid, pid),
                        ).fetchone()
                        directed = db.execute(
                            "SELECT id FROM runs WHERE room_id=? AND participant_id=? ORDER BY id DESC LIMIT 1",
                            (rid, pid),
                        ).fetchone()
                        if legacy and (
                            data.get("run_id") == legacy["id"]
                            or not data.get("run_id")
                            and (legacy["status"] in ACTIVE or not directed or legacy["id"] > directed[0])
                        ):
                            if action == "stop" and legacy["status"] in ACTIVE:
                                self.cancel(db, legacy)
                                db.execute("UPDATE rooms SET phase=? WHERE id=?", (
                                    "stopping" if legacy["status"] in ("running","stopping") else "paused", rid))
                            elif (
                                action == "retry"
                                and room["phase"] == "paused"
                                and legacy["status"] in ("failed", "interrupted")
                                and not legacy["review_action_required"]
                            ):
                                if db.execute("SELECT 1 FROM runs WHERE retry_of=?", (legacy["id"],)).fetchone():
                                    raise ApiError(409, "该轮已有接替或重试，请查看最新运行")
                                self.s.control(db, room, legacy, "继续")
                            elif (
                                action == "skip"
                                and legacy["role"] == "debate"
                                and legacy["status"] in ACTIVE + ("failed", "interrupted")
                            ):
                                self.cancel(db, legacy, "skip")
                                if legacy["status"] not in ("running", "stopping"):
                                    self.s.enqueue(db, rid, "synthesis", legacy["source_id"])
                            else:
                                raise ApiError(409, "该阶段不能执行所选操作")
                            return 200, {"ok": True}
                    return 200, self.member_action(db, room, pid, action, data)
                case "POST", ["participants", pid, "command"]:
                    return 200, self.input(db, room, dict(data, targets=[pid]))
                case "GET", ["participants", pid, "private"]:
                    self.participant(db, room, pid)
                    scope = (" FROM events WHERE room_id=? AND visibility='private' AND EXISTS "
                             "(SELECT 1 FROM json_each(targets) WHERE value=?)")
                    result = {
                        "attachment_deliveries": media.receipts(db, rid, pid),
                        "runs": rows(
                            db,
                            "SELECT id,role,status,error,model_used,duration_ms FROM runs WHERE room_id=? AND participant_id=? AND visibility='private' ORDER BY id",
                            (rid, pid),
                        ),
                    }
                    if query.get("compact") == "1":
                        result["cursor"] = db.execute("SELECT MAX(id)" + scope, (rid, pid)).fetchone()[0] or 0
                        scope += " AND kind NOT IN ('delta','reasoning_delta','review_read') AND event_type IS NOT 'reasoning_delta'"
                    result["events"] = [
                        event_data(e, self.native_approvals)
                        for e in db.execute("SELECT *" + scope + " ORDER BY id", (rid, pid))
                    ]
                    return 200, result
                case "POST", ["events", seq, "forward"] if seq.isdigit():
                    event = media.read_event(db, rid, int(seq), data.get("from_participant"))
                    available = [m["id"] for m in json.loads(event["attachments"])]
                    chosen = data.get("attachment_ids", available)
                    if (not isinstance(chosen, list) or any(a not in available for a in chosen)
                            or not data.get("targets") and data.get("visibility") != "public"):
                        raise ApiError(400, "请选择本条消息的资料及目标席位或全群")
                    whole = "attachment_ids" not in data
                    note = data.get("text", "")
                    if not isinstance(note, str):
                        raise ApiError(400, "转交说明须为文本")
                    text = "\n\n".join(t for t in (event["text"] if whole else "", note) if t)
                    packet = dict(data, text=text, attachment_ids=chosen)
                    if (classic_group_input(room, packet) and not self.s.workflows.active(db, rid)
                            and not self.s.workflows.completed(db, room) and not self.s.workflows.start_revision(db, room)):
                        return 200, self.s.legacy_post(rid, packet, forward=int(seq))
                    result = self.input(db, room, packet, forward=int(seq))
                    db.execute("UPDATE events SET forwarded_from=? WHERE id=?", (int(seq), result["seq"]))
                    return 200, result
                case "POST", ["events", seq, "publish"] if seq.isdigit():
                    row = db.execute(
                        "SELECT * FROM events WHERE room_id=? AND id=? AND visibility='private' AND kind='whisper'",
                        (rid, int(seq)),
                    ).fetchone()
                    if not row:
                        raise ApiError(404, "没有可公开的私聊发言")
                    return 201, {
                        "seq": tagged(db, rid, "published", row["actor"], row["text"], event_type="published")
                    }
                case "POST", ["alignment"]:
                    return 200, self.align(db, room, data)
                case "GET", ["skills"]:
                    return 200, skills.catalog(self.s.workspace(rid), self.s.skill_library)
                case "GET", ["execution", "trace"]:
                    return 200, execution_trace(db, room)
                case "POST", ["pause"]:
                    return 200, self.pause_all(db, room)
                case "POST", ["advance"]:
                    return 200, self.advance_stage(db, room, data)
                case "GET", ["proposals"]:
                    return 200, {"proposals": proposals(db, rid)}
                case "GET", ["plan-history", *items] if len(items) <= 1:
                    from backend.plan_history import history
                    return 200, history(db, room, *items)
                case "POST", ["proposals", v, ("approve" | "reject") as action] if v.isdigit():
                    return 200, self.decide(db, room, int(v), action, data)
                case "POST", ["execution", "start"]:
                    return 200, self.control(db, room, "开始开发")
                case "POST", ["execution", "revise"]:
                    return 200, self.control(db, room, "重新讨论")
                case "POST", ["execution", "merge"] if room["phase"] == "merge_conflict":
                    self.merge(db, room, room["contract_id"])
                    return 200, {"phase": self.s.find(db, rid)["phase"]}
                case "POST", ["messages"]:
                    from backend.room_app import CONTROLS

                    text = data.get("text", "" if data.get("attachment_ids") else None)
                    if not isinstance(text, str):
                        raise ApiError(400, "需要正文")
                    targeted = data.get("targets") or text.lstrip().startswith("@")
                    words = text.split(maxsplit=2)
                    switching = words and words[0] in ("新聊天", "切换聊天", "聊天列表")
                    if (not targeted and not switching and text.strip() not in CONTROLS
                            and data.get("mode", "soft") == "soft" and self.s.workflows.start_revision(db, room)):
                        return 200, self.input(db, room, data)
                    if self.s.workflows.completed(db, room) and (
                        text not in CONTROLS or text in WORKFLOW_FOLLOWUPS
                    ):
                        return 200, self.input(db, room, data)
                    if data.get("attachment_ids"):
                        if not targeted and classic_group_input(room, data):
                            return 200, self.s.legacy_post(rid, dict(data, text=text))
                        return 200, self.input(db, room, data)
                    if room["phase"] == "handoff" and (text in CONTROLS or data.get("mode") == "interrupt") and not targeted:
                        if text not in ("暂停", "停止"):
                            raise ApiError(409, "阶段正在交接，请等待旧任务退出")
                        return 200, self.pause_all(db, room)
                    if room["discussion"] and (text in CONTROLS or switching) and not targeted:
                        key = data.get("client_request_id", data.get("client_id"))
                        if not isinstance(key, str) or not 0 < len(key) <= 128:
                            raise ApiError(400, "需要消息 ID")
                        existing = db.execute(
                            "SELECT id,text,kind FROM events WHERE room_id=? AND client_id=?", (rid, key)
                        ).fetchone()
                        if existing:
                            if existing["text"] != text or existing["kind"] != "control":
                                raise ApiError(409, "消息 ID 已用于不同内容")
                            return 200, {"ok": True, "seq": existing["id"]}
                        seq = self.s.event(db, rid, "control", "user", text, client_id=key)
                        if switching:
                            members = [s["id"] for s in seats(db, rid)]
                            if words == ["聊天列表"]:
                                result = {pid: self.sessions(db, room, pid, "GET", {}) for pid in members}
                                tagged(
                                    db,
                                    rid,
                                    "system",
                                    "system",
                                    "\n".join(
                                        f"{pid} · {row['name']}"
                                        for pid, group in result.items()
                                        for row in group["sessions"]
                                    ),
                                )
                                return 200, result
                            if len(words) != 3:
                                raise ApiError(400, "请提供席位或全部，以及聊天名称")
                            who = words[1] if words[1] in members else words[1].lower()
                            targets = members if who == "全部" else [who]
                            for pid in targets:
                                self.sessions(
                                    db,
                                    room,
                                    pid,
                                    "POST",
                                    {"name": words[2], "action": "new" if words[0] == "新聊天" else "switch"},
                                )
                            return 200, {"ok": True, "seq": seq}
                        return 200, {**self.control(db, room, text), "ok": True, "seq": seq}
                    if (
                        room["discussion"]
                        or not targeted and not switching and text not in CONTROLS and data.get("mode", "soft") == "soft"
                        and room["phase"] in (*STAGES, "ready", "handoff", "awaiting_approval", "scope_review")
                        or targeted
                        or words and words[0] in CHAT_ACTIONS
                        or data.get("mode") == "note"
                        or data.get("visibility") == "private"
                    ):
                        return 200, self.input(db, room, data)
                    if data.get("mode") == "interrupt":
                        active = db.execute(
                            "SELECT * FROM runs WHERE room_id=? AND participant_id IS NULL AND status IN "
                            "('queued','running','stopping')",
                            (rid,),
                        ).fetchone()
                        if active and active["role"] in ("intake", "debate", "synthesis"):
                            # Record the input through the ordinary idempotent intake before cancelling.
                            plain = {
                                "text": text,
                                "client_id": data.get("client_request_id", data.get("client_id")),
                            }
                            prior = db.execute(
                                "SELECT text FROM events WHERE room_id=? AND client_id=?", (rid, plain["client_id"])
                            ).fetchone()
                            result = self.s.post(rid, plain)
                            if not prior:
                                self.cancel(db, active, "restart")
                                if active["status"] == "queued":
                                    self.s.enqueue(db, rid, "intake", latest(db, rid))
                            return 200, result
                        if active:
                            raise ApiError(409, "写入期间请先暂停并核对已写文件，再修订方案")
                        return 200, self.s.post(
                            rid, {"text": text, "client_id": data.get("client_request_id", data.get("client_id"))}
                        )
        return None
