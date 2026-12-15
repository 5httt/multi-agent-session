"""Sidebar organization and synchronization of native conversations owned by a room."""

import sqlite3
import subprocess
import threading
import uuid
from pathlib import Path

from backend import media
from backend.projects import library_storage

from backend.agents.native_history import NativeStore, client_home, registered_history_dirs
from backend.workbench import ApiError, fields, label

SCHEMA = """
CREATE TABLE IF NOT EXISTS sidebar_folders(
 id TEXT PRIMARY KEY,project_id TEXT REFERENCES projects(id),name TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS folder_names ON sidebar_folders(ifnull(project_id,''),name);
CREATE TABLE IF NOT EXISTS native_mirrors(
 binding_id INTEGER REFERENCES chats(id),route TEXT,client TEXT,home TEXT,native TEXT,work TEXT,title TEXT,
 PRIMARY KEY(binding_id,route,native));
CREATE TABLE IF NOT EXISTS native_projects(
 project_id TEXT REFERENCES projects(id),client TEXT,home TEXT,owned_folder TEXT,PRIMARY KEY(project_id,client,home));
"""

ERRORS = (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, ApiError)


class Library:
    def __init__(self, service, store):
        self.s = service
        self.store = NativeStore() if store is None else store
        self.lock = threading.RLock()
        self.syncing = set()

    def folders(self, project=None):
        return [dict(r) for r in self.s.db.execute(
            "SELECT id,name,project_id FROM sidebar_folders WHERE project_id IS ? ORDER BY name,id", (project,))]

    def manage_folder(self, did, method, data):
        db = self.s.db
        fields(data, ("name", "project_id") if method == "POST" else ("name",) if method == "PATCH" else ())
        if method == "POST":
            pid = data.get("project_id")
            if pid is not None:
                self.s.workbench._project(pid)
            did = uuid.uuid4().hex
        else:
            row = db.execute("SELECT * FROM sidebar_folders WHERE id=?", (did,)).fetchone()
            if not row:
                raise ApiError(404, "整理文件夹不存在")
            pid = row["project_id"]
        if method == "DELETE":
            db.execute("DELETE FROM sidebar_folders WHERE id=?", (did,))
            return {"deleted": did}
        name = label(data.get("name"), "文件夹")
        try:
            if method == "POST":
                db.execute("INSERT INTO sidebar_folders(id,name,project_id) VALUES(?,?,?)", (did, name, pid))
            else:
                db.execute("UPDATE sidebar_folders SET name=? WHERE id=?", (name, did))
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "此处已有同名整理文件夹") from exc
        return dict(id=did, name=name, project_id=pid)

    def move(self, kind, key, data):
        fields(data, ("folder_id",))
        if "folder_id" not in data:
            raise ApiError(400, "需要 folder_id，移出文件夹时传 null")
        db, folder = self.s.db, data["folder_id"]
        if kind == "projects":
            self.s.workbench._project(key)
            table, scope = "projects", None
        else:
            table, scope = "rooms", self.s.find(db, key)["project_id"]
        if folder is not None and (not isinstance(folder, str) or not db.execute(
            "SELECT 1 FROM sidebar_folders WHERE id=? AND project_id IS ?", (folder, scope)
        ).fetchone()):
            raise ApiError(400, "此整理文件夹不属于当前层级或项目")
        db.execute(f"UPDATE {table} SET folder_id=? WHERE id=?", (folder, key))
        return {"id": key, "folder_id": folder}

    def register_codex(self, project):
        if not self.store:
            return
        home = client_home("gpt").resolve()
        with self.lock:
            try:
                with self.s.condition:
                    self.s.workbench._project(project["id"])
                self.store.ensure_codex_project(home, Path(project["path"]), project)
                with self.s.tx() as db:
                    self.track_project(db, project["id"], "gpt", home)
            except ERRORS as exc:
                return str(exc)

    @staticmethod
    def track_project(db, pid, client, home, folder=None):
        db.execute("INSERT INTO native_projects VALUES(?,?,?,?) ON CONFLICT(project_id,client,home) "
                   "DO UPDATE SET owned_folder=coalesce(owned_folder,excluded.owned_folder)",
                   (pid, client, str(home), str(folder) if folder else None))

    def remember(self, db, bid, src, sid, work, title=None):
        if not self.store or not sid or src["runner"] not in ("gpt", "gemini", "claude"):
            return
        client = "antigravity" if src["connection"] == "account" else src["runner"]
        home = client_home(client, src.get("account", {}).get("config_dir")).resolve()
        db.execute("INSERT INTO native_mirrors VALUES(?,?,?,?,?,?,?) ON CONFLICT(binding_id,route,native) DO UPDATE "
                   "SET title=coalesce(excluded.title,native_mirrors.title)",
                   (bid, src["route"], client, str(home), sid, str(work), title))

    @staticmethod
    def busy(db, rooms):
        return any(db.execute("SELECT 1 FROM runs WHERE room_id=? AND (exit_guard IS NOT NULL OR status IN ('queued','running','stopping'))",
                              (rid,)).fetchone() for rid in rooms)

    def sync(self, rid, *, pending_only=False):
        result = {"synced": [], "errors": {}}
        if not self.store:
            return result
        with self.lock:
            with self.s.condition:
                db = self.s.db
                room = self.s.find(db, rid)
                project = dict(self.s.workbench._project(room["project_id"]))
                if self.busy(db, [rid]):
                    raise ApiError(409, "请等当前执行结束后再同步原生会话")
                members = db.execute("SELECT * FROM chat_participants WHERE room_id=? AND removed=0", (rid,)).fetchall()
                self.syncing.add(rid)
            try:
                for m in members:
                    try:
                        if self.sync_member(room, project, m, pending_only):
                            result["synced"].append(m["id"])
                    except ERRORS as exc:
                        result["errors"][m["id"]] = str(exc)
            finally:
                with self.s.condition:
                    self.syncing.discard(rid)
            with self.s.tx() as db:
                db.execute("UPDATE rooms SET native_index_title=? WHERE id=?",
                           (None if result["errors"] else room["title"], rid))
            return result

    def sync_member(self, room, project, member, pending_only):
        rid, seat = room["id"], member["id"]
        with self.s.tx() as db:
            agent = self.s.framework.sources.one("agents", member["agent_id"])
            if agent["source_kind"] not in ("cli", "local_profile") and not agent["source_config"].get("borrow_runner"):
                return False
            _, src = self.s.framework.effective(db, room, member, {})
            if src["kind"] not in ("cli", "local_profile") and not src.get("borrow_runner"):
                return False
            client = "antigravity" if src["connection"] == "account" else src["runner"]
            if client not in ("gpt", "gemini", "claude", "antigravity"):
                return False
            home = client_home(client, src.get("account", {}).get("config_dir")).resolve()
            bind = db.execute("SELECT * FROM chats WHERE room_id=? AND actor=? AND active=1", (rid, seat)).fetchone()
            if not bind:
                db.execute("INSERT INTO chats(room_id,actor,name,active) VALUES(?,?,'初始',1)", (rid, seat))
                bind = db.execute("SELECT * FROM chats WHERE room_id=? AND actor=? AND active=1", (rid, seat)).fetchone()
            bid, route = bind["id"], src["route"]
            old = db.execute("SELECT native FROM session_routes WHERE binding_id=? AND route=?", (bid, route)).fetchone()
            mirror = db.execute("SELECT * FROM native_mirrors WHERE binding_id=? AND route=? ORDER BY rowid DESC LIMIT 1",
                                (bid, route)).fetchone()
            native = old[0] if old and old[0] else None
            if not native and src["legacy"]:
                native = bind["account_native" if client == "antigravity" else "native"]
            if not native and mirror:
                native = mirror["native"]
            title = room["title"] if bind["name"] == "初始" else f'{room["title"]} · {bind["name"]}'
            if pending_only and old and mirror and old[0] == mirror["native"] and mirror["title"] == title:
                return True

        existing_dirs = registered_history_dirs(client, home) if client in ("claude", "gemini") and not native else None

        def remember(sid, named=None, directory=None):
            with self.s.tx() as db:
                owned = directory if directory and existing_dirs is not None and directory.resolve() not in existing_dirs else None
                self.track_project(db, project["id"], client, home, owned)
                self.remember(db, bid, src, sid, work, named)

        work = Path(bind["legacy_dir"] if bind["legacy_dir"] and client == "gemini" else project["path"])
        sid = self.store.sync(client, home, work, project, title, native, remember)
        with self.s.tx() as db:
            self.s.framework.save_native(db, bid, src, sid, bind["since"])
            remember(sid, title)
        return True

    def references(self, db):
        # Count bindings even when inactive, private, removed, or attached to a different account now.
        refs = {}
        profiles = {r["id"]: r["config_dir"] for r in db.execute("SELECT id,config_dir FROM auth_accounts")}
        for b in db.execute("SELECT c.*,p.path FROM chats c JOIN rooms r ON r.id=c.room_id "
                            "JOIN projects p ON p.id=r.project_id"):
            def add(client, home, sid, work=None):
                if sid and client in ("gpt", "gemini", "claude", "antigravity"):
                    key = (client, Path(home).resolve(), sid)
                    default = b["legacy_dir"] if b["legacy_dir"] and client == "gemini" else b["path"]
                    refs.setdefault(key, {}).setdefault(b["room_id"], Path(work or default))

            homes = {}
            for m in db.execute("SELECT * FROM native_mirrors WHERE binding_id=?", (b["id"],)):
                homes[m["route"], m["native"]] = m["home"]
                add(m["client"], m["home"], m["native"], m["work"])
            for row in db.execute("SELECT route,native FROM session_routes WHERE binding_id=?", (b["id"],)):
                parts = row["route"].split("|")
                if len(parts) != 5 or parts[1] not in ("gpt", "gemini", "claude") or not row["native"]:
                    continue
                client = "antigravity" if parts[4] == "account" else parts[1]
                home = homes.get((row["route"], row["native"])) or client_home(client, profiles.get(parts[2]))
                add(client, home, row["native"])
            if b["actor"] in ("gpt", "gemini", "claude"):
                add(b["actor"], client_home(b["actor"]), b["native"])
                if b["actor"] == "gemini":
                    add("antigravity", client_home("antigravity"), b["account_native"])
        return refs

    def delete(self, kind, key):
        is_project = kind == "projects"
        with self.lock:
            with self.s.tx() as db:
                table = "projects" if is_project else "rooms"
                row = db.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
                if not row:
                    raise ApiError(404, "项目或群聊不存在")
                pid = key if is_project else row["project_id"]
                project = dict(db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone())
                rooms = {r[0] for r in db.execute("SELECT id FROM rooms WHERE project_id=?", (pid,))} if is_project else {key}
                if self.busy(db, rooms):
                    raise ApiError(409, "群内仍有任务，请先停止或等待执行结束，再删除")
                if is_project:
                    db.execute("UPDATE projects SET library_deleting=1 WHERE id=?", (key,))
                db.executemany("UPDATE rooms SET library_deleting=1 WHERE id=?", [(rid,) for rid in rooms])
                targets = [(client, home, next(iter(owners.values())), sid)
                           for (client, home, sid), owners in self.references(db).items() if owners.keys() <= rooms]
                profiles = list(db.execute("SELECT client,home,owned_folder FROM native_projects WHERE project_id=?", (pid,)))
            if self.store:
                try:
                    for client, home, work, sid in targets:
                        self.store.delete(client, home, work, sid)
                    if is_project:
                        for client, home, folder in profiles:
                            self.store.forget_project(client, Path(home), Path(project["path"]),
                                                      dict(project, native_folder=folder))
                except ERRORS as exc:
                    raise ApiError(409, f"{client} 原生清理未完成，可在侧栏重试删除。{exc}") from exc
            with self.s.tx() as db:
                for rid in rooms:
                    for aid, in list(db.execute("SELECT id FROM attachments WHERE room_id=?", (rid,))):
                        media.discard(self.s, db, rid, aid, deleting_room=True)
                    for table in ("native_mirrors", "session_routes"):
                        db.execute(f"DELETE FROM {table} WHERE binding_id IN (SELECT id FROM chats WHERE room_id=?)", (rid,))
                    db.execute("DELETE FROM reference_reads WHERE run_id IN (SELECT id FROM runs WHERE room_id=?)", (rid,))
                    for table in ("runs", "events", "sessions", "proposals", "discussion_rounds", "chat_settings",
                                  "chat_participants", "stage_files", "chats"):
                        db.execute(f"DELETE FROM {table} WHERE room_id=?", (rid,))
                    db.execute("UPDATE projects SET writer_chat=NULL WHERE writer_chat=?", (rid,))
                    db.execute("DELETE FROM rooms WHERE id=?", (rid,))
                if is_project:
                    for table in ("agent_project_settings", "project_members", "native_projects", "sidebar_folders"):
                        db.execute(f"DELETE FROM {table} WHERE project_id=?", (key,))
                    db.execute("DELETE FROM projects WHERE id=?", (key,))
            with self.s.tx() as db:
                library_storage.collect(db)
            return {"deleted": key, "chats": sorted(rooms)}

    def route(self, method, parts, data):
        match method, parts:
            case "POST", ["sidebar-folders"]:
                with self.s.tx():
                    return 201, self.manage_folder(None, method, data)
            case ("PATCH" | "DELETE"), ["sidebar-folders", fid]:
                with self.s.tx():
                    return 200, self.manage_folder(fid, method, data)
            case "PATCH", [("projects" | "chats") as kind, key, "folder"]:
                with self.s.tx():
                    return 200, self.move(kind, key, data)
            case "DELETE", [("projects" | "chats") as kind, key]:
                fields(data, ())
                return 200, self.delete(kind, key)
            case "POST", ["chats", rid, "native-sync"]:
                fields(data, ("pending_only",))
                pending = data.get("pending_only", False)
                if type(pending) is not bool:
                    raise ApiError(400, "pending_only 需要布尔值")
                return 200, self.sync(rid, pending_only=pending)
            case "POST", ["projects", pid, "native-sync"]:
                fields(data, ())
                with self.s.condition:
                    project = dict(self.s.workbench._project(pid))
                    chats = self.s.db.execute("SELECT id,title FROM rooms WHERE project_id=?", (pid,)).fetchall()
                errors = {}
                if error := self.register_codex(project):
                    errors["Codex 项目"] = error
                for room in chats:
                    try:
                        report = self.sync(room["id"])
                        errors.update({f"{room['title']} · {seat}": msg for seat, msg in report["errors"].items()})
                    except ApiError as exc:
                        errors[f"{room['title']} · {room['id'][:8]}"] = str(exc)
                return 200, {"chats": len(chats), "errors": errors}

