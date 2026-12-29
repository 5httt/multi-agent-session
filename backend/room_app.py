"""Local multi-agent rooms with durable, ordered turn delivery."""

import argparse
import gzip
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import uuid
import webbrowser
from contextlib import contextmanager
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from backend import ROOT, coordination, framework, liaison, media, self_update, skills, triggers, workbench, workflows
from backend.agents import agent_sources, antigravity, drivers, runner_catalog, session_storage, skill_reader
from backend.projects import chat_index, file_library, library, library_storage, review_files, workspace_files
from backend.paths import DEFAULT_DATA, WEB_ROOT, resolved_folder
from backend.workbench import ApiError
from backend.room_context import (
    ACTOR,
    LIBRARY_COMMAND,
    NAME,
    PUBLIC_MESSAGES,
    build_prompt,
    list_messages,
    split_reply,
    split_scope,
    write_failure,
)

BASE = ROOT  # Also exposed by the original main.py launcher.
WORKFLOW_NODE_NAME = """(SELECT coalesce(json_extract(w.snapshot, '$.entry_history."' || e.id || '".name'),
                                       json_extract(w.snapshot, '$.nodes."' || e.node_id || '".name'), e.node_id)
                         FROM workflow_entries e JOIN workflow_runs w ON w.id=e.workflow_run_id
                         WHERE e.id=runs.workflow_entry_id AND w.room_id=runs.room_id) AS workflow_node_name"""

DEFAULT_PAUSE_HINT = "核对结果后输入「继续」恢复；会话失效时可先输入「重建会话」。"
GEMINI_ACCESS_HINT = "请在 Agent 中心选择 Antigravity 或 Gemini CLI 的 API Key。额度可用后，在原群聊输入「继续」。"
CONTROLS = {
    "只讨论",
    "恢复自动开发",
    "开始开发",
    "暂停",
    "停止",
    "继续",
    "开始答辩",
    "先讨论",
    "重新讨论",
    "修改后端",
    "重建会话",
}
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS rooms(
 id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '新题目', phase TEXT NOT NULL DEFAULT 'intake',
 auto_dev INTEGER NOT NULL DEFAULT 1, rounds INTEGER DEFAULT 0, fixes INTEGER DEFAULT 0,
 contract_id INTEGER, manifest TEXT, created_at TEXT DEFAULT ({NOW}));
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id), kind TEXT NOT NULL,
 actor TEXT NOT NULL, text TEXT NOT NULL, run_id INTEGER, client_id TEXT, created_at TEXT DEFAULT ({NOW}),
 visibility TEXT DEFAULT 'public', event_type TEXT, superseded_by INTEGER,
 UNIQUE(room_id,client_id));
CREATE INDEX IF NOT EXISTS room_events ON events(room_id,id);
CREATE INDEX IF NOT EXISTS run_tool_events ON events(run_id) WHERE kind IN ('tool','review_read');
CREATE TABLE IF NOT EXISTS runs(
 id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id), role TEXT NOT NULL, actor TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', source_id INTEGER NOT NULL, cutoff INTEGER DEFAULT 0,
 prompt TEXT, error TEXT, baseline TEXT, created_at TEXT DEFAULT ({NOW}));
CREATE TABLE IF NOT EXISTS sessions(room_id TEXT,actor TEXT,native TEXT,PRIMARY KEY(room_id,actor));
CREATE TABLE IF NOT EXISTS reference_reads(id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL,
 message_id INTEGER NOT NULL, page INTEGER NOT NULL, receipt TEXT NOT NULL);
