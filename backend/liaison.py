"""Seat questions and workflow supplements. Only the native reader owns its transport."""

import json
from collections import deque
from contextlib import contextmanager

from backend import media
from backend.projects import file_library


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
    owner = db.execute("SELECT r.chat_id,r.agent_id,coalesce(r.participant_id,r.actor) participant_id FROM events e "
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


def question(db, room, run, seq, text):
    return ("用户向你这个对接人插话。请先简短公开答复，再继续原任务，保留原交付格式和选线。"
            "若已提交原任务结果，只回答问题，不重复提交。"
            "这条消息不派发给全队。\n" + briefing(db, room, run) + f"\n[user][#{seq}] {text}")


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
        if self.cancel.is_set() or not db.execute(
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
                    text = question(db, self.service.find(db, self.key[0]), self.run, seq, row[0])
                    self.inflight = seq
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

    def settle(self, outcome, reply=""):
        from backend.framework import tagged

        with self.service.tx() as db:
            seq, self.inflight = self.inflight, None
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
                tagged(db, self.key[0], "message", self.key[1], reply.strip(),
                       event_type="liaison_reply", visibility="directed", targets=[self.key[1]], refs=[seq])

    def defer(self, db):
        from backend.framework import enqueue

        while self.pending:
            seq = self.pending.popleft()
            if self.committed(db, seq) and not self.cancel.is_set() and not self.service.stop.is_set():
                enqueue(db, *self.key, "direct", seq, seq, visibility="directed", params={"_liaison": True})
