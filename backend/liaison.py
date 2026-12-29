"""Seat questions and workflow supplements. Only the native reader owns its transport."""

import json
from collections import deque
from contextlib import contextmanager

from backend import coordination, liaison_dispatch, media
from backend.projects import file_library
from backend.room_context import excerpt
from backend.workbench import ApiError


def edit_blocker(service, db, room, run, src, settings):
    """Called under the scheduler lock before this direct turn reserves the workspace."""
    from backend.framework import seats

    pid = run["participant_id"]
    if room["liaison_edit_seat"] != pid or coordination.liaison(room, seats(db, room["id"])) != pid:
        return "本群已关闭直改或更换了对接人"
    if src["kind"] in ("api", "webhook") and not src.get("borrow_runner"):
        return "该连接没有本地文件工具"
    permissions = settings.get("native_permissions") or {}
    if (permissions.get("mode") in ("read-only", "plan", "no-tools")
            or permissions.get("agent") == "plan"
            or src.get("adapter") == "aider" and permissions.get("mode") == "ask"):
        return "客户端当前为只读、计划模式或已禁用工具"
    flow = service.workflows.active(db, room["id"])
    if flow and flow["status"] != "waiting_human":
        return "本群工作流正在运行或停止中"
    if db.execute(
        "SELECT 1 FROM workflow_runs w JOIN rooms c ON c.id=w.room_id "
        "JOIN workflow_entries e ON e.id=w.current_entry_id WHERE c.project_id=? "
        "AND w.status IN ('running','waiting_human','stopping') "
        "AND e.base_commit IS NOT NULL AND e.merge_commit IS NULL LIMIT 1", (room["project_id"],)
    ).fetchone():
        return "本项目有尚未合并的并行工作树"
    if db.execute(
        "SELECT 1 FROM runs r JOIN rooms c ON c.id=r.room_id WHERE c.project_id=? AND r.id!=? AND ("
        "r.exit_guard IS NOT NULL OR (r.workflow_entry_id IS NOT NULL AND r.status='needs_review') OR "
        "(r.status IN ('queued','running','stopping','waiting_user') AND ("
        "r.role IN ('backend','review','frontend','single','worktree','direct_review') OR "
        "(r.role='direct' AND json_extract(r.effective_params,'$.liaison_edit')=1)))) LIMIT 1",
        (room["project_id"], run["id"]),
    ).fetchone():
        return "本项目有写入或审查任务尚未结束"
    return None


def bind_question(db, rid, pid, seq, flow):
    """Pin the public session at send time, even when the workflow advances before delivery."""
    owner = db.execute(
        "SELECT r.id FROM runs r LEFT JOIN workflow_entries e ON e.id=r.workflow_entry_id "
        "WHERE r.room_id=? AND coalesce(r.participant_id,r.actor)=? AND r.visibility!='private' "
        "AND r.chat_id IS NOT NULL AND (r.status='running' OR e.workflow_run_id=?) "
        "ORDER BY (r.status='running') DESC,r.id DESC LIMIT 1",
        (rid, pid, flow["id"] if flow else None)).fetchone()
    if owner:
        db.execute("UPDATE events SET owner_run_id=? WHERE id=?", (owner[0], seq))


def binding(db, row, src, routes):
    owner = db.execute("SELECT r.chat_id,r.agent_id,r.status,r.workflow_entry_id,"
                       "coalesce(r.participant_id,r.actor) participant_id FROM events e "
                       "JOIN runs r ON r.id=e.owner_run_id AND r.room_id=e.room_id "
                       "WHERE e.id=? AND e.room_id=? AND r.visibility!='private'",
                       (row["source_id"], row["room_id"])).fetchone()
    if not owner:
        return None
    if owner["agent_id"] != src["agent_id"] or owner["participant_id"] != row["participant_id"]:
        raise ValueError("对接席位的 Agent 已变更，请重新选择对接人")
    bind = db.execute("SELECT * FROM chats WHERE id=? AND room_id=? AND actor NOT LIKE 'private:%'",
                      (owner["chat_id"], row["room_id"])).fetchone()
    route = db.execute("SELECT native FROM session_routes WHERE binding_id=? AND route IN (?,?) "
                       "ORDER BY (route=?) DESC LIMIT 1", (owner["chat_id"], *routes, src["route"])).fetchone()
    # A pause can precede the first session event. Only reuse a genuinely empty
    # binding on the account pinned in that step, never an unrelated active chat.
    if (bind and not route and owner["workflow_entry_id"] and owner["status"] in ("interrupted", "failed")
            and not bind["native"] and not bind["account_native"]
            and not db.execute("SELECT 1 FROM session_routes WHERE binding_id=?", (bind["id"],)).fetchone()):
        from backend.workflows import Workflows
        _, _, snap, node = Workflows.context(db, owner["workflow_entry_id"])
        saved = snap["agents"][node["id"]].get(owner["participant_id"])
        if saved and saved["source"]["route"] in routes:
            return bind, None
    if not bind or not route:
        raise ValueError("原会话无法恢复或账号已变更，未另开会话")
    return bind, route["native"]