"""


def data_lock(root):
    handle = (root / "service.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError("此数据目录已由另一个会话服务打开。") from None
    return handle


def gemini_access_error(run):
    return bool(run and run["actor"] == "gemini" and any(tag in (run["error"] or "")
                for tag in ("UNSUPPORTED_CLIENT", "Google 账号额度暂不可用", "Antigravity 额度暂不可用")))


class RoomService:
    def __init__(self, root, runner=None, *, native_store=None, verify_only=False):
        self.updating = False
        self.root = resolved_folder(root)
        self.download_key = os.urandom(32)
        self.download_port = None
        self.skill_library = self.root / "skills"
        self.root.mkdir(exist_ok=True, parents=True)
        self.guard = data_lock(self.root)
        self.db = sqlite3.connect(self.root / "rooms.sqlite", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.db.executescript(chat_index.SCHEMA)
        self.db.executescript(workbench.SCHEMA)
        self.db.executescript(framework.SCHEMA)
        self.db.executescript(agent_sources.SCHEMA)
        self.db.executescript(library.SCHEMA)
        with self.db:
            for table, additions in (
                ("chats", {"account_native": "TEXT"}),
                (
                    "projects",
                    {
                        "writer_chat": "TEXT",
                        "folder_id": "TEXT REFERENCES sidebar_folders(id) ON DELETE SET NULL",
                        "library_deleting": "INTEGER DEFAULT 0",
                        "agy_owned": "TEXT",
                        "git_pending": "INTEGER NOT NULL DEFAULT 0",
                        "git_error": "TEXT",
                        "file_access": "TEXT NOT NULL DEFAULT 'all'",
                    },
                ),
                (
                    "project_members",
                    {
                        "applied_servers": "TEXT NOT NULL DEFAULT '{}'",
                        "prepared": "INTEGER",
                        "native_project_id": "TEXT",
                        "native_project_error": "TEXT",
                    },
                ),
                (
                    "rooms",
                    {
                        "scope": "TEXT",
                        "liaison_id": "TEXT",
                        "liaison_edit_seat": "TEXT",
                        "folder_id": "TEXT REFERENCES sidebar_folders(id) ON DELETE SET NULL",
                        "library_deleting": "INTEGER DEFAULT 0",
                        "ready_role": "TEXT",
                        "backend_hashes": "TEXT",
                        "project_dir": "TEXT",
                        "project_id": "TEXT REFERENCES projects(id)",
                    },
                ),
                (
                    "runs",
                    {
                        "retry_of": "INTEGER",
                        "marker": "TEXT",
                        "review_action_required": "INTEGER NOT NULL DEFAULT 0",
                        "chat_id": "INTEGER",
                        "agent_id": "TEXT",
                        "model_requested": "TEXT",
                        "effort_requested": "TEXT",
                        "model_used": "TEXT",
                        "effort_used": "TEXT",
                        "model_source": "TEXT",
                        "native_client": "TEXT",
                    },
                ),
            ):
                existing = {
                    r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")
                }
                for column, kind in additions.items():
                    if column not in existing:
                        self.db.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} {kind}"
                        )
                        if column == "review_action_required":
                            # Old releases recorded these business stops only as diagnostics.
                            self.db.execute(
                                "UPDATE runs SET review_action_required=1 WHERE role='review' AND status='failed' "
                                "AND (error=? OR error LIKE ? OR error LIKE ? OR error LIKE ?)",
                                ("此次审查开始后用户补充了要求，旧意见不能用于派发。",
                                 "审查尚未通过。请查看 % 的意见并补充下一步。", "% 要求修改。请选择「修改后端」或「重新讨论」。",
                                 "审查期间后端文件版本发生变化：%"),
                            )
            self.db.executemany(
                "INSERT OR IGNORE INTO auth_accounts(id,runner,label,mode,status) VALUES(?,?,?,'default','unknown')",
                [(a, a, NAME[a] + " 本机账号") for a in chat_index.ACTORS],
            )
            self.db.execute(
                "INSERT OR IGNORE INTO auth_accounts(id,runner,label,mode,status) "
                "VALUES('google-quota','gemini','Antigravity','account','unknown'),"
                "('gemini-cli','gemini','Gemini CLI','cli','unknown')"
            )
            self.db.execute(
                "UPDATE auth_accounts SET status='unknown',detail='登录期间服务重启，请重新检查' WHERE status='logging_in'"
            )
            self.db.execute("DROP INDEX IF EXISTS active_turn")
            for row in self.db.execute(
                "SELECT id FROM rooms WHERE NOT EXISTS (SELECT 1 FROM chats WHERE room_id=rooms.id)"
            ).fetchall():
                rid = row["id"]
                chat_index.initial(self.db, rid)
                for actor, native in self.db.execute(
                    "SELECT actor,native FROM sessions WHERE room_id=?", (rid,)
                ):
                    if actor == "gemini" and native:
                        self.db.execute(
                            "INSERT INTO chats(room_id,actor,name,active,native,legacy_dir) VALUES(?,?,'迁移前',0,?,?)",
                            (
                                rid,
                                actor,
                                native,
                                str(self.root / "participants" / rid / "gemini"),
                            ),
                        )
                    else:
                        self.db.execute(
                            "UPDATE chats SET native=? WHERE room_id=? AND actor=?",
                            (native, rid, actor),
                        )
            workbench.migrate(self.db, self.root)
            framework.migrate(self.db)
            workflows.migrate(self.db)
            self.library_owner = file_library.migrate(self.db, self.root, collect=not verify_only)
            self.db.execute("DROP VIEW IF EXISTS node_runs")
            self.db.execute(
                "CREATE VIEW node_runs AS SELECT id,room_id AS group_chat_id,"
                "chat_id AS binding_id,actor,role,status,agent_id,model_requested,effort_requested,"
                "model_used,model_source,effort_used,source_id,error,native_client,participant_id,round_id,visibility,"
                "effective_params,token_usage,duration_ms,worktree,supplement_ids,injected_skill_ids,created_at,dispatched_ms,invoked_ms,"
                f"process_ms,first_output_ms,visible_ms,clock_error_ms,workflow_entry_id,{WORKFLOW_NODE_NAME} FROM runs"
            )
        triggers.install(self.db)
        if verify_only:
            return
        self.runner = runner or drivers.run_agent
        self.condition = threading.Condition(threading.RLock())
        self.transaction = threading.local()
        self.stop = threading.Event()
        self.workbench = workbench.Workbench(self, background_catalog=runner is None)
        self.framework = framework.Framework(self)
        self.workflows = workflows.Workflows(self)
        self.library = library.Library(self, native_store)
        self.active = {}
        # A claimed prompt is frozen before the transport confirms request_sent.
        # Keep the live request here, without publishing it as a delivery receipt.
        self.claimed = {}
        self.next_exit_check = 0
        with self.tx() as db:
            self.framework.sources.ensure_account_agents()
            self.framework.sources.refresh_workbuddy_paths()
            # Older drivers stored just the error. Do not reopen a superseded failure.
            db.execute("UPDATE runs AS old SET exit_guard=? WHERE exit_guard IS NULL AND status='needs_review' "
                       "AND role IN ('backend','review','frontend','single','worktree','direct_review') "
                       "AND error LIKE '无法核实旧任务已经退出%' "
                       "AND NOT EXISTS (SELECT 1 FROM runs n WHERE n.room_id=old.room_id AND n.id>old.id "
                       "AND n.role IN ('backend','review','frontend','single','worktree','direct_review'))",
                       (json.dumps({"boot": drivers.boot_id()}),))
            for run in db.execute(
                "SELECT * FROM runs WHERE status IN ('running','stopping')"
            ).fetchall():
                if run["status"] == "running":
                    liaison.defer_mentions(db, run)
                tree = json.loads(run["native_tree"] or "null")
                exit_pending = tree and not drivers.tree_exited(tree)
                if exit_pending:
                    self.guard_process_exit(db, run, drivers.ProcessExitUnknown("原生进程树尚未退出", tree))
                if run["workflow_entry_id"]:
                    if exit_pending:
                        self.workflows.failed(db, run, "正在等待服务中断前的原生进程树退出", "needs_review")
                    else:
                        self.workflows.recover(self.db, run)
                    continue
                if run["participant_id"]:
                    self.framework.fail(
                        db, run, "服务退出时结果未知。请核对已发生的调用与文件变更，再重试或跳过。",
                        "interrupted" if tree and not exit_pending else "needs_review"
                    )
                    continue
                self.fail(
                    db,
                    run,
                    "服务在执行期间退出，结果未知。请先核对工作目录，再输入「继续」。",
                    "needs_review" if exit_pending or run["disposition"] == "advance" and not tree else "interrupted",
                )
            for waiting in db.execute("SELECT id FROM rooms WHERE phase='handoff'").fetchall():
                self.framework.finish_handoff(db, waiting["id"])
        self.threads = [
            threading.Thread(target=self.work, daemon=True, name=f"room-worker-{n}")
            for n in range(8)
        ]
        self.threads.append(threading.Thread(target=triggers.listen, args=(self,), daemon=True, name="room-signals"))
        if runner is None:
            self.threads.append(threading.Thread(target=self.framework.sources.maintain_workbuddy,
                                                 daemon=True, name="workbuddy-accounts"))
        for thread in self.threads:
            thread.start()
        if runner is None:
            self.workbench.start_catalog_refresh()

    @contextmanager
    def tx(self):
        with self.condition:
            if getattr(self.transaction, "active", False):
                yield self.db
                return
            before = self.db.total_changes
            self.transaction.active = True
            try:
                with self.db:
                    yield self.db
            finally:
                self.transaction.active = False
            # Read-only snapshots must not wake every worker and event stream.
            if self.db.total_changes != before:
                self.condition.notify_all()

    def expire_merges(self):
        """Process a bounded batch on the service clock, including deadlines missed while offline."""
        now_ms = time.time_ns() // 1_000_000
        with self.condition:
            due = self.db.execute(
                "SELECT e.id FROM workflow_entries e JOIN workflow_runs w ON w.id=e.workflow_run_id "
                "JOIN rooms r ON r.id=w.room_id WHERE e.merge_deadline_ms<=? AND w.current_entry_id=e.id "
                "AND w.status='waiting_human' AND e.status='waiting_human' AND NOT r.library_deleting "
                "ORDER BY e.merge_deadline_ms,e.id LIMIT 4", (now_ms,)).fetchall()
        for (eid,) in due:
            # Release the service lock between projects. A manual choice can win
            # this race, so the workflow rechecks its deadline inside the write.
            try:
                with self.tx() as db:
                    if self.stop.is_set():
                        return
                    # SQLite otherwise commits the first SAVEPOINT on release.
                    if not db.in_transaction:
                        db.execute("BEGIN")
                    self.workflows.expire_merge(db, eid, now_ms)
            except Exception:
                logging.exception("工作台未能处理合并选择，步骤 #%s", eid)

    def close(self):
        self.stop.set()
        self.workbench.login_sessions.close()
        self.framework.sources.close_local_logins()
        with self.condition:
            for signal in self.active.values():
                signal.set()
            self.condition.notify_all()
        for thread in self.threads:
            thread.join(timeout=15)
        if any(t.is_alive() for t in self.threads):
            raise RuntimeError("运行器尚未停止，数据锁仍保留")
        self.db.close()
        self.guard.close()

    def workspace(self, room_id):
        with self.condition:
            row = self.db.execute("SELECT p.path,c.library_deleting FROM rooms c JOIN projects p ON p.id=c.project_id "
                                  "WHERE c.id=?", (room_id,)).fetchone()
            if not row:
                raise ApiError(404, "题目不存在")
            if row["library_deleting"]:
                raise ApiError(409, "原生记录正在清理，请从侧栏继续删除")
            return Path(row["path"])

    def file_state(self, cwd):
        return workspace_files.file_state(cwd, self.root)

    def create(self, project_name=None):
        return self.workbench.create_project({"name": project_name}, legacy=True)

    def find(self, db, room_id):
        room = db.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
        if room is None:
            raise ApiError(404, "题目不存在")
        if room["library_deleting"]:
            raise ApiError(409, "原生记录正在清理，请从侧栏继续删除")
        return room

    def rooms(self):
        with self.condition:
            rows = self.db.execute(
                "SELECT id,title,phase,created_at FROM rooms ORDER BY rowid DESC"
            )
            return {"rooms": [dict(r) for r in rows]}

    def snapshot(self, room_id, *, after=None):
        with self.condition:
            return self.room_snapshot(self.find(self.db, room_id), after)

    def room_snapshot(self, room, after, *, before=None):
        with self.condition:
            room = dict(room)
            room_id = room["id"]
            room["workspace"] = self.db.execute("SELECT path FROM projects WHERE id=?", (room["project_id"],)).fetchone()[0]
            room.pop("manifest")
            chats = chat_index.rows(self.db, room_id, self.workbench.gemini_mode == "account")
            room["discussion_configured"] = bool(room["discussion"])
            room["review_decision"] = self.framework.review_decision(self.db, room)
            room["stage_recovery"] = framework.paused_stage(self.db, room)
            room["pause_state"] = framework.pause_state(self.db, room)
            room.pop("pause_through")
            room["discussion"] = framework.config(room)
            room.pop("interaction")
            room.pop("skill_injections")
            if after is None:
                events = [
                    framework.event_data(r, self.framework.native_approvals, db=self.db)
                    for r in self.db.execute(
                        "SELECT * FROM events WHERE room_id=? AND visibility!='private' ORDER BY id",
                        (room_id,),
                    )
                ]
            else:
                events = self.framework.view_events(self.db, room_id, after, before)
            runs = [
                dict(r)
                for r in self.db.execute(
                    "SELECT id,actor,role,status,source_id,error,cutoff,chat_id,agent_id,model_requested,"
                    "effort_requested,model_used,model_source,effort_used,review_action_required,native_client "
                    ",participant_id,round_id,stage_no,retry_of,workflow_entry_id,visibility,duration_ms,token_usage,supplement_ids,injected_skill_ids,created_at,"
                    f"dispatched_ms,invoked_ms,process_ms,first_output_ms,visible_ms,clock_error_ms,{WORKFLOW_NODE_NAME} "
                    "FROM runs WHERE room_id=? AND visibility!='private' ORDER BY id",
                    (room_id,),
                )
            ]
            for r in runs:
                r["supplement_ids"] = json.loads(r["supplement_ids"] or "[]")
                r["injected_skill_ids"] = json.loads(r["injected_skill_ids"] or "[]")
            deliveries = media.receipts(self.db, room_id)
            paused_access = room["phase"] == "paused" and runs and gemini_access_error(runs[-1])
            room["awaiting_gemini_access"] = bool(paused_access and not self.workbench.gemini_can_resume())
            # Old events stored the generic recovery instruction alongside the diagnostic.
            old_errors = {r["id"]: r["error"] for r in runs if gemini_access_error(r)}
            for event in events:
                reason = old_errors.get(event["run_id"])
                if reason and event["kind"] == "error" and event["text"].startswith(reason + " "):
                    hint = self.pause_hint(runs[-1]) if paused_access and runs[-1]["id"] == event["run_id"] else GEMINI_ACCESS_HINT
                    event["text"] = reason + " " + hint
        return {
            "room": room,
            "chats": chats,
            "events": events,
            "runs": runs,
            "attachment_deliveries": deliveries,
            "providers": {actor: {"available": info["installed"]} for actor, info in self.workbench.catalog.items()},
        }

    def event(self, db, rid, kind, actor, text, run_id=None, client_id=None, *, file_change_count=None):
        return db.execute(
            "INSERT INTO events(room_id,kind,actor,text,run_id,client_id,file_change_count) VALUES(?,?,?,?,?,?,?)",
            (rid, kind, actor, text, run_id, client_id, file_change_count),
        ).lastrowid

    def enqueue(self, db, rid, role, source, baseline=None, retry_of=None, *, params=None):
        room = self.find(db, rid)
        if room["discussion"] and role in ("backend", "review", "frontend"):
            seat = framework.config(room)["assignments"][role]
            run = framework.enqueue(
                db, rid, seat, role, source, framework.latest(db, rid), retry=retry_of, baseline=baseline, params=params
            )
            db.execute("UPDATE rooms SET phase=? WHERE id=?", (role, rid))
            framework.tagged(
                db, rid, "handoff", "system", f"{role} → {seat} · 阅读发言 #{source}", run_id=run, refs=[source]
            )
            return run
        actor = ACTOR[role]
        if role in framework.STAGES or role == "direct_review":
            framework.require_writer_exit(db, rid)
        run = db.execute(
            "INSERT INTO runs(room_id,role,actor,source_id,baseline,retry_of,params) VALUES(?,?,?,?,?,?,?)",
            (rid, role, actor, source, baseline, retry_of, json.dumps(params or {})),
        ).lastrowid
        media.plan_queued(db, rid, run)
        aligning = role in ("intake", "debate", "synthesis") and db.execute(
            "SELECT 1 FROM runs WHERE room_id=? AND role='alignment' AND json_extract(params,'$._classic_turn') IS NOT NULL "
            "AND status IN ('queued','running','waiting_user')", (rid,)).fetchone()
        if aligning:
            db.execute("UPDATE runs SET params=json_set(params,'$._after_alignment',1) WHERE id=?", (run,))
        else:
            db.execute("UPDATE rooms SET phase=? WHERE id=?", (role, rid))
        origin = db.execute(
            "SELECT actor FROM events WHERE id=? AND room_id=?", (source, rid)
        ).fetchone()
        self.event(
            db,
            rid,
            "handoff",
            "system",
            f"{NAME.get(origin[0],origin[0])} → {NAME[actor]} · 阅读发言 #{source}（已排队）",
            run,
        )
        return run

    def post(self, rid, body):
        result = self.framework.route("POST", "/api/chats/" + rid + "/messages", body)
        if result is not None:
            return result[1]
        return self.legacy_post(rid, body)

    def legacy_post(self, rid, body, *, forward=None):
        text, key = body.get("text"), body.get("client_request_id", body.get("client_id"))
        ids = body.get("attachment_ids", [])
        if (
            not isinstance(text, str)
            or len(text.strip()) > 12000 or not text.strip() and not ids
            or not isinstance(key, str)
            or not 0 < len(key) <= 128
        ):
            raise ApiError(400, "请输入 1 至 12000 字，并提供有效的消息 ID")
        text = text.strip()
        if not ids and not forward and text in ("继续", "重建会话", "重新讨论"):
            with self.condition:
                last_pause = self.db.execute(
                    "SELECT r.actor,r.error FROM runs r JOIN rooms ON rooms.id=r.room_id "
                    "WHERE rooms.id=? AND rooms.phase='paused' ORDER BY r.id DESC LIMIT 1", (rid,),
                ).fetchone()
            if gemini_access_error(last_pause):
                self.workbench.turn_login("gemini")  # Recheck external CLI changes outside the transaction.
        with self.tx() as db:
            room = self.find(db, rid)
            fingerprint = framework.input_fingerprint(text, "soft", [], "public", {}, [], None, ids, forward)
            prior = db.execute(
                "SELECT text,id,attachments,request_hash,forwarded_from FROM events WHERE room_id=? AND client_id=?", (rid, key)
            ).fetchone()
            if prior:
                if (prior["request_hash"] not in (None, fingerprint) or prior["forwarded_from"] != forward or prior[0] != text
                        or ids != [m["id"] for m in json.loads(prior["attachments"])]):
                    raise ApiError(409, "消息 ID 已用于不同内容")
                return {"ok": True, "seq": prior["id"]}
            try:
                switch = chat_index.command(text) if not ids and not forward else None
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc
            control = not ids and not forward and (text in CONTROLS or bool(switch))
            user = self.event(
                db, rid, "control" if control else "user", "user", text, client_id=key
            )
            if ids:
                media.bind(db, rid, user, ids, ids if forward else ())
            if ids or forward:
                db.execute("UPDATE events SET forwarded_from=?,request_hash=? WHERE id=?", (forward, fingerprint, user))
            last = db.execute(
                "SELECT * FROM runs WHERE room_id=? AND (participant_id IS NULL OR "
                "(round_id IS NULL AND json_extract(params,'$._original_seat') IS NOT NULL)) ORDER BY id DESC LIMIT 1", (rid,)
            ).fetchone()
            if switch:
                verb, actors, name = switch
                if verb == "聊天列表":
                    summary = "\n".join(
                        f"{r['actor']} · {r['name']}{'（当前）' if r['active'] else ''} · {r['native'] or '等待首次发言'}"
                        + (f" · {r['legacy_dir']}" if r["legacy_dir"] else "")
                        for r in chat_index.rows(db, rid, self.workbench.gemini_mode == "account")
                    )
                    self.event(
                        db, rid, "system", "system", f"{self.workspace(rid)}\n{summary}"
                    )
                else:
                    if (
                        last
                        and last["status"] in ("queued", "running", "stopping")
                        and last["actor"] in actors
                    ):
                        raise ApiError(
                            409,
                            "目标成员有待执行或正在执行的发言，请等本轮结束或暂停后再换。",
                        )
                    try:
                        chat_index.switch(
                            db, room, actors, name, verb == "新聊天", user
                        )
                    except ValueError as exc:
                        raise ApiError(409, str(exc)) from exc
                    self.event(
                        db,
                        rid,
                        "system",
                        "system",
                        f"{'、'.join(actors)} 已选中「{name}」。",
                    )
            elif control:
                self.control(db, room, last, text)
            else:
                if last and (room["phase"] not in ("done", "intake") or
                             room["phase"] == "intake" and last["status"] in ("queued", "running")):
                    owner = last["id"] if room["contract_id"] and last["role"] in framework.STAGES else None
                    db.execute("UPDATE events SET event_type='user_interjection',owner_run_id=? WHERE id=?", (owner, user))
                    window = self.framework.live_turns.get((rid, last["actor"]))
                    if window and window.broadcast and window.run["id"] == last["id"]:
                        window.offer(db, user)
                if room["title"] == "新题目":
                    db.execute(
                        "UPDATE rooms SET title=? WHERE id=?",
                        (" ".join(text.split())[:42] or "附件", rid),
                    )
                if text.startswith(("只讨论。", "只讨论，", "只讨论：", "只讨论 ")):
                    db.execute("UPDATE rooms SET auto_dev=0 WHERE id=?", (rid,))
                if room["phase"] == "paused":
                    hint = self.pause_hint(last)
                    self.event(db, rid, "system", "system", "补充已保存。" + hint)
                elif (room["phase"] == "intake" and last and last["role"] == "synthesis"
                      and last["status"] == "completed" and last["marker"] == "[[CONSENSUS]]"):
                    draft = db.execute(
                        "SELECT id FROM events WHERE run_id=? AND kind='message' ORDER BY id DESC LIMIT 1",
                        (last["id"],),
                    ).fetchone()
                    self.enqueue(db, rid, "synthesis", draft[0] if draft else user)
                elif self.framework.active_alignment(db, rid):
                    db.execute("UPDATE events SET event_type='user_interjection' WHERE id=?", (user,))
                elif not last or last["status"] not in (
                    "queued",
                    "running",
                    "stopping",
                    "waiting_user",
                ):
                    self.reset_plan(db, rid)
                    self.enqueue(db, rid, "intake", user)
        return {"ok": True, "seq": user}

    @staticmethod
    def reset_plan(db, rid):
        db.execute(
            "UPDATE rooms SET rounds=0, fixes=0, contract_id=NULL, manifest=NULL, "
            "scope=NULL, ready_role=NULL, backend_hashes=NULL,execution_plan=NULL,execution_next=0 WHERE id=?",
            (rid,),
        )

    def pause_hint(self, last):
        if last and last["review_action_required"]:
            return "输入「修改后端」将意见交给后端席位，或输入「重新讨论」重新起草。"
        if gemini_access_error(last):
            if self.workbench.gemini_can_resume():
                return "Gemini 认证已就绪，输入「继续」在本群聊重试上次交接。"
            return GEMINI_ACCESS_HINT
        return DEFAULT_PAUSE_HINT

    def control(self, db, room, last, command, *, overrides=None):
        rid = room["id"]
        phase = room["phase"]
        status = last["status"] if last else None
        busy = status in ("queued", "running", "stopping", "waiting_user")

        def notice(message):
            self.event(db, rid, "system", "system", message)

        if command == "只讨论":
            db.execute("UPDATE rooms SET auto_dev=0 WHERE id=?", (rid,))
            if status == "queued" and last["role"] in ("backend", "review", "frontend"):
                db.execute(
                    "UPDATE runs SET status='interrupted',error='用户切换到只讨论，尚未执行' WHERE id=?",
                    (last["id"],),
                )
                db.execute(
                    "UPDATE rooms SET phase='ready',ready_role=? WHERE id=?",
                    (last["role"], rid),
                )
            notice("已切换为只讨论，后续开发需明确启动。")
            return
        if command == "恢复自动开发":
            db.execute("UPDATE rooms SET auto_dev=1 WHERE id=?", (rid,))
            notice("已恢复定稿后自动开发。" + ("当前定稿可点「开始开发」。" if phase == "ready" else ""))
            return
        if command in ("暂停", "停止"):
            self.framework.pause_all(db, room)
            return
        if busy:
            notice("当前轮次仍在运行或队列中，请等待结束或输入「暂停」。")
            return
        if (phase == "paused" and command in ("继续", "重建会话", "重新讨论")
                and gemini_access_error(last) and not self.workbench.gemini_can_resume()):
            notice(GEMINI_ACCESS_HINT)
            return
        if command == "重建会话" and phase == "paused" and last:
            id_hint = db.execute(
                "SELECT max(id) FROM events WHERE room_id=?", (rid,)
            ).fetchone()[0]
            chat_index.switch(
                db,
                room,
                (last["actor"],),
                "重建-" + uuid.uuid4().hex[:12],
                True,
                id_hint,
            )
            notice(
                f"已解除 {NAME.get(last['actor'], last['actor'])} 的旧会话绑定；下一轮将从房间记录恢复。"
                + self.pause_hint(last)
            )
            return
        if command == "继续" and phase == "paused" and last:
            if last["review_action_required"]:
                notice(self.pause_hint(last))
            elif last["participant_id"]:
                self.framework.member_action(db, room, last["participant_id"], "retry", {"run_id": last["id"]})
            else:
                self.enqueue(
                    db,
                    rid,
                    last["role"],
                    last["source_id"],
                    last["baseline"],
                    last["id"],
                )
            return
        if (
            command == "修改后端"
            and phase == "paused"
            and last
            and room["contract_id"]
            and room["scope"] in ("backend", "fullstack")
        ):
            if overrides and any(k not in ("model", "effort") and v is not None for k, v in overrides.items()):
                raise ApiError(400, "经典原生派发支持临时指定模型与推理强度")
            if framework.code_task_active(db, rid):
                raise ApiError(409, "已有代码任务，请等待退出后返工")
            db.execute("UPDATE rooms SET fixes=0,auto_dev=1 WHERE id=?", (rid,))
            feedback = framework.review_feedback_id(db, last) if last["review_action_required"] else None
            self.enqueue(db, rid, "backend", feedback or room["contract_id"], retry_of=last["id"], params=overrides)
            return
        if command == "开始开发" and phase == "ready" and room["contract_id"]:
            db.execute("UPDATE rooms SET auto_dev=1 WHERE id=?", (rid,))
            role = room["ready_role"] or (
                "frontend" if room["scope"] == "frontend" else "backend"
            )
            # An older accepted plan might predate explicit scope. Ask Gemini to qualify it first.
            if not room["scope"]:
                role = "synthesis"
            source = room["contract_id"]
            if room["ready_role"] and last:
                result = db.execute(
                    "SELECT id FROM events WHERE room_id=? AND run_id=? AND kind='message' ORDER BY id DESC LIMIT 1",
                    (rid, last["id"]),
                ).fetchone()
                source = result[0] if result else last["source_id"]
            self.enqueue(db, rid, role, source)
            return
        if command in ("开始答辩", "先讨论") and not (
            phase == "paused" and last and last["role"] == "review"
        ):
            prior = db.execute(
                "SELECT e.id FROM events e JOIN runs r ON r.id=e.run_id "
                "WHERE e.room_id=? AND e.actor='gemini' AND e.kind='message' "
                "AND (r.marker IN ('[[PLAN_READY]]','[[CONSENSUS]]') OR e.id=?) ORDER BY e.id DESC LIMIT 1",
                (rid, room["contract_id"]),
            ).fetchone()
            if prior:
                self.reset_plan(db, rid)
                self.enqueue(db, rid, "debate", prior[0])
            else:
                notice("群里还没有公开方案，请先让起草席位讨论题目。")
            return
        if command == "重新讨论":
            source = db.execute(
                "SELECT id FROM events WHERE room_id=? AND kind='user' AND superseded_by IS NULL ORDER BY id DESC LIMIT 1",
                (rid,),
            ).fetchone()
            if source:
                self.framework.cancel_alignment(db, rid)
                self.reset_plan(db, rid)
                self.enqueue(db, rid, "intake", source[0])
            else:
                notice("请先输入要讨论的题目。")
            return
        notice(
            self.pause_hint(last) if phase == "paused" else "当前阶段无需执行这条指令。"
        )

    def guard_process_exit(self, db, run, error):
        if (run["role"] in framework.STAGES or run["role"] == "direct_review"
                or run["role"] == "direct" and json.loads(run["params"] or "{}").get("_liaison_edit")):
            db.execute("UPDATE runs SET exit_guard=coalesce(?,native_tree,?) WHERE id=?",
                       (json.dumps(error.tree) if error.tree else None,
                        json.dumps({"boot": drivers.boot_id()}), run["id"]))

    def refresh_process_exits(self):
        if not self.db.execute("SELECT 1 FROM runs WHERE exit_guard IS NOT NULL LIMIT 1").fetchone():
            return None
        now = time.monotonic()
        if now >= self.next_exit_check:
            self.next_exit_check = now + 0.5
            pending = self.db.execute("SELECT id,exit_guard FROM runs WHERE exit_guard IS NOT NULL").fetchall()
            exited = [row["id"] for row in pending if drivers.tree_exited(json.loads(row["exit_guard"]))]
            if exited:
                with self.db:
                    self.db.executemany("UPDATE runs SET exit_guard=NULL,status=CASE WHEN status='needs_review' "
                                        "THEN 'interrupted' ELSE status END WHERE id=?", [(n,) for n in exited])
                    for room in self.db.execute("SELECT id FROM rooms WHERE phase='handoff'").fetchall():
                        self.framework.finish_handoff(self.db, room["id"])
                self.condition.notify_all()
        return max(0, self.next_exit_check - time.monotonic())

    def claim(self):
        with self.condition:
            while not self.stop.is_set() and not self.updating:
                exit_check_delay = self.refresh_process_exits()
                run = self.db.execute(
                    "SELECT r.* FROM runs r JOIN rooms c ON c.id=r.room_id JOIN projects p ON p.id=c.project_id "
                    "WHERE r.status='queued' AND (json_extract(r.params,'$._after_alignment') IS NULL OR NOT EXISTS "
                    "(SELECT 1 FROM runs a WHERE a.room_id=r.room_id AND a.role='alignment' "
                    "AND a.status IN ('queued','running','stopping','waiting_user'))) "
                    "AND (r.role NOT IN ('backend','review','frontend','single','worktree','direct_review') OR NOT EXISTS "
                    "(SELECT 1 FROM runs uncertain JOIN rooms uc ON uc.id=uncertain.room_id WHERE uc.project_id=p.id "
                    "AND (uncertain.exit_guard IS NOT NULL OR (uncertain.workflow_entry_id IS NOT NULL AND uncertain.status='needs_review') "
                    "OR (uncertain.role='direct' AND uncertain.status IN ('running','stopping','waiting_user') "
                    "AND json_extract(uncertain.effective_params,'$.liaison_edit')=1)))) "
                    "AND (r.role NOT IN ('backend','review','frontend','single','worktree','direct_review') "
                    "OR (c.phase!='handoff' AND NOT EXISTS (SELECT 1 FROM rooms h JOIN runs old ON old.advance_id=h.stage_advance_id "
                    "WHERE h.project_id=p.id AND h.phase='handoff' AND old.status='needs_review'))) "
                    "AND NOT EXISTS (SELECT 1 FROM runs busy WHERE busy.room_id=r.room_id "
                    "AND coalesce(busy.participant_id,busy.actor)=coalesce(r.participant_id,r.actor) AND "
                    "((busy.visibility='private')=(r.visibility='private') OR "
                    "busy.role IN ('backend','review','frontend','single','worktree','direct_review') OR "
                    "r.role IN ('backend','review','frontend','single','worktree','direct_review')) AND "
                    "(busy.status IN ('running','stopping') OR (busy.status='queued' AND busy.id<r.id AND "
                    "(r.role!='alignment' OR json_extract(busy.params,'$._after_alignment') IS NULL)))) "
                    "AND (?=0 OR r.actor!='gemini') AND (r.role NOT IN ('backend','review','frontend','single','worktree','direct_review') "
                    "OR p.writer_chat=r.room_id OR NOT EXISTS (SELECT 1 FROM runs busy WHERE busy.room_id=p.writer_chat "
                    "AND busy.role IN ('backend','review','frontend','single','worktree','direct_review') AND busy.status IN ('queued','running','stopping','waiting_user'))) "
                    "ORDER BY r.id LIMIT 1", (self.workbench.switching_gemini,)
                ).fetchone()
                if run:
                    if run["participant_id"]:
                        try:
                            with self.db:
                                task = self.framework.claim(self.db, run)
                        except Exception as exc:
                            with self.db:
                                self.framework.fail(self.db, run, str(exc), availability=framework.availability_error(str(exc)))
                            self.condition.notify_all()
                            continue
                        signal = threading.Event()
                        self.active[run["id"]] = signal
                        self.claimed[run["id"]] = task[0]
                        return *task, signal
                    with self.db:
                        if json.loads(run["params"]).get("_after_alignment"):
                            self.db.execute("UPDATE rooms SET phase=? WHERE id=?", (run["role"], run["room_id"]))
                        room = self.find(self.db, run["room_id"])
                        chat = self.db.execute(
                            "SELECT * FROM chats WHERE room_id=? AND actor=? AND active=1",
                            (room["id"], run["actor"]),
                        ).fetchone()
                        chat = chat_index.binding(chat, self.workbench.gemini_mode == "account")
                        framework.prepare_retry(self.db, room, run)
                        prompt, cutoff, compact = build_prompt(self.db, run, room, chat)
                        try:
                            settings = self.workbench.turn_settings(room, run["actor"], chat)
                            once = json.loads(run["params"] or "{}")
                            settings.update({k: once[k] for k in ("model", "effort") if once.get(k) is not None})
                        except (ApiError, OSError, ValueError, AttributeError, TypeError) as exc:
                            self.fail(self.db, run, str(exc), availability=framework.availability_error(str(exc)))
                            continue
                        prompt = framework.question_instruction(framework.may_ask(room, run["role"], settings)) + "\n" + prompt
                        if framework.may_ask(room, run["role"], settings) and run["role"] in ("review", "debate") and run["actor"] == framework.config(room)["assignments"]["review"]:
                            prompt = "发现影响方案的歧义时，请向用户说明影响的决定并集中提问。\n" + prompt
                        if settings["role_prompt"]:
                            prompt = settings["role_prompt"] + "\n" + prompt
                        if run["role"] in ("backend", "review", "frontend"):
                            self.db.execute(
                                "UPDATE projects SET writer_chat=? WHERE id=?",
                                (room["id"], room["project_id"]),
                            )
                        self.db.execute(
                            "UPDATE runs SET status='running',cutoff=?,prompt=?,chat_id=?,agent_id=?,"
                            "model_requested=?,effort_requested=?,native_client=?,effective_params=?,dispatched_ms=? WHERE id=?",
                            (
                                cutoff,
                                prompt,
                                chat["id"],
                                settings["agent_id"],
                                settings["model"],
                                settings["effort"],
                                chat["native_client"],
                                json.dumps(dict(permissions="native", native_permissions=settings.get("native_permissions", {}),
                                                mcp=list(settings.get("mcp_servers") or {}), ask_user=settings.get("ask_user", True))),
                                time.time_ns() // 1_000_000,
                                run["id"],
                            ),
                        )
                        self.event(
                            self.db,
                            room["id"],
                            "progress",
                            run["actor"],
                            f"本轮输入已生成，含来源 #{run['source_id']}，公共记录截至 #{cutoff}。"
                            + (
                                "较早发言已按来源摘录，完整原文可在时间线查看。"
                                if compact
                                else ""
                            ),
                            run["id"],
                        )
                    signal = threading.Event()
                    self.active[run["id"]] = signal
                    self.claimed[run["id"]] = dict(
                        run,
                        cutoff=cutoff,
                        supplement_ids=json.dumps(json.loads(prompt.rsplit("\n", 1)[-1])["supplement_ids"]),
                        chat_id=chat["id"],
                        skill_injections=framework.config(room)["skill_injections"],
                        native_client=chat["native_client"],
                        legacy_dir=chat["legacy_dir"],
                        settings=settings,
                    )
                    return self.claimed[run["id"]], prompt, chat["native"], signal
                self.condition.wait(timeout=exit_check_delay)
        return None

    def record_delivery(self, run):
        if references := run.pop("_references", []):
            with self.tx() as db:
                sent = db.executemany("UPDATE attachment_deliveries SET status='referenced' WHERE run_id=? AND attachment_id=? "
                                      "AND status='pending'", [(run["id"], fid) for fid in references])
                if sent.rowcount:
                    framework.tagged(db, run["room_id"], "progress", run["participant_id"] or run["actor"],
                                     f"已告知 {sent.rowcount} 项资料编号", event_type="attachment_referenced", visibility=run["visibility"],
                                     targets=[run["participant_id"] or run["actor"]], run_id=run["id"])
        if skill_ids := run.pop("_skill_ids", None):
            with self.tx() as db:
                db.execute("UPDATE runs SET injected_skill_ids=? WHERE id=?", (json.dumps(skill_ids), run["id"]))
        ids = run["supplement_ids"] or "[]"
        if ids != "[]" and run.get("_sent_ids") != ids:
            with self.tx() as db:
                db.execute("UPDATE runs SET supplement_ids=? WHERE id=?", (ids, run["id"]))
                if run["visibility"] != "private" and run["role"] in framework.STAGES:
                    new = sorted(set(json.loads(ids)) - set(json.loads(run.get("_sent_ids", "[]"))))
                    relevant = [r[0] for r in db.execute("SELECT id FROM events WHERE room_id=? AND visibility='public' "
                                "AND event_type='user_interjection' AND (? OR id>(SELECT contract_id FROM rooms WHERE id=?)) "
                                "AND id IN (SELECT value FROM json_each(?)) ORDER BY id",
                                (run["room_id"], bool(run["workflow_entry_id"]), run["room_id"], json.dumps(new)))]
                    if relevant:
                        framework.tagged(db, run["room_id"], "progress", "system", "补充已加入请求 @" + run["actor"] + "：" +
                                         "、".join(f"#{n}" for n in relevant), event_type="supplement_delivered",
                                         refs=relevant, run_id=run["id"])
                run["_sent_ids"] = ids

    def run_clock(self, run_id):
        recorded = set()
        def tick(kind, value=True):
            if kind == "process_started" and isinstance(value, dict) and type(value.get("pid")) is int:
                with self.tx() as db:
                    db.execute("UPDATE runs SET native_tree=?,params=json_set(params,'$._native_pid',?) WHERE id=?",
                               (json.dumps(value["tree"]) if value.get("tree") else None, value["pid"], run_id))
            field = {"invoke": "invoked_ms", "process_started": "process_ms", "delta": "first_output_ms",
                     "tool": "first_output_ms", "read": "first_output_ms", "message": "first_output_ms"}.get(kind)
            if field and field not in recorded and (kind == "process_started" or value and str(value).strip()):
                recorded.add(field)
                stamp = time.time_ns() // 1_000_000
                with self.tx() as db:
                    db.execute(f"UPDATE runs SET {field}=? WHERE id=? AND {field} IS NULL", (stamp, run_id))
        return tick

    @contextmanager
    def finish_task(self, run, started):
        # Publish the result and retire its cancellation handle under the same
        # lock. A client may resume a paused step as soon as the result is visible.
        with self.tx() as db:
            eid = run["workflow_entry_id"]
            pausing = eid and db.execute(
                "SELECT 1 FROM workflow_runs WHERE current_entry_id=? AND status='stopping'", (eid,)
            ).fetchone()
            # A user stop marks the run as stopping. Shutdown and timeouts also
            # set the cancel signal, but must preserve unsent user messages.
            resume_mentions = run.get("_has_mentions") and db.execute(
                "SELECT 1 FROM runs WHERE id=? AND status='running'", (run["id"],)
            ).fetchone()
            yield db
            if resume_mentions:
                liaison.defer_mentions(db, run)
            db.execute("UPDATE runs SET duration_ms=? WHERE id=?",
                       (int((time.monotonic() - started) * 1000), run["id"]))
            self.active.pop(run["id"], None)
            self.claimed.pop(run["id"], None)
            if pausing:
                self.workflows.adopt_at_pause(db, run["room_id"], eid)
            self.framework.finish_handoff(db, run["room_id"])

    def work(self):
        while task := self.claim():
            run, prompt, native, cancel = task
            if run["participant_id"]:
                self.framework.work(run, prompt, native, cancel)
                continue
            started = time.monotonic()
            rid, role, actor = run["room_id"], run["role"], run["actor"]
            native_col = "account_native" if run["native_client"] == "antigravity" else "native"
            connection = "account" if native_col == "account_native" else "cli"
            run["source"] = dict(agent_id=actor, runner=actor, kind="cli", connection=connection,
                                 route=f"{actor}|{actor}|||{connection}")
            tick = self.run_clock(run["id"])

            def callback(kind, text):
                if kind == "native_approval":
                    return self.framework.ask_native(run, text, cancel)
                if kind == "request_sent":
                    self.record_delivery(run)
                    return
                if cancel.is_set() and kind != "process_started" and not framework.terminal_tool_event(kind, text):
                    return
                tick(kind, text)
                if kind == "usage":
                    with self.tx() as db:
                        db.execute("UPDATE runs SET token_usage=? WHERE id=?", (json.dumps(text), run["id"]))
                    return
                if kind == "model":
                    with self.tx() as db:
                        db.execute(
                            "UPDATE runs SET model_used=?, model_source='cli_event' WHERE id=?",
                            (text, run["id"]),
                        )
                    return
                if kind == "session" and not native:
                    with self.tx() as db:
                        self.library.remember(db, run["chat_id"], run["source"], text, cwd)
                        db.execute(
                            f"UPDATE chats SET {native_col}=? WHERE id=? AND {native_col} IS NULL",
                            (text, run["chat_id"]),
                        )
                if kind == "read" and role == "review":
                    with self.tx() as db:
                        framework.tagged(db, rid, "review_read", actor, Path(text).as_posix(), run_id=run["id"])
                    return
                if kind in ("tool", "progress", "delta") and text:
                    with self.tx() as db:
                        if kind == "tool" and isinstance(text, dict):
                            framework.tagged(db, rid, kind, actor, text, run_id=run["id"])
                        else:
                            self.event(db, rid, kind, actor, str(text), run["id"])

            try:
                cwd = self.workspace(rid)
                if run["legacy_dir"]:
                    cwd = Path(run["legacy_dir"])
                before = None
                session = native
                settings = run["settings"]
                options = {}
                local_history = None
                first_request = True
                library_request = None
                recent_parts = []
                callback.steering = liaison.LiveTurn(self.framework, run, cancel).open
                with drivers.dispatch_runner(self.runner, actor) as cli_runner:
                    while True:
                        if cancel.is_set():
                            raise RuntimeError("本轮已中断。")
                        if first_request:
                            auth = self.workbench.turn_login(actor)
                        if not auth["installed"]:
                            raise RuntimeError(f"未安装 {drivers.NAMES[actor]} CLI，请先安装后继续。")
                        ready = auth["login"] in runner_catalog.READY_LOGINS
                        if run["native_client"] == "antigravity":
                            ready = antigravity.can_dispatch(auth["login"], auth["cli_status"], auth["installed"],
                                                             auth["login_pending"])
                            if not ready and auth["cli_status"] == "blocked":
                                raise RuntimeError("Antigravity 额度暂不可用。" + (auth["cli_detail"] or "请在 Agent 中心检查账号。"))
                        elif auth["cli_status"] == "blocked":
                            raise RuntimeError(auth["cli_detail"])
                        if auth["login_pending"] and (not ready or auth["reauth_pending"]):
                            raise RuntimeError(f"{NAME[actor]} 正在完成原生登录流程，请稍后继续。")
                        if not ready:
                            raise RuntimeError(f"{NAME[actor]} 尚未确认登录，请在 Agent 中心完成登录。")
                        if first_request:
                            self.workbench.prepare_turn_model(actor, settings, cwd)
                            if self.library.store and self.runner is drivers.run_agent:
                                local_history = session_storage.prepare(self, run, native, settings)
                                options["settings"] = settings
                            prompt = framework.skills.inject(prompt, run["skill_injections"], cwd, run, self.skill_library)
                            skill_dirs = run.get("_skill_read_dirs", [])
                            if skill_dirs:
                                settings["skill_read_dirs"] = skill_dirs
                            if skill_dirs or settings["model"] or settings["native_effort"] or settings["mcp_servers"] or settings.get("connection_mode"):
                                options = {"settings": settings}
                        if first_request and role in ("backend", "frontend"):
                            before = json.loads(run["baseline"]) if run["baseline"] else self.file_state(cwd)
                            with self.tx() as db:
                                db.execute(
                                    "UPDATE runs SET baseline=? WHERE id=?",
                                    (json.dumps(before), run["id"]),
                                )
                        with self.tx() as db:
                            current = self.find(db, rid)
                            prompt = framework.outbound_prompt(db, current, run, prompt, classic=first_request)
                            collaboration = coordination.instructions(db, current, run) if first_request else ""
                            collaboration += coordination.inbox(db, run)
                            if collaboration:
                                prompt = collaboration.strip() + "\n" + prompt
                            references = media.reference_note(db, current, run)
                            query = (references + "\n" if references else "") + prompt
                            if library_request:
                                if session:
                                    db.execute(f"UPDATE chats SET {native_col}=? WHERE id=?", (session, run["chat_id"]))
                                result = file_library.tool_receipt(self, db, current, run, library_request)
                                self.event(db, rid, "tool", actor, file_library.read_notice(result), run["id"])
                                query += "\n本次工具回执\n" + file_library.receipt_text(result, None if session else recent_parts)
                                library_request = None
                        first_request = False
                        tick("invoke")
                        if self.runner is not drivers.run_agent:
                            self.record_delivery(run)
                        previous_session = session
                        reply, session = cli_runner(
                            actor, role, query, session, cwd, callback, cancel, **options
                        )
                        if "report_versions" in run and session != previous_session and not cancel.is_set():
                            raise ValueError("报告复核时原审查会话已变更，请重新审查。")
                        lines = reply.rstrip().splitlines()
                        if lines and (request := coordination.REQUEST.fullmatch(lines[-1].strip())):
                            prompt = "继续本轮任务。\n群内协作回执\n" + coordination.receipt(self, run, request, cancel, callback)
                            continue
                        if lines and (request := skill_reader.REQUEST.fullmatch(lines[-1].strip())):
                            if not skill_dirs:
                                raise ValueError("本轮未分发可读取的 Skill 文件夹")
                            prompt = "继续本轮任务。\nSkill 读取回执\n" + skill_reader.receipt(skill_dirs, request)
                            callback("tool", "按需读取本轮 Skill 资料")
                            continue
                        if lines and LIBRARY_COMMAND.fullmatch(lines[-1].strip()):
                            library_request = lines[-1].strip()
                            prompt = "继续本轮任务。"
                            continue
                        request = re.fullmatch(
                            r"\s*\[\[READ_MESSAGE\s+(\d{1,12})\s+(\d{1,9})\]\]\s*", reply
                        )
                        listing = re.fullmatch(
                            r"\s*\[\[LIST_MESSAGES\s+(\d{1,9})\]\]\s*", reply
                        )
                        if not request and not listing:
                            if session and not cancel.is_set() and (check := self.report_recheck(run, reply)):
                                prompt = check
                                continue
                            break
                        mid, page = (
                            (0, int(listing[1])) if listing else map(int, request.groups())
                        )
                        with self.tx() as db:
                            if session:
                                db.execute(
                                    f"UPDATE chats SET {native_col}=? WHERE id=?",
                                    (session, run["chat_id"]),
                                )
                            original = None if listing else db.execute(
                                "SELECT actor,text FROM events WHERE room_id=? AND id=? AND " + PUBLIC_MESSAGES,
                                (rid, mid),
                            ).fetchone()
                            if listing:
                                receipt = list_messages(db, rid, page)
                            elif (
                                not original
                                or page < 1
                                or (page - 1) * 4000 >= len(original["text"])
                            ):
                                receipt = {
                                    "ok": False,
                                    "error": "本房间没有这条公开消息或该页",
                                    "id": mid,
                                    "page": page,
                                }
                            else:
                                receipt = {
                                    "ok": True,
                                    "id": mid,
                                    "page": page,
                                    "pages": (len(original["text"]) + 3999) // 4000,
                                    "author": original["actor"],
                                    "text": original["text"][
                                        (page - 1) * 4000 : page * 4000
                                    ],
                                }
                            raw = json.dumps(receipt, ensure_ascii=False)
                            db.execute(
                                "INSERT INTO reference_reads(run_id,message_id,page,receipt) VALUES(?,?,?,?)",
                                (run["id"], mid, page, raw),
                            )
                            self.event(
                                db,
                                rid,
                                "tool",
                                actor,
                                ("查看消息目录" if listing else f"读取原文 #{mid}")
                                + f" · 第 {page} 页 · "
                                + ("成功" if receipt["ok"] else "无此页"),
                                run["id"],
                            )
                        prompt = (
                            "继续本轮任务。保留引用的原作者身份。最新工具回执：\n" + raw
                        )
                public, marker = split_reply(reply)
                tick("message", public)
                scope = None
                if role == "synthesis" and marker == "[[CONSENSUS]]":
                    public, scope = split_scope(public)
                if not public:
                    raise ValueError("本轮没有公开正文，无法交接。")
                changes = None
                if before is not None:
                    after = self.file_state(cwd)
                    changes = sorted(
                        k
                        for k in before.keys() | after.keys()
                        if before.get(k) != after.get(k)
                    )
                if local_history and not cancel.is_set():
                    session_storage.record(self, local_history, run, public, callback)
                self.prepare_review_files(run, changes)
                with self.finish_task(run, started) as db:
                    db.execute(
                        "UPDATE runs SET model_used=coalesce(model_used,?), "
                        "model_source=coalesce(model_source,?), effort_used=? WHERE id=?",
                        (
                            settings["model"],
                            "cli_argument" if settings["model"] else None,
                            settings["native_effort"],
                            run["id"],
                        ),
                    )
                    if cancel.is_set():
                        self.fail(
                            db,
                            run,
                            "本轮已中断，工作目录内已有改动需核对。",
                            "interrupted",
                        )
                        continue
                    if session:
                        self.library.remember(db, run["chat_id"], run["source"], session, cwd)
                        db.execute(
                            f"UPDATE chats SET {native_col}=? WHERE id=?",
                            (session, run["chat_id"]),
                        )
                        if not native or native == session:
                            db.execute("UPDATE runs SET params=json_set(params,'$._discussion_native',?) WHERE id=?",
                                       (session, run["id"]))
                    if marker == "[[ASK_USER]]":
                        self.framework.wait_for_answer(db, run, public)
                        continue
                    source = self.event(db, rid, "message", actor, public, run["id"],
                                        file_change_count=len(changes) if changes is not None else None)
                    db.execute("UPDATE chat_participants SET read_up_to_seq=max(read_up_to_seq,?) WHERE room_id=? AND id=?",(run["cutoff"],rid,actor))
                    self.advance(
                        db,
                        run,
                        source,
                        marker,
                        changes,
                        scope,
                        after if before is not None else None,
                    )
            except Exception as exc:
                with self.finish_task(run, started) as db:
                    if isinstance(exc, drivers.ProcessExitUnknown):
                        self.guard_process_exit(db, run, exc)
                    self.fail(
                        db,
                        run,
                        str(exc) or type(exc).__name__,
                        "needs_review" if isinstance(exc, drivers.ProcessExitUnknown) else "interrupted" if cancel.is_set() else "failed",
                        availability=framework.availability_error(str(exc)),
                    )

    def fail(self, db, run, error, status="failed", *, review_action_required=False, availability=None):
        if run["participant_id"]:
            return self.framework.fail(db, run, error, status, review_action_required=review_action_required, availability=availability)
        disposition = db.execute("SELECT disposition FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        if disposition == "advance":
            db.execute("UPDATE runs SET status=?,error=? WHERE id=?",
                       ("needs_review" if status == "needs_review" else "interrupted", error, run["id"]))
            return
        if (
            status == "interrupted"
            and run["id"] in self.active
            and disposition in ("skip", "restart")
            and not self.stop.is_set()
        ):
            db.execute(
                "UPDATE runs SET status=?,error=? WHERE id=?",
                ("skipped" if disposition == "skip" else status, error, run["id"]),
            )
            source = framework.late(db, run["room_id"], 0)
            self.enqueue(
                db, run["room_id"], "synthesis" if disposition == "skip" else "intake", source or run["source_id"]
            )
            return
        db.execute(
            "UPDATE runs SET status=?,error=?,review_action_required=? WHERE id=?",
            (status, error, review_action_required, run["id"]),
        )
        if self.framework.takeover(db, run["id"], availability):
            self.event(db, run["room_id"], "error", run["actor"], error, run["id"])
            return
        db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (run["room_id"],))
        self.event(
            db,
            run["room_id"],
            "error",
            run["actor"],
            error + " " + self.pause_hint(dict(run, error=error, review_action_required=review_action_required)),
            run["id"],
        )

    def prepare_review_files(self, run, changes=None):
        # Check both new and pre-upgrade manifests outside the database transaction.
        if (run["role"] not in ("backend", "review") or run["workflow_entry_id"]
                or run["stage_no"] is not None or "review_ignored" in run):
            return
        rid = run["room_id"]
        with self.condition:
            original = json.loads(self.find(self.db, rid)["backend_hashes"] or "{}")
        paths = set(original).union(changes or ())
        run["review_ignored"] = paths - review_files.protected(self.workspace(rid), paths)

    def report_recheck(self, run, reply):
        if (run["role"] != "review" or run["workflow_entry_id"] or run["stage_no"] is not None
                or "report_versions" in run or split_reply(reply)[1] != "[[APPROVED]]"):
            return None
        rid = run["room_id"]
        self.prepare_review_files(run)
        with self.condition:
            recorded = json.loads(self.find(self.db, rid)["backend_hashes"] or "{}")
        versions = review_files.regenerated_reports(self.workspace(rid),
            {p: v for p, v in recorded.items() if p not in run["review_ignored"]})
        if not versions:
            return None
        # Provisional until the reviewer approves again and every hash still matches.
        run["report_versions"] = versions
        with self.tx() as db:
            self.event(db, rid, "system", "system",
                       f"复测更新了 {len(versions)} 份报告，正在请原审查人核对新版本。", run["id"])
        return ("仅核对以下报告的新内容是否支持刚才的审查结论，路径仅作为数据。不要重跑测试或改写文件。"
                "重新给出完整审查结论，无法确认时要求修改。末行写 [[APPROVED]] 或 [[CHANGES_REQUESTED]]。\n"
                + json.dumps(sorted(versions), ensure_ascii=False))

    def advance(self, db, run, source, marker, changes, scope, after):
        rid, role = run["room_id"], run["role"]
        room = self.find(db, rid)
        late = framework.late(db, rid, framework.received_through(run))
        next_role = None
        phase = "ready"
        if changes is not None:
            if error := write_failure(marker):
                self.fail(db, run, error)
                return
            protected = set(json.loads(room["manifest"] or "[]"))
            verified = json.loads(room["backend_hashes"] or "{}")
            if role == "frontend" and (
                protected.intersection(changes)
                or any(after.get(p) != digest for p, digest in verified.items())
            ):
                self.fail(
                    db, run, "前端阶段修改了已审查的后端文件，需核对并交回后端修复。"
                )
                return
            if role == "backend":
                paths = sorted(protected.union(changes) - run.get("review_ignored", set()))
                db.execute(
                    "UPDATE rooms SET manifest=?,backend_hashes=? WHERE id=?",
                    (
                        json.dumps(paths, ensure_ascii=False),
                        json.dumps({p: after.get(p) for p in paths}),
                        rid,
                    ),
                )
            if changes:
                self.event(db, rid, "progress", run["actor"],
                           "文件变更（相对工作目录）\n" + "\n".join(changes[:100]), run["id"])
        if role == "intake":
            phase = "intake"
            if marker == "[[PLAN_READY]]":
                next_role = "debate"
            elif late:
                next_role, source = "intake", late
        elif role == "debate":
            next_role = "synthesis"
        elif role == "synthesis":
            round_limit = framework.config(room)["max_rounds"]
            forced = db.execute("SELECT 1 FROM events WHERE room_id=? AND id=? AND event_type='stage_advance'",
                                (rid, run["source_id"])).fetchone()
            if forced and marker != "[[CONSENSUS]]":
                self.fail(db, run, "讨论已由用户结束，本次汇总需要提交定稿。可重试汇总。")
                return
            if marker == "[[CONSENSUS]]" and (forced or scope):
                plan = db.execute("SELECT text FROM events WHERE id=?", (source,)).fetchone()[0]
                version = self.framework.proposal(db, rid, source, plan, scope, framework.received_through(run))
                if forced or late:
                    db.execute("UPDATE runs SET status='completed',marker=? WHERE id=?", (marker, run["id"]))
                    db.execute("UPDATE rooms SET phase='awaiting_approval' WHERE id=?", (rid,))
                    if not forced:
                        self.framework.decide(db, self.find(db, rid), version, "approve",
                                              dict(scope=scope, start=bool(room["auto_dev"])), automatic=True)
                    return
                db.execute("UPDATE proposals SET status='approved',decision_mode='automatic',contract_id=?,contract_scope=?,decided_at=CURRENT_TIMESTAMP "
                           "WHERE room_id=? AND version=?", (source, scope, rid, version))
                db.execute(
                    "UPDATE rooms SET contract_id=?,scope=?,fixes=0,manifest=NULL,backend_hashes=NULL WHERE id=?",
                    (source, scope, rid),
                )
                next_role = "frontend" if scope == "frontend" else "backend"
            elif marker == "[[DEBATE_MORE]]" and (round_limit is None or room["rounds"] + 1 < round_limit):
                db.execute("UPDATE rooms SET rounds=rounds+1 WHERE id=?", (rid,))
                next_role = "debate"
            else:
                phase = "intake"
                self.event(
                    db,
                    rid,
                    "system",
                    "system",
                    (
                        "定稿尚未明确开发范围，请说明纯后端、纯前端或全栈。"
                        if marker == "[[CONSENSUS]]" and not scope
                        else "本轮讨论暂告一段落，等待你的决定或补充。"
                    ),
                )
        elif role == "backend":
            next_role = "review"
        elif role == "review":
            recorded = json.loads(room["backend_hashes"] or "{}")
            if marker == "[[APPROVED]]":
                ignored = run.get("review_ignored", set())
                for path in ignored:
                    recorded.pop(path, None)
                versions = run.get("report_versions", {})
                changed = review_files.drift(self.workspace(rid), recorded | versions)
                if changed:
                    detail = "、".join(sorted(changed)[:10])
                    if len(changed) > 10:
                        detail += f" 等 {len(changed)} 个文件"
                    self.fail(db, run, "审查期间后端文件版本发生变化：" + detail, review_action_required=True)
                    return
                if versions or ignored:
                    db.execute("UPDATE rooms SET manifest=?,backend_hashes=? WHERE id=?",
                               (json.dumps(sorted(recorded), ensure_ascii=False), json.dumps(recorded | versions), rid))
                if room["scope"] == "backend":
                    phase = "done"
                elif room["scope"] == "fullstack":
                    next_role = "frontend"
                else:
                    next_role = "synthesis"
            elif marker == "[[CHANGES_REQUESTED]]" and room["fixes"] < 1 and not json.loads(run["params"] or "{}").get("_delivery_followup"):
                db.execute("UPDATE rooms SET fixes=fixes+1 WHERE id=?", (rid,))
                next_role = "backend"
            else:
                if marker == "[[CHANGES_REQUESTED]]":
                    reviewer = run["participant_id"] or "Claude"
                    self.fail(db, run, f"{reviewer} 要求修改。请选择「修改后端」或「重新讨论」。", review_action_required=True)
                else:
                    self.fail(db, run, "审查缺少有效的通过或退回标记。")
                return
        elif role == "frontend":
            phase = "done"
        if json.loads(run["params"] or "{}").get("_delivery_followup") and marker in ("[[APPROVED]]", "[[IMPLEMENTED]]"):
            phase, next_role = "done", None
        if phase == "done" and not next_role:
            self.event(db, rid, "system", "system", "本轮实现已结束，可在本题工作目录验收。")
            framework.report_delivery(db, room)
        db.execute(
            "UPDATE runs SET status='completed', marker=? WHERE id=?",
            (marker, run["id"]),
        )
        if next_role in ("backend", "review", "frontend") and not room["auto_dev"]:
            db.execute("UPDATE rooms SET ready_role=? WHERE id=?", (next_role, rid))
            next_role, phase = None, "ready"
        if next_role:
            self.enqueue(db, rid, next_role, source)
        else:
            db.execute("UPDATE rooms SET phase=? WHERE id=?", (phase, rid))


def instance_id(root):
    return hashlib.sha256(os.path.normcase(str(resolved_folder(root))).encode()).hexdigest()


def make_server(service, port=8768, *, allow_updates=False):
    updates = self_update.WebUpdate(service) if allow_updates else None
    setup_key = secrets.token_urlsafe(32)
    boot = secrets.token_hex(12)
    instance = instance_id(service.root)
    web_types = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml"}

    @lru_cache(maxsize=64)
    def static_body(asset, version, compress):
        # The stat version invalidates cached representations on edit or replacement.
        body = asset.read_bytes()
        if compress:
            body = gzip.compress(body, compresslevel=5, mtime=0)
        return body, '"' + hashlib.sha256(body).hexdigest() + '"'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def require_library_owner(self, message="首次管理资料库，请从服务启动时显示的工作台链接打开本页"):
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
            except CookieError:
                pass
            value = cookies.get(f"wb_library_{self.server.server_port}")
            if not value or not value.value.isascii() or not secrets.compare_digest(value.value, service.library_owner):
                raise ApiError(403, message)

        def accepts_gzip(self):
            for value in self.headers.get("Accept-Encoding", "").lower().split(","):
                name, _, param = value.partition(";")
                if name.strip() == "gzip":
                    if not param:
                        return True
                    try:
                        return 0 < float(param.strip().removeprefix("q=")) <= 1
                    except ValueError:
                        return False
            return False

        def send_payload(self, status, value, content_type="application/json; charset=utf-8",
                         headers=None, *, cache="no-store"):
            if not isinstance(value, bytes):
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
                if len(value) >= 4096 and urlsplit(self.path).path.endswith("/view") and self.accepts_gzip():
                    value = gzip.compress(value, compresslevel=1)
                    headers = {**(headers or {}), "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if status != 304:
                self.send_header("Content-Length", str(len(value)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, val in (headers or {}).items():
                self.send_header(key, val)
            try:
                self.end_headers()
                self.wfile.write(value)
            except ConnectionError:
                return  # A sidebar change can close the old chat request before its response.

        def route(self):
            addr = f"127.0.0.1:{self.server.server_port}"
            alt = f"localhost:{self.server.server_port}"
            if self.headers.get("Host") not in (addr, alt):
                raise ApiError(403, "仅允许本机访问")
            url = urlsplit(self.path)
            path = url.path
            if self.headers.get("Authorization", "").startswith("Bearer wb-file-") and not path.startswith("/api/file-downloads/"):
                raise ApiError(403, "运行下载凭据仅能读取对应文件")
            if self.command == "GET" and path == "/api/clock":
                return self.send_payload(200, {"server_ms": time.time_ns() // 1_000_000},
                                         headers={"X-Workbench-Instance": instance})
            post = self.command == "POST"
            data = {}
            upload = re.fullmatch(r"/api/chats/([a-f0-9]{32})/attachments", path)
            library_route = re.fullmatch(r"/api/projects/([a-f0-9]{32})/file-library/(files|access)(?:/([a-f0-9]{32}))?", path)
            storage_route = re.fullmatch(r"/api/file-library/(root|tree)", path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if self.command == "GET" and path == "/" and "library_setup" in query:
                key = query["library_setup"]
                if not key.isascii() or not secrets.compare_digest(key, setup_key):
                    raise ApiError(403, "资料库管理入口无效，请使用当前服务的启动链接")
                cookie = (f"wb_library_{self.server.server_port}={service.library_owner}; Path=/api/; "
                          "HttpOnly; SameSite=Strict; Max-Age=31536000")
                return self.send_payload(303, b"", headers={"Location":"/", "Set-Cookie":cookie, "Referrer-Policy":"no-referrer"})
            handle = re.fullmatch(r"/api/file-downloads/([0-9]{1,18})/([a-f0-9]{32})", path)
            if handle and self.command == "GET":
                result = file_library.run_download(service, int(handle[1]), handle[2], self.headers.get("Authorization"),
                                                   query, self.headers.get("Range"))
                return self.send_payload(*result)
            if storage_route or library_route or re.fullmatch(r"/api/chats/[a-f0-9]{32}/attachments(?:/[a-f0-9]{32}|/from-file)?", path):
                self.require_library_owner()
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                origin = self.headers.get("Origin")
                if origin and origin not in ("http://" + addr, "http://" + alt):
                    raise ApiError(403, "请求来源不匹配")
                length = int(self.headers.get("Content-Length", "0"))
                skill_upload = path == "/api/skills/import" and self.headers.get_content_type() in (
                    "application/zip", "application/x-zip-compressed", "application/octet-stream")
                if post and (skill_upload or upload or library_route and library_route[2] == "files" and not library_route[3]):
                    if self.headers.get("Content-Length") is None or self.headers.get("Transfer-Encoding"):
                        raise ApiError(411, "文件上传需要 Content-Length")
                    if skill_upload:
                        return self.send_payload(201, skills.import_archive_upload(service.skill_library, self.rfile, length, query))
                    entry = file_library.store(service, library_route[1] if library_route else None, upload[1] if upload else None,
                                               query.get("name", "file"), self.headers.get_content_type(), self.rfile, length,
                                               query.get("folder", ""))
                    return self.send_payload(201, entry)
                if self.command == "DELETE" and length == 0:
                    length = 0
                elif self.headers.get_content_type() != "application/json":
                    raise ApiError(415, "需要 JSON")
                if not int(self.command != "DELETE") <= length <= 131072:
                    raise ApiError(413, "消息体长度无效")
                data = json.loads(self.rfile.read(length)) if length else {}
                if not isinstance(data, dict):
                    raise ApiError(400, "需要 JSON 对象")
                if (data.get("attachment_ids") or re.fullmatch(r"/api/chats/[a-f0-9]{32}/events/\d+/forward", path)):
                    self.require_library_owner()
            if path == "/api/workbench-update" and self.command == "GET":
                return self.send_payload(200, {"version": self_update.version(), "enabled": bool(updates), "boot": boot,
                                               "method": self_update.installation(ROOT)})
            if path in ("/api/workbench-update/check", "/api/workbench-update/apply") and post:
                if not updates:
                    raise ApiError(409, "本次启动未启用工作台更新")
                if path.endswith("/apply"):
                    self.require_library_owner("请从终端启动工作台时显示的完整链接打开页面，再更新。")
                    if not origin:
                        raise ApiError(403, "仅允许本机工作台页面发起更新")
                result = updates.request(path.rsplit("/", 1)[1], data)
                result["boot"] = boot
                if result["status"] == "restarting":
                    try:
                        self.send_payload(202, result)
                    finally:
                        self.server.shutdown()
                    return
                return self.send_payload(200, result)
            if login := re.fullmatch(r"/api/login-attempts/([0-9a-f]{32})", path):
                self.require_library_owner("请从服务启动时显示的工作台链接打开页面，再继续授权。")
                return self.send_payload(200, service.workbench.login_sessions.handle(self.command, login[1], data))
            if storage_route:
                if storage_route[1] == "tree" and self.command == "GET":
                    with service.condition:
                        result = library_storage.tree(service.db, service.root, query)
                elif storage_route[1] == "root" and self.command in ("GET", "PATCH"):
                    with service.tx() if self.command == "PATCH" else service.condition:
                        result = library_storage.root_setting(service.db, service.root, data if self.command == "PATCH" else None)
                else:
                    raise ApiError(404, "未知资料目录操作")
                return self.send_payload(200, result)
            if library_route:
                with service.tx() if self.command == "PATCH" else service.condition:
                    db = service.db
                    pid, action, fid = library_route.groups()
                    if action == "files" and self.command == "GET":
                        file_library.project(db, pid)
                        if fid:
                            row = db.execute("SELECT * FROM attachments WHERE project_id=? AND id=? AND published=1",
                                             (pid, fid)).fetchone()
                            if not row:
                                raise ApiError(404, "资料不存在")
                            result = file_library.download(db, row, query, self.headers.get("Range"))
                        else:
                            result = 200, file_library.catalog(db, "project_id=? AND published=1", (pid,), query.get("page", 1))
                    elif action == "access" and not fid and self.command in ("GET", "PATCH"):
                        result = 200, file_library.access(db, pid, data if self.command == "PATCH" else None)
                    else:
                        raise ApiError(404, "未找到资料库接口")
                return self.send_payload(*result)
            files = re.fullmatch(r"/api/chats/([a-f0-9]{32})/(files|file(?:/data|/open)?)", path)
            attachment = re.fullmatch(r"/api/chats/([a-f0-9]{32})/attachments/([a-f0-9]{32})", path)
            if attachment and self.command == "GET":
                return self.send_payload(*media.content(service, attachment[1], attachment[2], query, self.headers.get("Range")))
            if attachment and self.command == "DELETE":
                with service.tx() as db:
                    service.find(db, attachment[1])
                    media.discard(service, db, attachment[1], attachment[2])
                with service.tx() as db:
                    library_storage.collect(db)
                return self.send_payload(200, {"deleted": attachment[2]})
            snapshot = re.fullmatch(r"/api/chats/([a-f0-9]{32})/attachments/from-file", path)
            if post and snapshot:
                _, source, *_ = workspace_files.locate(service, snapshot[1], data)
                if not source.is_file():
                    raise ApiError(404, "请选择项目中的文件")
                with source.open("rb") as stream:
                    entry = file_library.store(service, None, snapshot[1], source.name, mimetypes.guess_type(source.name)[0],
                                               stream, os.fstat(stream.fileno()).st_size, data.get("folder", ""))
                return self.send_payload(201, entry)
            if files and self.command == ("POST" if files[2] == "file/open" else "GET"):
                params = data if post else {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}
                result = workspace_files.browse(service, files[1], files[2], params)
                return self.send_payload(*result)
            stream = re.fullmatch(r"/api/chats/([a-f0-9]{32})(?:/participants/([\w.-]+))?/events", path)
            if self.command == "GET" and stream:
                after = framework.event_cursor(self.headers.get("Last-Event-ID") or query.get("after", "0"))
                activity = framework.event_cursor(query["activity"]) if not stream[2] and "activity" in query else None
                return self.events(stream[1], after, stream[2], activity)
            preset = re.fullmatch(r"/api/chats/([a-f0-9]{32})/(triggers/presets)/([a-z_]+)", path)
            if preset:
                return self.send_payload(*triggers.route(service, self.command, *preset.groups(), data))
            rule = re.fullmatch(r"/api/chats/([a-f0-9]{32})/(triggers|signals)(?:/([0-9]{1,18}))?", path)
            if rule:
                return self.send_payload(*triggers.route(service, self.command, *rule.groups(), data))
            response = service.framework.route(self.command, path, data, query=query)
            if response is None:
                response = service.workbench.route(self.command, path, data)
            if response is not None:
                return self.send_payload(*response)
            if self.command not in ("GET", "POST"):
                raise ApiError(404, "未找到")
            if path == "/api/rooms":
                return self.send_payload(
                    201 if post else 200,
                    (
                        service.create(data.get("project_name"))
                        if post
                        else service.rooms()
                    ),
                )
            match = re.fullmatch(r"/api/rooms/([a-f0-9]{32})(/messages)?", path)
            if match and post == bool(match[2]):
                return self.send_payload(
                    200,
                    (
                        service.post(match[1], data)
                        if post
                        else service.snapshot(match[1])
                    ),
                )
            if self.command == "GET" and not path.startswith("/api/"):
                rel = "index.html" if path == "/" else path.lstrip("/")
                # Older pages request the JavaScript modules at the root URL.
                if "/" not in rel and rel.endswith(".js"):
                    rel = "js/" + rel
                web_root = WEB_ROOT.resolve()
                asset = (web_root / rel).resolve()
                mime = web_types.get(asset.suffix.lower())
                if (mime and asset.is_relative_to(web_root) and asset.is_file()
                        and not any(p.startswith(".") for p in asset.relative_to(web_root).parts)):
                    info = asset.stat()
                    version = info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
                    compress = info.st_size >= 1024 and self.accepts_gzip()
                    body, tag = static_body(asset, version, compress)
                    headers = {"ETag": tag, "Vary": "Accept-Encoding"}
                    if compress:
                        headers["Content-Encoding"] = "gzip"
                    tags = self.headers.get("If-None-Match", "").split(",")
                    if any(t.strip().removeprefix("W/") in (tag, "*") for t in tags):
                        return self.send_payload(304, b"", mime, headers, cache="no-cache")
                    return self.send_payload(200, body, mime, headers, cache="no-cache")
            raise ApiError(404, "未找到")

        def events(self, rid, after, participant, activity=None):
            with service.condition:
                room = service.find(service.db, rid)
                if participant:
                    service.framework.participant(service.db, room, participant)
            visible = (
                "visibility='private' AND EXISTS(SELECT 1 FROM json_each(targets) WHERE value=?)"
                if participant
                else "visibility!='private'"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            heartbeat = time.monotonic() + 12
            while not service.stop.is_set():
                with service.condition:
                    room = service.db.execute(
                        "SELECT (SELECT max(id) FROM events WHERE room_id=rooms.id), "
                        "CASE WHEN ? IS NOT NULL THEN (SELECT max(id) FROM trigger_activity WHERE room_id=rooms.id) END "
                        "FROM rooms WHERE id=? AND library_deleting=0", (activity,rid)
                    ).fetchone()
                    if not room:
                        return
                    newest = room[0] or 0
                    batch = [] if newest <= after else service.db.execute(
                        "SELECT * FROM events WHERE room_id=? AND id>? AND " + visible + " ORDER BY id LIMIT 100",
                        (rid, after, participant) if participant else (rid, after),
                    ).fetchall()
                    deliveries = {r["id"]: framework.event_data(r, service.framework.native_approvals, db=service.db)
                                  for r in batch if r["event_type"] == "workflow_completed" or r["superseded_by"]}
                    # Activity notifications have no SSE id and never advance the chat cursor.
                    latest = room[1]
                    changed = latest is not None and latest > activity
                    if not batch and not changed:
                        # Advance only this reader past invisible rows. Never send their IDs to the client.
                        after = max(after, newest)
                        # Other rooms share this condition. Their traffic must not postpone this heartbeat.
                        remaining = heartbeat - time.monotonic()
                        if remaining > 0 and service.condition.wait(timeout=remaining):
                            continue
                if changed:
                    self.wfile.write(f'event: coordination_activity\ndata: {{"activity_id":{latest}}}\n\n'.encode())
                    activity = latest
                elif not batch:
                    self.wfile.write(b": heartbeat\n\n")
                for row in batch:
                    obj = deliveries.get(row["id"]) or framework.event_data(row, service.framework.native_approvals)
                    self.wfile.write(
                        f"id: {row['id']}\nevent: {obj['event_type']}\ndata: {json.dumps(obj,ensure_ascii=False)}\n\n".encode()
                    )
                    after = row["id"]
                self.wfile.flush()
                heartbeat = time.monotonic() + 12

        def handle_api(self):
            writing = updates and self.command != "GET"
            if writing:
                with service.condition:
                    if service.updating:
                        return self.send_payload(503, {"error": "工作台正在升级，请稍后重试"})
                    updates.writers += 1
            try:
                self.route()
            except ApiError as exc:
                self.send_payload(exc.code, {"error": str(exc)})
            except (ValueError, UnicodeError) as exc:
                self.send_payload(400, {"error": str(exc) or "请求格式无效"})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception:
                import traceback

                traceback.print_exc()
                self.send_payload(500, {"error": "服务异常，请检查服务日志"})
            finally:
                if writing:
                    with service.condition:
                        updates.writers -= 1

        do_GET = handle_api
        do_POST = handle_api
        do_PATCH = handle_api
        do_PUT = handle_api
        do_DELETE = handle_api

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.updates = updates
    service.download_port = server.server_port
    server.workbench_url = f"http://127.0.0.1:{server.server_port}/?library_setup={setup_key}"
    return server


def open_existing(port, data):
    # Check the local listener before opening the database or starting another scheduler.
    if os.name == "nt":
        # Windows can spend two seconds retrying a refused loopback connection.
        # Exclusive bind succeeds only when the address is free. On any failure
        # keep the full HTTP identity check, including the data directory.
        try:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", port))
            return False
        except OSError:
            pass
    client = HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        client.request("GET", "/api/clock")
        response = client.getresponse()
        if response.status != 200 or response.getheader("X-Workbench-Instance") != instance_id(data):
            raise SystemExit(f"端口 {port} 已被其他服务占用，请检查已启动的工作台或另选端口。")
    except ConnectionRefusedError:
        return False
    except (OSError, HTTPException) as exc:
        raise SystemExit(f"无法确认端口 {port} 上的服务，请检查后重试。{exc}") from None
    finally:
        client.close()
    url = f"http://127.0.0.1:{port}/"
    if not webbrowser.open(url):
        raise SystemExit(f"工作台已启动，请用浏览器打开 {url}")
    return True


def main():
    parser = argparse.ArgumentParser(description="Agent Workbench · 本机多 Agent 群聊与工作流")
    parser.add_argument("--port", type=int, default=8768, help="本机端口，默认 8768。设为 0 由系统分配")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA, help="存档目录，默认使用工作台根目录下的 .room-data")
    parser.add_argument("--open", action=argparse.BooleanOptionalAction, default=False,
                        help="在浏览器打开工作台，已启动时复用。短命令默认打开，--no-open 只启动服务")
    parser.add_argument("action", nargs="?", choices=("update", "rollback"), help="升级工作台或回到上一版程序")
    parser.add_argument("--check", action="store_true", help="配合 update 只检查正式版，不安装")
    args = parser.parse_args()
    if args.action:
        import updater
        return updater.cli(args)
    if args.check:
        parser.error("--check 需要配合 update 使用")
    if args.open and args.port and open_existing(args.port, args.data):
        return
    if os.name == "posix":
        # Let child launchers using /usr/bin/env find the same Node as discovery.
        from backend.agents.cli_paths import search_path
        os.environ["PATH"] = search_path()
    service = RoomService(args.data)
    try:
        server = make_server(service, args.port, allow_updates=True)
        print(f"工作台 {server.workbench_url}", flush=True)
        try:
            if args.open:
                print("使用期间请保留此窗口，按 Ctrl+C 停止服务。", flush=True)
                webbrowser.open(server.workbench_url)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        service.close()
    if server.updates.pending:
        server.updates.restart(server.server_port)


if __name__ == "__main__":
    main()