def briefing(db, room, run):
    """Compact, public evidence. Do not forward tool arguments, private chats or reasoning."""
    from backend.room_app import WORKFLOW_NODE_NAME

    lines = [f"群阶段 {room['phase']}"]
    rows = db.execute(
        f"SELECT id,actor,role,status,{WORKFLOW_NODE_NAME} FROM runs WHERE room_id=? AND id<>? "
        "AND visibility='public' AND role!='direct' ORDER BY id DESC LIMIT 8",
        (room["id"], run["id"]))
    for row in rows:
        last = db.execute(
            "SELECT CASE WHEN kind='tool' THEN json_extract(tool_receipt,'$.name') "
            "ELSE substr(text,1,180) END FROM events WHERE run_id=? AND visibility='public' "
            "AND kind IN ('tool','message','progress','error') AND event_type IS NOT 'member_status' "
            "AND event_type IS NOT 'native_approval' "
            "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
        step = row["workflow_node_name"] or row["role"]
        detail = f" · {last[0]}" if last and last[0] else ""
        lines.append(f"@{row['actor']} {step} {row['status']}{detail}")
    return "\n".join(lines)


def question(service, db, room, run, seq, text):
    return ("用户向你这个对接人插话。处理后继续原任务，保留原交付格式和选线。若已提交原任务结果，不重复提交。"
            + liaison_dispatch.instructions(service, db, room, run, seq)
            + "\n" + briefing(db, room, run) + f"\n[user][#{seq}] {text}")


def offer_mention(framework, db, rid, pid, seq):
    """One durable offer per addressed seat, including during native startup."""
    from backend.framework import tagged

    window = framework.live_turns.get((rid, pid))
    run = window.run if window else next((
        r for r in framework.s.claimed.values()
        if r["room_id"] == rid and (r["participant_id"] or r["actor"]) == pid and r["visibility"] != "private"
    ), None)
    if not run or run["visibility"] == "private":
        return False
    cancel = framework.s.active.get(run["id"])
    params = json.loads(run["params"])
    if (params.get("_peer") or params.get("_smart_followup") or not cancel or cancel.is_set()
            or not db.execute("SELECT 1 FROM runs WHERE id=? AND status='running'", (run["id"],)).fetchone()):
        return False
    tagged(db, rid, "progress", pid, "正在插入本轮", event_type="mention_pending",
           run_id=run["id"], visibility="directed", targets=[pid], refs=[seq])
    run["_has_mentions"] = True
    if window:
        window.pending.append(seq)
    return True


def pending_mentions(db, run):
    return [r[0] for r in db.execute(
        "SELECT json_extract(refs,'$[0]') FROM events WHERE room_id=? AND id>? AND run_id=? "
        "AND event_type='mention_pending' ORDER BY id", (run["room_id"], run["cutoff"] or 0, run["id"]))]


def defer_mentions(db, run):
    """Only offers never taken by a transport may fall back after exit or restart."""
    from backend.framework import enqueue

    for seq in pending_mentions(db, run):
        seat = run["participant_id"] or run["actor"]
        note = db.execute("SELECT visibility FROM events WHERE room_id=? AND id=? AND event_type='user_command' "
                          "AND visibility!='private' AND superseded_by IS NULL AND ? IN (SELECT value FROM json_each(targets))",
                          (run["room_id"], seq, seat)).fetchone()
        if note:
            enqueue(db, run["room_id"], seat, "direct", seq, seq, visibility=note["visibility"])


class LiveTurn:
    """Window between native start and completion, with at most one unacknowledged request."""

    def __init__(self, framework, run, cancel):
        from backend.framework import DISCUSSION_ROLES, STAGES, keeps_main_stage

        self.service = framework.s
        self.windows = framework.live_turns
        self.run, self.cancel = run, cancel
        self.key = run["room_id"], run["participant_id"] or run["actor"]
        self.broadcast = (run["visibility"] == "public" and not keeps_main_stage(run)
                          and (run["workflow_entry_id"] is not None or run["role"] in STAGES or run["role"] in DISCUSSION_ROLES))
        self.pending = deque()
        self.inflight = None
        self.supplement = None
        self.mention = None

    @contextmanager
    def open(self):
        with self.service.condition:
            if self.broadcast:
                # Include messages received while starting the CLI, after the original
                # request body was frozen but before this turn could accept input.
                self.pending.extend(row[0] for row in self.service.db.execute(
                    "SELECT id FROM events WHERE room_id=? AND id>? AND visibility='public' "
                    "AND event_type='user_interjection' AND superseded_by IS NULL AND json_array_length(refs)=0 "
                    "AND id NOT IN (SELECT value FROM json_each(?)) ORDER BY id",
                    (self.key[0], self.run["cutoff"], self.run["supplement_ids"] or "[]")))
            if self.run.get("_has_mentions"):
                self.pending = deque(sorted(set(self.pending).union(pending_mentions(self.service.db, self.run))))
            self.windows[self.key] = self
        try:
            yield self
        finally:
            with self.service.tx() as db:
                self.windows.pop(self.key, None)
                if self.inflight:
                    self.settle("uncertain")
                self.defer(db)

    def offer(self, db, seq):
        if self.cancel.is_set() or json.loads(self.run["params"]).get("_peer") or not db.execute(
            "SELECT 1 FROM runs WHERE id=? AND status='running' AND NOT EXISTS "
            "(SELECT 1 FROM runs WHERE room_id=? AND participant_id=? AND status='queued' "
            "AND json_extract(params,'$._liaison')=1)", (self.run["id"], *self.key)
        ).fetchone():
            return False
        self.pending.append(seq)
        return True

    def take(self):
        if self.inflight or not self.pending:
            return None
        # Never send from the request thread, or hold the DB lock across pipe IO.
        with self.service.tx() as db:
            while self.pending and not self.cancel.is_set():
                seq = self.pending.popleft()
                row = self.committed(db, seq)
                if row:
                    text = question(self.service, db, self.service.find(db, self.key[0]), self.run, seq, row[0])
                    self.inflight = seq
                    return text
                if self.run.get("_has_mentions") and (text := self.take_mention(db, seq)):
                    return text
                if not self.broadcast:
                    continue
                note = db.execute("SELECT text,attachments FROM events WHERE room_id=? AND id=? "
                                  "AND visibility='public' AND event_type='user_interjection' AND superseded_by IS NULL",
                                  (self.key[0], seq)).fetchone()
                if not note:
                    continue
                files = [dict(f, event_id=seq) for f in json.loads(note["attachments"] or "[]")]
                if files and not file_library.permitted(db, self.run):
                    for f in files:
                        media.track_reference(db, self.run["id"], f["id"], seq, False)
                    files = []
                    reference = "\n本席位无权读取所附资料。"
                else:
                    reference = media.reference_text(files)
                self.inflight = seq
                self.supplement = [f["id"] for f in files]
                if not reference:
                    return note["text"]
                return f"[user][#{seq}] {note['text']}" + reference

    def committed(self, db, seq):
        return db.execute("SELECT text FROM events WHERE id=? AND room_id=? AND owner_run_id=? "
                          "AND event_type='liaison_question'", (seq, self.key[0], self.run["id"])).fetchone()

    def take_mention(self, db, seq):
        from backend.framework import CONTENT

        rid, pid = self.key
        note = db.execute(
            "SELECT text,visibility,refs,attachments FROM events WHERE room_id=? AND id=? AND actor='user' "
            "AND event_type='user_command' AND visibility!='private' AND superseded_by IS NULL "
            "AND ? IN (SELECT value FROM json_each(targets))", (rid, seq, pid)).fetchone()
        if not note:
            return None
        # Persist the hand-off before pipe IO. A disconnect from here on is ambiguous.
        if not db.execute("UPDATE events SET event_type='mention_sending' WHERE room_id=? AND id>? AND run_id=? "
                          "AND event_type='mention_pending' AND json_extract(refs,'$[0]')=?",
                          (rid, seq, self.run["id"], seq)).rowcount:
            return None
        lines = ["用户在当前任务中点名你。及时回应并按要求调整，保留当前职责、权限和原任务交付格式。"
                 "这是定向插话，不授予对接人权限，不能代替工作流选线。",
                 f"[user][#{seq}] {note['text']}"]
        files = {f["id"]: dict(f, event_id=seq) for f in json.loads(note["attachments"])}
        for ref in dict.fromkeys(json.loads(note["refs"])):
            quoted = db.execute(
                "SELECT text,attachments FROM events WHERE room_id=? AND id=? AND superseded_by IS NULL "
                f"AND kind IN {CONTENT} AND event_type IS NOT 'native_approval' "
                "AND id>=coalesce((SELECT history_floor FROM rooms WHERE id=?),0) AND (visibility='public' OR "
                "(visibility='directed' AND ? IN (SELECT value FROM json_each(targets))))", (rid, ref, rid, pid)).fetchone()
            if quoted:
                lines.append(f"引用 #{ref}：{excerpt(quoted['text'], 4000)}")
                for f in json.loads(quoted["attachments"]):
                    files.setdefault(f["id"], dict(f, event_id=ref))
        files = list(files.values())
        if files and not file_library.permitted(db, self.run):
            for f in files:
                media.track_reference(db, self.run["id"], f["id"], f["event_id"], False)
            files = []
            lines.append("本席位无权读取所附资料。")
        self.inflight = seq
        self.mention = note["visibility"], files
        return "\n".join(lines) + media.reference_text(files)

    def settle(self, outcome, reply=""):
        from backend.framework import enqueue, tagged

        with self.service.tx() as db:
            seq, self.inflight = self.inflight, None
            if self.mention is not None:
                visibility, files = self.mention
                self.mention = None
                rid, pid = self.key
                if outcome == "rejected" and db.execute(
                        "SELECT 1 FROM runs WHERE id=? AND status='running'", (self.run["id"],)).fetchone():
                    enqueue(db, rid, pid, "direct", seq, seq, visibility=visibility)
                    return
                accepted = outcome == "accepted"
                tagged(db, rid, "progress", pid, "已插入本轮" if accepted else "客户端未确认插话",
                       event_type="mention_accepted" if accepted else "mention_uncertain",
                       run_id=self.run["id"], visibility="directed", targets=[pid], refs=[seq])
                if accepted and files:
                    for f in files:
                        media.track_reference(db, self.run["id"], f["id"], f["event_id"], True)
                    self.run["_references"] = [f["id"] for f in files]
                    ids = set(json.loads(self.run["supplement_ids"] or "[]"))
                    ids.update(f["event_id"] for f in files if f["event_id"] > self.run["cutoff"])
                    self.run["supplement_ids"] = json.dumps(sorted(ids | {seq}))
                    self.service.record_delivery(self.run)
                if accepted and reply.strip():
                    tagged(db, rid, "message", pid, reply.strip(), event_type="mention_reply",
                           visibility="directed", targets=[pid], refs=[seq])
                return
            if self.supplement is not None:
                files, self.supplement = self.supplement, None
                # A separate answer after the original result cannot certify that
                # the workflow used the supplement. Leave it for normal delivery.
                if outcome == "accepted" and not reply.strip():
                    for fid in files:
                        media.track_reference(db, self.run["id"], fid, seq, True)
                    self.run["_references"] = files
                    ids = set(json.loads(self.run["supplement_ids"] or "[]"))
                    self.run["supplement_ids"] = json.dumps(sorted(ids | {seq}))
                    self.service.record_delivery(self.run)
                return
            if outcome == "rejected":
                self.pending.appendleft(seq)
                self.defer(db)
                return
            # A dropped connection after sending is not a rejection. Never replay it blindly.
            tagged(db, self.key[0], "progress", self.key[1],
                   "已插入本轮" if outcome == "accepted" else "客户端未确认插话",
                   run_id=self.run["id"], event_type="liaison_" + outcome,
                   visibility="directed", targets=[self.key[1]], refs=[seq])
            if outcome == "accepted" and reply.strip():
                # A client may delimit a side reply after its original result.
                # It must never become the workflow entry's output or review vote.
                if call := coordination.REQUEST.fullmatch(reply.strip().splitlines()[-1].strip()):
                    reply = self.side_receipt(db, seq, call[1])
                tagged(db, self.key[0], "message", self.key[1], reply.strip(),
                       event_type="liaison_reply", visibility="directed", targets=[self.key[1]], refs=[seq])

    def side_receipt(self, db, seq, raw):
        # This client has already ended the side turn. Return the workbench's
        # receipt directly, without another turn or touching the original vote.
        db.execute("SAVEPOINT contact_reply")
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("question_id") != seq or self.cancel.is_set():
                raise ApiError(409, "插话编号不匹配或原任务已停止")
            result = coordination.exchange(self.service, self.run, raw, self.cancel)
            return result.get("summary") or result.get("progress") or json.dumps(result, ensure_ascii=False)
        except (ApiError, ValueError) as exc:
            db.execute("ROLLBACK TO contact_reply")
            return f"对接请求未执行，{exc}"
        finally:
            db.execute("RELEASE contact_reply")

    def defer(self, db):
        from backend.framework import enqueue

        while self.pending:
            seq = self.pending.popleft()
            if self.committed(db, seq) and not self.cancel.is_set() and not self.service.stop.is_set():
                enqueue(db, *self.key, "direct", seq, seq, visibility="directed", params={"_liaison": True})
