"""Projects own working directories. Existing rooms are their public group chats."""

import hashlib
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from backend import workflow_status
from backend.agents import antigravity, drivers, runner_catalog
from backend.agents.login_session import LoginSessions
from backend.paths import WORKSPACES, portable_name, resolved_folder, same_folder
from backend.projects import chat_index, project_sync
from backend.projects.folder_picker import choose_directory

ACTIVE_LOGINS = ("pending", "reauthorizing")

# Only a new public decision or stop should revive a dismissed reminder.
ATTENTION_EVENT = """visibility!='private' AND (kind IN ('error','decision','contract')
    OR event_type IN ('workflow_status','proposal','pause_requested','native_approval','native_approval_answer',
                      'agent_question','question_answer'))"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS runner_connections(runner TEXT PRIMARY KEY, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runner_catalog_cache(
 runner TEXT NOT NULL, mode TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(runner,mode));
CREATE TABLE IF NOT EXISTS projects(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, mcp_servers TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS agents(
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, runner TEXT NOT NULL, core INTEGER NOT NULL DEFAULT 0,
 model TEXT, effort TEXT NOT NULL DEFAULT 'auto', role_prompt TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS project_members(
 project_id TEXT REFERENCES projects(id), runner TEXT NOT NULL, overrides TEXT NOT NULL DEFAULT '{}',
 status TEXT NOT NULL DEFAULT 'pending', detail TEXT, trust TEXT, PRIMARY KEY(project_id,runner));
CREATE TABLE IF NOT EXISTS chat_settings(
 room_id TEXT REFERENCES rooms(id), runner TEXT NOT NULL, overrides TEXT NOT NULL,
 PRIMARY KEY(room_id,runner));
CREATE TABLE IF NOT EXISTS new_chat_default(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ignored_attention(
 room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE, stop_key TEXT NOT NULL);
"""

PORTABLE_SEAT_OPTIONS = {"model", "effort", "temperature", "top_p", "max_tokens",
                         "thinking_budget", "timeout_sec", "stream", "ask_user", "account_id", "provider_id"}


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def fields(data, allowed):
    unexpected = data.keys() - set(allowed)
    if unexpected:
        raise ApiError(400, "未知字段：" + "、".join(sorted(unexpected)))


def label(value, kind):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[^\x00-\x1f\x7f]{1,80}", value)
        or not value.strip()
    ):
        raise ApiError(400, f"{kind}需要 1 至 80 字的名称")
    return value.strip()


def project_name(value):
    if not portable_name(value, 60):
        raise ApiError(400, "项目名必须是有效的单个目录名（最多 60 字）。")
    return value


def absolute_folder(value):
    if not isinstance(value, str) or "\0" in value or not Path(value).is_absolute():
        raise ApiError(400, "需要文件夹的绝对路径")
    try:
        return resolved_folder(value)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ApiError(400, "无法解析文件夹路径") from exc


def browse_folders(data):
    fields(data, ("path",))
    folder = absolute_folder(data["path"]) if "path" in data else Path.home()
    try:
        with os.scandir(folder) as entries:
            folders = sorted((e.name for e in entries if e.is_dir()), key=str.casefold)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ApiError(404, "文件夹不存在") from exc
    except OSError as exc:
        raise ApiError(403, "无法读取这个文件夹") from exc
    return dict(path=str(folder), parent=str(folder.parent), folders=folders,
                roots=os.listdrives() if os.name == "nt" else ["/"], separator=os.sep)


def insert_project(db, pid, name, path, servers):
    db.execute(
        "INSERT INTO projects(id,name,path,mcp_servers) VALUES(?,?,?,?)",
        (pid, name, str(path), json.dumps(servers)),
    )
    db.executemany(
        "INSERT INTO project_members(project_id,runner) VALUES(?,?)",
        [(pid, a) for a in chat_index.ACTORS],
    )


def migrate(db, root):
    db.execute("CREATE INDEX IF NOT EXISTS project_rooms ON rooms(project_id)")
    db.executemany(
        "INSERT OR IGNORE INTO agents(id,name,runner,core) VALUES(?,?,?,1)",
        [(a, a.upper() if a == "gpt" else a.capitalize(), a) for a in chat_index.ACTORS],
    )
    for r in db.execute("SELECT * FROM rooms WHERE project_id IS NULL").fetchall():
        pid = uuid.uuid4().hex
        work = root / WORKSPACES / r["id"] / (r["project_dir"] or "")
        insert_project(db, pid, r["project_dir"] or r["title"], work, {})
        db.execute("UPDATE rooms SET project_id=? WHERE id=?", (pid, r["id"]))


class Workbench:
    def __init__(self, service, *, background_catalog=False):
        self.service = service
        self.db = service.db
        self.creating = threading.Lock()
        self.folder_dialog = threading.Lock()
        self.login_locks = {actor: threading.RLock() for actor in chat_index.ACTORS}
        self.login_attempts = {}
        self.login_sessions = LoginSessions(service.stop)
        self.gemini_check = None
        self.gemini_account_stamp = None
        saved = self.db.execute("SELECT mode FROM runner_connections WHERE runner='gemini'").fetchone()
        self.gemini_mode = saved[0] if saved else "gemini_cli"
        self.switching_gemini = False
        self.catalog_jobs = {}
        self.background_catalog = background_catalog
        if background_catalog:
            self.catalog = {actor: self._local_catalog(actor) for actor in chat_index.ACTORS}
        else:
            self.catalog = dict(runner_catalog.discover(self.gemini_mode == "account"))
            self._include_saved_claude_aliases(self.catalog["claude"]["models"])
        self.quota_checked = time.monotonic() if self.gemini_mode == "account" else 0

    def _catalog_mode(self, actor):
        return self.gemini_mode if actor == "gemini" else "cli"

    def _local_catalog(self, actor):
        mode = self._catalog_mode(actor)
        _, info = runner_catalog.local_info(actor, account=mode == "account")
        row = self.db.execute("SELECT body FROM runner_catalog_cache WHERE runner=? AND mode=?", (actor, mode)).fetchone()
        if row and info["installed"]:
            try:
                saved = json.loads(row[0])
                if (isinstance(saved, dict) and saved.get("path") == info["path"]
                        and isinstance(saved.get("models"), dict)
                        and all(isinstance(v, dict) for v in saved["models"].values())):
                    for key in ("version", "models", "default_model", "model_source"):
                        if key in saved:
                            info[key] = saved[key]
            except (ValueError, TypeError):
                pass  # A broken cache must never prevent opening the workbench.
        return dict(info, catalog_stale=bool(info["models"]), catalog_pending=True)

    def default_account_id(self, runner):
        if runner == "gemini":
            return "google-quota" if self.gemini_mode == "account" else "gemini-cli"
        return runner

    def pick_folder(self, data):
        fields(data, ("purpose", "path"))
        purpose = data.get("purpose", "project")
        hint = data.get("path", "")
        titles = {"project":"选择项目文件夹", "parent":"选择新项目的父文件夹", "library":"选择资料库根文件夹",
                  "skill":"选择要导入的 Skill 文件夹"}
        if not isinstance(purpose, str) or purpose not in titles or not isinstance(hint, str):
            raise ApiError(400, "purpose 需为 project、parent、library 或 skill，path 需为路径字符串")
        initial = Path(hint)
        if not initial.is_absolute() or not initial.is_dir():
            initial = Path.home()
        if not self.folder_dialog.acquire(blocking=False):
            raise ApiError(409, "文件夹选择窗口已打开，请先完成当前选择。")
        try:
            chosen = choose_directory(titles[purpose], initial)
            return {"path": str(absolute_folder(chosen)) if chosen else None}
        except (OSError, ValueError) as exc:
            raise ApiError(503, "无法打开系统文件夹选择框，可直接输入绝对路径。") from exc
        finally:
            self.folder_dialog.release()

    def _include_saved_claude_aliases(self, models):
        # Claude can list just the 1M context option until its saved short alias is selected.
        missing = {m.removesuffix("[1m]") for m in models if m.endswith("[1m]")} - models.keys()
        if not missing:
            return
        with self.service.condition:
            if self.background_catalog and self.service.stop.is_set():
                return
            saved = {row[0] for row in self.db.execute(
                "SELECT model FROM agents WHERE runner='claude' UNION "
                "SELECT json_extract(overrides,'$.model') FROM project_members WHERE runner='claude' UNION "
                "SELECT json_extract(overrides,'$.model') FROM chat_settings WHERE runner='claude'")}
        for alias in sorted(saved & missing):
            _, verified = runner_catalog.scan_models("claude", selected=alias)
            if alias in verified:
                models[alias] = verified[alias]

    def _set_runner(self, actor, info, *, reuse=True):
        old = self.catalog[actor]
        info = dict(info, catalog_pending=False)
        if (reuse and info.get("installed") and info.get("path") == old.get("path")
                and not info["models"] and old["models"]
                and info["login"] in (*runner_catalog.READY_LOGINS, "unknown")):
            info.update(models=old["models"], default_model=old.get("default_model"),
                        model_source=old["model_source"], catalog_stale=True)
        mode = self._catalog_mode(actor)
        if self.background_catalog:
            if info["login"] in ("missing", "needs_login") or not reuse and not info["models"]:
                with self.service.tx() as db:
                    db.execute("DELETE FROM runner_catalog_cache WHERE runner=? AND mode=?", (actor, mode))
            elif info["models"] and not info.get("catalog_stale") and info["login"] in runner_catalog.READY_LOGINS:
                # No token, login decision, quota or raw CLI output belongs in this cache.
                data = {k: info[k] for k in ("path", "version", "models", "model_source", "default_model") if k in info}
                with self.service.tx() as db:
                    db.execute("INSERT INTO runner_catalog_cache VALUES(?,?,?) ON CONFLICT(runner,mode) "
                               "DO UPDATE SET body=excluded.body WHERE body!=excluded.body",
                               (actor, mode, json.dumps(data)))
        changed = any(old.get(k) != info.get(k) for k in ("model_source", "models", "default_model"))
        self.catalog[actor] = dict(info, model_revision=old.get("model_revision", 0) + int(changed))

    def _project(self, pid):
        if not isinstance(pid, str):
            raise ApiError(400, "project_id 需要项目 ID")
        row = self.db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ApiError(404, "项目不存在")
        if row["library_deleting"]:
            raise ApiError(409, "项目正在清理，请从侧栏继续删除")
        return row

    def _agent(self, aid):
        if not isinstance(aid, str):
            raise ApiError(400, "agent_id 需要成员 ID")
        row = self.db.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone()
        if not row:
            raise ApiError(404, "成员配置不存在")
        return row

    def project(self, pid):
        with self.service.condition:
            project = dict(self._project(pid))
            del project["writer_chat"]
            project["mcp_servers"] = json.loads(project["mcp_servers"])
            project.update(project_sync.instruction_details(Path(project["path"]), project["name"]))
            project["members"] = []
            for member in self.db.execute(
                "SELECT * FROM project_members WHERE project_id=? ORDER BY runner", (pid,)
            ):
                runner = member["runner"]
                info = self.catalog[runner]
                status, detail, trust = self.project_readiness(member)
                project["members"].append(
                    dict(
                        runner=runner,
                        status=status,
                        detail=detail,
                        trust=trust,
                        version=info["version"],
                        login=info["login"],
                        path=info["path"],
                        native_project_id=member["native_project_id"],
                        native_project_error=member["native_project_error"],
                        settings=self.settings(pid, runner),
                        overrides=self._canonical(runner, json.loads(member["overrides"])),
                    )
                )
            return project

    def project_readiness(self, member):
        runner = member["runner"]
        account_mode = runner == "gemini" and self.gemini_mode == "account"
        trust = None if account_mode else member["trust"]
        status, detail = member["status"], member["detail"]
        if member["prepared"]:
            status, detail = project_sync.readiness(self.catalog[runner], trust)
            access = self._login_fields(runner)
            if access["cli_status"] == "blocked":
                status, detail = "blocked", access["cli_detail"]
            if account_mode and member["native_project_error"]:
                status, detail = "failed", member["native_project_error"]
        return status, detail, trust

    def chat_native_issues(self, room):
        project_members = {row["runner"]: row for row in self.db.execute(
            "SELECT * FROM project_members WHERE project_id=?", (room["project_id"],)
        )}
        issues = {}
        for member in self.db.execute("SELECT * FROM chat_participants WHERE room_id=? AND removed=0", (room["id"],)):
            try:
                _, src = self.service.framework.effective(self.db, room, member, {})
            except (ApiError, OSError, ValueError):
                continue  # An invalid model or source is reported by dispatch, not as a login failure.
            runner = src["runner"]
            local = src.get("local_catalog", {})
            if src["kind"] in ("acp", "custom_cli") and src.get("adapter") != "pi":
                from backend.agents import installations, workbuddy_auth
                status = local.get("dispatch_status") or local.get("login_status")
                if src["kind"] == "acp" and installations.is_workbuddy(src.get("command") or []):
                    status, _ = workbuddy_auth.present(local)
                detail = {"session_rejected": "WorkBuddy 会话授权未通过，请到账号中心验证会话",
                          "temporarily_unavailable": "WorkBuddy 账号检查暂不可用",
                          "needs_login": "客户端要求登录"}.get(status)
                aid = src["agent_id"]
                if detail and aid not in self.service.framework.sources.local_logins:
                    issues[member["id"]] = dict(runner=runner, agent_id=aid, client_name=self._agent(aid)["name"],
                                                status=status, detail=detail)
                continue
            if src["kind"] not in ("cli", "local_profile") or src.get("borrow_runner"):
                continue
            account = src.get("account", {})
            account_id = None
            if account and account["mode"] != "default":
                if account["status"] == "logged_in":
                    continue
                account_id = account["id"]
                status = account["status"]
                detail = account["detail"] or f"请在 Agent 中心检查账号「{account['label']}」"
            elif runner in project_members:
                status, detail, _ = self.project_readiness(project_members[runner])
            else:
                continue
            if status != "ready":
                issues[member["id"]] = dict(runner=runner, account_id=account_id, status=status, detail=detail)
        return issues

    def _check_writers(self, pid, *, allow_busy=False):
        busy = self.db.execute(
            "SELECT 1 FROM runs JOIN rooms ON rooms.id=runs.room_id WHERE project_id=? "
            "AND runs.role IN ('backend','review','frontend','single','worktree','direct_review') "
            "AND (runs.exit_guard IS NOT NULL OR runs.status IN ('queued','running','stopping'))",
            (pid,),
        ).fetchone() is not None
        if busy and not allow_busy:
            raise ApiError(409, "项目正在开发或审查，请等本轮结束后再同步。")
        return busy

    def _sync(self, row, actors):
        work = Path(row["path"])
        for actor in actors:
            previous = self.db.execute(
                "SELECT applied_servers FROM project_members WHERE project_id=? AND runner=?",
                (row["id"], actor),
            ).fetchone()[0]
            result = project_sync.sync_member(
                work, actor, json.loads(row["mcp_servers"]), self.catalog[actor], json.loads(previous)
            )
            self.db.execute(
                "UPDATE project_members SET status=?,detail=?,trust=?,prepared=?,applied_servers=? "
                "WHERE project_id=? AND runner=?",
                (*result, row["mcp_servers"] if result[3] else previous, row["id"], actor),
            )
        if row["git_pending"]:
            try:
                project_sync.initial_commit(work)
            except ValueError as exc:
                self.db.execute("UPDATE projects SET git_error=? WHERE id=?", (str(exc), row["id"]))
            else:
                self.db.execute(
                    "UPDATE projects SET git_pending=0,git_error=NULL WHERE id=?", (row["id"],)
                )

    def edit_project(self, pid, data):
        fields(data, ("name", "instructions", "instructions_revision", "mcp_servers"))
        if "instructions_revision" in data and (
            "instructions" not in data or not isinstance(data["instructions_revision"], str)
        ):
            raise ApiError(400, "请同时提供公约正文和读取时的版本")
        if "instructions" in data and (
            not isinstance(data["instructions"], str) or len(data["instructions"]) > 32000
        ):
            raise ApiError(400, "instructions 需要 32000 字以内的文本")
        with self.service.tx() as db:
            project = self._project(pid)
            name = project_name(data["name"]) if "name" in data else project["name"]
            servers = (
                json.dumps(project_sync.check_servers(data["mcp_servers"]))
                if "mcp_servers" in data
                else project["mcp_servers"]
            )
            if "instructions" in data or "mcp_servers" in data:
                self._check_writers(pid)
                work = Path(project["path"])
                if not work.is_dir():
                    raise ApiError(409, "项目工作目录缺失")
                if "instructions" in data:
                    if "instructions_revision" in data:
                        current = project_sync.instruction_details(work, project["name"])
                        if current["instructions_revision"] != data["instructions_revision"]:
                            raise ApiError(409, "AGENTS.md 已变化或无法读取，请重新打开公约核对后再保存。")
                    project_sync.write_text(
                        project_sync.local_file(work, "AGENTS.md"), data["instructions"]
                    )
                else:
                    project_sync.shared_instructions(work, name, None)
            db.execute("UPDATE projects SET name=?, mcp_servers=? WHERE id=?", (name, servers, pid))
            # Versioned edits only change AGENTS.md. Preserve the sync behaviour
            # for older API clients and for explicit MCP changes.
            if "mcp_servers" in data or ("instructions" in data and "instructions_revision" not in data):
                self._sync(self._project(pid), chat_index.ACTORS)
            return self.project(pid)

    def start_catalog_refresh(self, actor=None, *, quota_only=False):
        """One probe per client. A slow client never delays a faster client's result."""
        with self.service.condition:
            jobs = []
            for runner in (actor,) if actor else chat_index.ACTORS:
                if self.service.stop.is_set() or self.login_attempts.get(runner) in ACTIVE_LOGINS:
                    continue
                job = self.catalog_jobs.get(runner)
                if job is None:
                    current = self.catalog[runner]
                    current["catalog_pending"] = True
                    job = threading.Thread(target=self._catalog_worker, name="catalog-" + runner,
                                           args=(runner, current, quota_only), daemon=True)
                    self.catalog_jobs[runner] = job
                    job.start()
                jobs.append(job)
            return jobs

    def _catalog_worker(self, actor, before, quota_only):
        try:
            if quota_only:
                login, access, detail = antigravity.quota()
                with self.service.condition:
                    if self.service.stop.is_set() or self.catalog[actor] is not before:
                        return
                    self.quota_checked = time.monotonic()
                    if access == "unknown" and (before["cli_status"] == "blocked" or before["login"] == "needs_login"):
                        return
                    info = dict(before, login=login, cli_status=access, cli_detail=detail, installed=login != "missing")
                    if login in ("needs_login", "missing"):
                        info.update(models={}, default_model=None)
                    self._set_runner(actor, info)
            else:
                self._refresh_catalog(actor, expected=before)
        except Exception:
            # Keep the last usable directory. A failed client must not abort startup.
            with self.service.condition:
                if self.catalog[actor] is before:
                    before["catalog_stale"] = True
                    before["catalog_error"] = "客户端检查失败，可手动刷新。"
        finally:
            with self.service.condition:
                self.catalog_jobs.pop(actor, None)
                self.catalog[actor]["catalog_pending"] = False
                self.service.condition.notify_all()

    def refresh_catalog(self, actor=None):
        if not self.background_catalog:
            return self._refresh_catalog(actor)
        for job in self.start_catalog_refresh(actor):
            job.join()

    def _refresh_catalog(self, actor, *, expected=None):
        with self.service.condition:
            if expected is not None and self.catalog[actor] is not expected:
                return
            before = self.catalog.copy()
            mode = self.gemini_mode
        if actor:
            update = {actor: antigravity.inspect() if actor == "gemini" and mode == "account" else runner_catalog.inspect_runner(actor)}
        else:
            update = runner_catalog.discover(mode == "account")
        if "claude" in update:
            self._include_saved_claude_aliases(update["claude"]["models"])
        with self.service.condition:
            if self.background_catalog and self.service.stop.is_set():
                return
            for runner, info in update.items():
                if runner == "gemini" and mode != self.gemini_mode:
                    continue
                # A sign-in can finish while version and model discovery is still running.
                current = self.catalog[runner]
                if current is not before[runner] or self.login_attempts.get(runner) in ACTIVE_LOGINS:
                    continue
                elif current["login"] not in runner_catalog.READY_LOGINS and info["login"] in runner_catalog.READY_LOGINS:
                    if self.login_attempts.get(runner) not in ACTIVE_LOGINS:
                        self.login_attempts.pop(runner, None)
                if runner == "gemini" and mode == "account":
                    self.quota_checked = time.monotonic()
                    if info["cli_status"] == "unknown" and (current["cli_status"] == "blocked" or current["login"] == "needs_login"):
                        continue
                self._set_runner(runner, info)

    def native_project_id(self, pid):
        return self.db.execute(
            "SELECT native_project_id FROM project_members WHERE project_id=? AND runner='gemini'", (pid,)
        ).fetchone()[0]

    def _uses_quota_project(self, pid):
        if self.gemini_mode == "account":
            return self.catalog["gemini"]["installed"]
        members = self.db.execute(
            "SELECT m.* FROM chat_participants m JOIN rooms r ON r.id=m.room_id JOIN agents a ON a.id=m.agent_id "
            "WHERE r.project_id=? AND r.library_deleting=0 AND a.runner='gemini' AND m.removed=0", (pid,)
        )
        for member in members:
            room = self.service.find(self.db, member["room_id"])
            try:
                _, source = self.service.framework.effective(self.db, room, member, {})
            except (ApiError, ValueError, OSError):
                continue  # An unavailable seat reports its own error on dispatch.
            if source["connection"] == "account":
                return True
        return False

    def sync(self, pid, data, *, activate=False):
        fields(data, ("runner",))
        actor = data.get("runner")
        if actor is not None and actor not in chat_index.ACTORS:
            raise ApiError(400, "未知运行器")
        with self.service.condition:
            work = Path(self._project(pid)["path"])
            if self._check_writers(pid, allow_busy=activate):
                return self.project(pid)
        if not work.is_dir():
            raise ApiError(409, "项目工作目录缺失")
        if not activate:
            self.refresh_catalog(actor)
        with self.service.condition:
            quota = actor in (None, "gemini") and self._uses_quota_project(pid)
            preferred = self.native_project_id(pid) if quota else None
        native_error = None
        native_id = None
        if quota:
            try:
                existed = antigravity._project_for_folder(work, preferred)
                # Opening the sidebar must never start the interactive --new-project command.
                native_id = existed if activate else antigravity.ensure_project(work, preferred)
            except (OSError, ValueError) as exc:
                native_error = str(exc)
        with self.service.tx():
            row = self._project(pid)
            if self._check_writers(pid, allow_busy=activate):
                return self.project(pid)
            if not work.is_dir():
                raise ApiError(409, "项目工作目录缺失")
            project_sync.shared_instructions(work, row["name"], None)
            self._sync(row, (actor,) if actor else chat_index.ACTORS)
            if quota:
                if native_id and not existed:
                    self.db.execute("UPDATE projects SET agy_owned=? WHERE id=?", (native_id, pid))
                if native_id:
                    from backend.agents.native_history import client_home
                    self.service.library.track_project(self.db, pid, "antigravity", client_home("antigravity").resolve())
                self.db.execute(
                    "UPDATE project_members SET native_project_id=coalesce(?,native_project_id),native_project_error=? "
                    "WHERE project_id=? AND runner='gemini'", (native_id, native_error, pid)
                )
            return self.project(pid)

    def create_project(self, data, *, legacy=False, open_existing=False):
        fields(data, ("name", "path", "instructions", "mcp_servers") if open_existing else
               ("name", "path", "parent_path", "instructions", "git_url", "mcp_servers"))
        pid, rid = uuid.uuid4().hex, uuid.uuid4().hex
        directory = absolute_folder(data["path"]) if "path" in data else None
        parent = absolute_folder(data["parent_path"]) if "parent_path" in data else None
        if parent and (directory or not parent.is_dir()):
            raise ApiError(400, "请选择已存在的父文件夹，path 和 parent_path 只能传一个")
        if open_existing and (not directory or not directory.is_dir()):
            raise ApiError(404, "请选择已存在的项目文件夹")
        name = project_name(data["name"]) if data.get("name") is not None else (
            directory.name if open_existing and directory.name else f"项目-{pid[:8]}"
        )
        instructions, url = data.get("instructions"), data.get("git_url")
        if instructions is not None and (not isinstance(instructions, str) or len(instructions) > 32000):
            raise ApiError(400, "instructions 需要 32000 字以内的文本")
        if url is not None:
            if not isinstance(url, str):
                raise ApiError(400, "git_url 需要仓库地址")
            address = urlsplit(url)
            if not (Path(url).is_absolute() and Path(url).is_dir()) and not (
                address.scheme in ("https", "ssh") and address.hostname and not address.password
            ):
                raise ApiError(400, "git_url 需要 HTTPS、SSH 地址或本机仓库绝对路径")
        servers = project_sync.check_servers(data.get("mcp_servers", {}))
        data_root = self.service.root
        work = directory or (parent or data_root / WORKSPACES / (rid if legacy else pid)) / name
        if directory or parent:
            home = resolved_folder(Path.home())
            gemini = resolved_folder(runner_catalog.gemini_home())
            config_dirs = (
                gemini,
                resolved_folder(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
                resolved_folder(os.environ.get("CODEX_HOME") or home / ".codex"),
            )
            if (
                work in (Path(work.anchor), home, gemini.parent)
                or any(work.is_relative_to(d) for d in config_dirs)
            ):
                raise ApiError(400, "请选择具体的项目文件夹，不能使用磁盘根目录、用户主目录或 CLI 全局配置目录。")
            if data_root.is_relative_to(work) and work != data_root.parent:
                raise ApiError(400, "所选目录覆盖了工作台服务数据，请选择具体的项目文件夹。")
        with self.creating:
            exists = work.exists()
            with self.service.condition:
                row = self.db.execute("SELECT id FROM projects WHERE path=?", (str(work),)).fetchone()
                aliases = self.db.execute("SELECT id,path FROM projects").fetchall() if exists and not row else ()
            # Older databases may store aliases or a different drive spelling.
            # Keep filesystem lookups on slow volumes outside the dispatch lock.
            existing = row[0] if row else next((key for key, stored in aliases if same_folder(work, stored)), None)
            if (directory or parent) and work.is_relative_to(data_root):
                if not (existing and work.is_relative_to(data_root / WORKSPACES)):
                    raise ApiError(400, "该文件夹位于工作台服务数据目录中，请选择项目文件夹。")
            if existing:
                if open_existing:
                    return dict(self.sync(existing, {}, activate=True), created=False)
                raise ApiError(409, "此目录已经属于一个项目，可选择已有文件夹打开。")
            if parent and (exists or work.is_symlink()):
                raise ApiError(409, "父文件夹下已有同名项目，请选择已有文件夹或更改名称。")
            if exists and not work.is_dir():
                raise ApiError(400, "项目位置必须是目录")
            fresh = not exists or not any(work.iterdir())
            if url and not fresh:
                raise ApiError(409, "克隆目标需要一个空目录")
            if not legacy and not self.background_catalog:
                self.refresh_catalog()
            if not open_existing:
                try:
                    work.mkdir(exist_ok=parent is None, parents=True)
                except FileExistsError as exc:
                    raise ApiError(409, "目标文件夹已存在，请选择已有文件夹。") from exc
            if url:
                project_sync.git(work, "clone", "--", url, ".")
            try:
                project_sync.shared_instructions(work, name, instructions)
            except (OSError, ValueError) as exc:
                raise ApiError(409, f"{work} 的共享说明准备失败：{exc}") from exc
            with self.service.tx() as db:
                insert_project(db, pid, name, work, servers)
                if fresh and not url:
                    db.execute("UPDATE projects SET git_pending=1 WHERE id=?", (pid,))
                if legacy:
                    self._insert_chat(pid, rid, data.get("name") or "新题目", name)
            # The index survives a failed setup so opening the same folder can retry it.
            project = self.sync(pid, {}, activate=True)
            if legacy:
                return {"id": rid}
            return dict(project, created=True) if open_existing else project

    def _insert_chat(self, pid, rid, title, legacy_dir=None, seats=None):
        self.db.execute(
            "INSERT INTO rooms(id,title,project_dir,project_id) VALUES(?,?,?,?)",
            (rid, title, legacy_dir, pid),
        )
        self.db.execute("INSERT INTO workflow_sessions(room_id) VALUES(?)", (rid,))
        if seats is None:
            seats = [(a, a, a, a != "gpt") for a in chat_index.ACTORS]
        chat_index.initial(self.db, rid, (seat[0] for seat in seats))
        self.db.executemany(
            "INSERT INTO chat_participants(room_id,id,agent_id,display_tag,in_discussion) VALUES(?,?,?,?,?)",
            [(rid, *seat) for seat in seats],
        )

    def _selected_seats(self, ids):
        if (not isinstance(ids, list) or not ids or not all(isinstance(a, str) for a in ids)
                or len(set(ids)) != len(ids)):
            raise ApiError(400, "请选择至少一个已注册 Agent，成员不能重复")
        used = {"system", "user", *chat_index.ACTORS}
        seats = []
        for aid in ids:
            agent = self._agent(aid)
            tag = aid if aid in chat_index.ACTORS else agent["name"]
            key = re.sub(r"[^\w.-]+", "-", tag.lower()).strip("-.")[:50] or "agent"
            base, suffix = key, 1
            while key in used and aid not in chat_index.ACTORS:
                suffix += 1
                key = f"{base}-{suffix}"
            used.add(key)
            seats.append((key, aid, tag, True))
        return seats

    def chat_defaults(self):
        from backend.framework import DEFAULT, POLICY

        row = self.db.execute("SELECT body FROM new_chat_default WHERE id=1").fetchone()
        if row:
            saved = json.loads(row[0])
            participants = saved["participants"]

            def missing(table, ids):
                wanted = set(ids) - {None}
                if not wanted:
                    return []
                return sorted(wanted.difference(r[0] for r in self.db.execute(f"SELECT id FROM {table}")))

            return dict(saved, custom=True,
                        missing_agent_ids=missing("agents", (p["agent_id"] for p in participants)),
                        missing_account_ids=missing("auth_accounts", (p["overrides"].get("account_id") for p in participants)),
                        missing_provider_ids=missing("providers", (p["overrides"].get("provider_id") for p in participants)))
        order = ["gemini", "gpt"]
        members = [dict(id=a, agent_id=a, display_tag=a, in_discussion=True, overrides={}, role_in_chat="") for a in order]
        cfg = dict(DEFAULT, **POLICY, order=order, assignments=dict(synthesis="gemini", backend="gpt", review="gemini", frontend="gemini"))
        return dict(participants=members, discussion=cfg, auto_dev=True, custom=False,
                    missing_agent_ids=[], missing_account_ids=[], missing_provider_ids=[])

    def save_chat_defaults(self, rid):
        from backend.framework import config, seats

        room = self.service.find(self.db, rid)
        participants = []
        for seat in seats(self.db, rid):
            aid = seat["agent_id"]
            options = {}
            if aid in chat_index.ACTORS:
                inherited = self.settings(room["project_id"], aid, rid)
                aid = inherited["agent_id"]
                options.update({k: inherited[k] for k in ("model", "effort") if inherited["sources"][k] != "agent"})
            row = self.db.execute("SELECT overrides FROM agent_project_settings WHERE project_id=? AND agent_id=?",
                                  (room["project_id"], aid)).fetchone()
            if row:
                options.update(json.loads(row[0]))
            options.update(json.loads(seat["overrides"]))
            participants.append(dict(id=seat["id"], agent_id=aid, display_tag=seat["display_tag"],
                                     in_discussion=bool(seat["in_discussion"]), role_in_chat=seat["role_in_chat"],
                                     overrides={k: v for k, v in options.items() if k in PORTABLE_SEAT_OPTIONS}))
        cfg = config(room)
        cfg.pop("skill_injections")
        body = dict(participants=participants, discussion=cfg, auto_dev=bool(room["auto_dev"]),
                    liaison_id=room["liaison_id"])
        self.db.execute("INSERT INTO new_chat_default(id,body) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                        (json.dumps(body),))

    def group_chats(self, pid, data=None):
        with self.service.condition if data is None else self.service.tx():
            if data is None:
                if not self.db.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
                    raise ApiError(404, "项目不存在")
                rows = self.db.execute(
                    "SELECT id,title,phase,folder_id,library_deleting FROM rooms WHERE project_id=? ORDER BY rowid", (pid,)
                )
                return {"chats": [dict(r) for r in rows], "folders": self.service.library.folders(pid)}
            self._project(pid)
            fields(data, ("title", "participants", "discussion", "agent_ids"))
            title = label(data.get("title", "新题目"), "群聊")
            rid = uuid.uuid4().hex
            settings = data.get("discussion", {})
            if not isinstance(settings, dict):
                raise ApiError(400, "discussion 需要配置对象")
            supplied = settings.get("assignments", {})
            if not isinstance(supplied, dict):
                raise ApiError(400, "分工需要对象")
            seats = None
            defaults = None
            if "agent_ids" in data:
                if "participants" in data:
                    raise ApiError(400, "agent_ids 与 participants 只能使用一种")
                seats = self._selected_seats(data["agent_ids"])
                order = [s[0] for s in seats]
                first = order[0]
                backend = "gpt" if "gpt" in order else first
                review = "claude" if "claude" in order else next((seat for seat in order if seat != backend), backend)
                owners = dict(synthesis="gemini" if "gemini" in order else first, backend=backend,
                              review=review, frontend=review)
                settings = {"order": order, **settings, "assignments": {**owners, **supplied}}
            elif "participants" not in data:
                defaults = self.chat_defaults()
                for key, kind in (("missing_agent_ids", "Agent"), ("missing_account_ids", "账号"), ("missing_provider_ids", "提供方")):
                    if defaults[key]:
                        raise ApiError(409, f"新群默认配置中的{kind}已删除：" + "、".join(defaults[key])
                                       + "。请重新选择成员、恢复内置默认或从其他群保存默认配置。")
                seats = [(p["id"], p["agent_id"], p["display_tag"], p["in_discussion"]) for p in defaults["participants"]]
                cfg = defaults["discussion"]
                settings = {**cfg, **settings, "assignments": {**cfg["assignments"], **supplied}}
            self._insert_chat(pid, rid, title, seats=seats)
            if defaults and defaults["custom"]:
                self.db.execute("UPDATE rooms SET auto_dev=?,liaison_id=? WHERE id=?",
                                (defaults["auto_dev"], defaults.get("liaison_id"), rid))
                self.db.executemany("UPDATE chat_participants SET overrides=?,role_in_chat=? WHERE room_id=? AND id=?",
                                    [(json.dumps(p["overrides"]), p["role_in_chat"], rid, p["id"]) for p in defaults["participants"]])
            if "participants" in data:
                if not isinstance(data["participants"], list):
                    raise ApiError(400, "participants 需要席位列表")
                for m in data["participants"]:
                    if not isinstance(m, dict):
                        raise ApiError(400, "席位需要配置对象")
                    existing = m.get("id") in chat_index.ACTORS
                    self.service.framework.seat(
                        self.db, self.service.find(self.db, rid), "PATCH" if existing else "POST", m.get("id"), m
                    )
            if settings or "discussion" in data:
                self.service.framework.settings(self.db, self.service.find(self.db, rid), settings)
        return {"id": rid, "project_id": pid, "title": title}

    def _canonical(self, runner, values):
        values = dict(values)
        model = values.get("model")
        if runner not in self.catalog:
            return values
        if isinstance(model, str):
            models = self.catalog[runner]["models"]
            if runner == "gemini" and self.gemini_mode == "account":
                base, level = antigravity.selection(model, values.get("effort", "auto"), models)
                if base != model:
                    values.update(model=base, effort=level)
            elif runner == "gpt" and values.get("effort") == "max":
                # Earlier releases displayed Codex xhigh as max when it was the highest tier.
                if "xhigh" in models.get(model, {}) and "max" not in models[model]:
                    values["effort"] = "xhigh"
        return values

    def member_settings(self, pid, runner, rid=None):
        layers = self.db.execute(
            "SELECT p.overrides,c.overrides FROM project_members p LEFT JOIN chat_settings c "
            "ON c.runner=p.runner AND c.room_id=? WHERE p.project_id=? AND p.runner=?", (rid, pid, runner)
        ).fetchone()
        project = self._canonical(runner, json.loads(layers[0]))
        chat = self._canonical(runner, json.loads(layers[1])) if layers[1] else {}
        profile = self._canonical(runner, self._agent(chat.get("agent_id", project.get("agent_id", runner))))
        result = {"agent_id": profile["id"], "role_prompt": profile["role_prompt"]}
        result["sources"] = {}
        for field in ("model", "effort"):
            result[field] = chat.get(field, project.get(field, profile[field]))
            result["sources"][field] = (
                "chat" if field in chat else "project" if field in project else "agent"
            )
        return self._canonical(runner, result), chat if rid else project

    def settings(self, pid, runner, rid=None):
        return self.member_settings(pid, runner, rid)[0]

    def validate_settings(self, runner, config):
        model, effort = config["model"], config["effort"]
        if model is not None and (not isinstance(model, str) or len(model) > 150
                or not re.fullmatch(r"[\w][\w./:-]*(?:\[[\w.-]+\])?", model, re.ASCII)):
            raise ApiError(400, "模型 ID 无效")
        choices = self.catalog[runner]["models"].get(model, {})
        if effort != "auto" and (not isinstance(effort, str) or effort not in choices):
            raise ApiError(400, f"{model or 'CLI 默认模型'} 未声明支持此强度，请选择可用档位。")
        return choices.get(effort)

    def turn_settings(self, room, runner, binding):
        project = self._project(room["project_id"])
        member = self.db.execute(
            "SELECT prepared,detail FROM project_members WHERE project_id=? AND runner=?",
            (project["id"], runner),
        ).fetchone()
        if member["prepared"] == 0:
            raise ApiError(409, "项目成员配置同步失败：" + member["detail"])
        config = self.settings(project["id"], runner, room["id"])
        seat = self.db.execute("SELECT * FROM chat_participants WHERE room_id=? AND id=? AND removed=0",
                               (room["id"], runner)).fetchone()
        if seat:
            from backend.agents import native_modes
            opts, src = self.service.framework.effective(self.db, room, seat, {})
            cli = dict(src, runner=runner, connection="account" if binding["native_client"] == "antigravity" else "cli")
            if permission := native_modes.effective(self.db, room, seat["id"], cli):
                config["native_permissions"] = permission
            config["ask_user"] = opts.get("ask_user", True)
        config["mcp_servers"] = json.loads(project["mcp_servers"])
        if binding["native_client"] == "antigravity":
            config["connection_mode"] = "account"
            config["native_project_id"] = self.native_project_id(project["id"])
        if binding["native_client"] == "antigravity" or binding["legacy_dir"]:
            instructions = project_sync.local_file(Path(project["path"]), "AGENTS.md")
            if instructions.is_file():
                config["role_prompt"] += "\n项目共享说明\n" + instructions.read_text("utf-8-sig")
        return config

    def prepare_turn_model(self, runner, config, cwd):
        # Authorize first so even a login completed outside the workbench updates the catalog.
        with self.service.condition:
            if config.get("connection_mode") == "account":
                info = self.catalog[runner]
                try:
                    config["model"], config["native_effort"] = antigravity.turn_selection(
                        config["model"], config["effort"], info["models"], info.get("default_model"))
                except ValueError as exc:
                    raise ApiError(409, str(exc)) from exc
                return
            selection = self._canonical(runner, dict(model=config["model"], effort=config["effort"]))
            model = config["model"] = selection["model"]
            effort = config["native_effort"] = self.validate_settings(runner, selection)
            if runner == "gemini" and effort:
                if not cwd.is_dir():
                    raise ApiError(409, "Gemini 会话目录已不存在，请在本群聊选择新的成员绑定。")
                project_sync.prepare(cwd, runner, {}, {model: {selection["effort"]: effort}}, {})

    def validate_overrides(self, runner, pid=None):
        projects = self.db.execute("SELECT project_id FROM project_members WHERE runner=?", (runner,))
        for row in projects:
            if pid and row[0] != pid:
                continue
            self.validate_settings(runner, self.settings(row[0], runner))
            for chat in self.db.execute(
                "SELECT id FROM rooms JOIN chat_settings ON room_id=id "
                "WHERE project_id=? AND runner=?",
                (row[0], runner),
            ):
                self.validate_settings(runner, self.settings(row[0], runner, chat[0]))

    def member(self, kind, key, runner, patch=None):
        if runner not in chat_index.ACTORS:
            raise ApiError(404, "未知运行器")
        with self.service.condition if patch is None else self.service.tx():
            db = self.db
            rid = key if kind == "chats" else None
            pid = self.service.find(db, rid)["project_id"] if rid else self._project(key)["id"]
            table, column = ("chat_settings", "room_id") if rid else ("project_members", "project_id")
            if patch is not None:
                row = db.execute(
                    f"SELECT overrides FROM {table} WHERE {column}=? AND runner=?", (key, runner)
                ).fetchone()
                overrides = self._canonical(runner, json.loads(row[0])) if row else {}
                fields(patch, ("agent_id", "model", "effort"))
                for field, value in patch.items():
                    if value is None:
                        overrides.pop(field, None)
                    else:
                        if field == "agent_id" and self._agent(value)["runner"] != runner:
                            raise ApiError(400, "成员配置必须使用同一个运行器")
                        overrides[field] = value
                db.execute(
                    f"INSERT INTO {table}({column},runner,overrides) VALUES(?,?,?) "
                    f"ON CONFLICT({column},runner) DO UPDATE SET overrides=excluded.overrides",
                    (key, runner, json.dumps(overrides)),
                )
                if not rid:
                    self.validate_overrides(runner, pid)
            resolved, overrides = self.member_settings(pid, runner, rid)
            if patch is not None:
                requested = patch.get("effort")
                self.validate_settings(runner, dict(resolved, effort=requested) if requested not in (None, "auto") else resolved)
            member = {"runner": runner, "overrides": overrides, "settings": resolved}
            if rid:
                seats = self.service.framework.seat_rows(db, rid, runner)
                if not seats:
                    raise ApiError(404, "本群没有该席位")
                active = db.execute(
                    "SELECT * FROM chats WHERE room_id=? AND actor=? AND active=1", (rid, runner)
                ).fetchone()
                active = chat_index.binding(active, self.gemini_mode == "account") if active else None
                member.update(self.binding_status(active, seats[0]["status"]))
            return member

    @staticmethod
    def binding_status(active, status):
        return dict(binding_id=active["id"] if active else None,
                    native_session_id=active["native"] if active else None,
                    native_client=active["native_client"] if active else None,
                    status=status if status != "completed" else "idle")

    def save_agent(self, data, aid=None):
        fields(
            data,
            (
                ("name", "model", "effort", "role_prompt")
                if aid
                else ("name", "runner", "model", "effort", "role_prompt")
            ),
        )
        with self.service.tx() as db:
            if aid:
                stored = self._agent(aid)
                agent = self._canonical(stored["runner"], stored)
            else:
                agent = dict(
                    id=uuid.uuid4().hex,
                    core=0,
                    name=None,
                    runner=None,
                    model=None,
                    effort="auto",
                    role_prompt="",
                )
            agent.update(data)
            agent["name"] = label(agent["name"], "成员")
            if agent["runner"] not in chat_index.ACTORS:
                raise ApiError(400, "runner 需要 gemini、claude 或 gpt")
            agent = self._canonical(agent["runner"], agent)
            if not isinstance(agent["role_prompt"], str) or len(agent["role_prompt"]) > 16000:
                raise ApiError(400, "全局角色卡需要 16000 字以内的文本")
            requested = data.get("effort")
            self.validate_settings(agent["runner"], dict(agent, effort=requested) if requested not in (None, "auto") else agent)
            if db.execute(
                "SELECT 1 FROM agents WHERE name=? AND id!=?", (agent["name"], agent["id"])
            ).fetchone():
                raise ApiError(409, "成员名称已存在")
            db.execute(
                "INSERT INTO agents(id,core,name,runner,model,effort,role_prompt) "
                "VALUES(:id,:core,:name,:runner,:model,:effort,:role_prompt) ON CONFLICT(id) DO UPDATE SET "
                "name=excluded.name,model=excluded.model,effort=excluded.effort,role_prompt=excluded.role_prompt",
                agent,
            )
            self.validate_overrides(agent["runner"])
            return agent

    def agents(self):
        with self.service.condition:
            agents = []
            for row in self.db.execute("SELECT * FROM agents ORDER BY rowid"):
                agent = dict(self._canonical(row["runner"], row), source_config=json.loads(row["source_config"] or "{}"))
                agent.update(self.service.framework.sources.identity(agent))
                agents.append(agent)
            return {
                "agents": agents,
                "runners": [
                    {**{k: v for k, v in info.items() if k != "models"}, **self._login_fields(actor)}
                    for actor, info in self.catalog.items()
                ],
            }

    def _login_fields(self, actor):
        attempt = self.login_attempts.get(actor)
        access, detail = "unchecked", None
        if actor == "gemini" and self.gemini_mode == "account":
            access, detail = self.catalog[actor]["cli_status"], self.catalog[actor]["cli_detail"]
        elif actor == "gemini" and self.gemini_check is not None:
            access, detail = self.gemini_check.result() if self.gemini_check.done() else ("checking", None)
        api_key_configured = False
        if actor == "gemini" and self.catalog[actor]["login"] == "configured":
            try:
                api_key_configured = drivers.gemini_auth_method() == "gemini-api-key"
            except (OSError, ValueError, AttributeError):
                pass
        pending = attempt in ACTIVE_LOGINS
        client = "antigravity" if actor == "gemini" and self.gemini_mode == "account" else actor
        return dict(client_id=client, client_name=runner_catalog.CLIENT_NAMES[client],
                    **self.login_sessions.fields(("account", self.default_account_id(actor))),
                    login_account_id=self.default_account_id(actor),
                    login_pending=pending, reauth_pending=attempt == "reauthorizing",
                    login_error=None if pending else attempt, cli_status=access, cli_detail=detail,
                    api_key_configured=api_key_configured,
                    model_revision=self.catalog[actor].get("model_revision", 0),
                    **({"connection_mode": self.gemini_mode} if actor == "gemini" else {}))

    def _check_gemini(self, *, refresh=False):
        # Call under the service condition. Callers waiting on the same probe share its result.
        if self.gemini_check is None or (refresh and self.gemini_check.done()):
            future = self.gemini_check = Future()

            def probe():
                try:
                    future.set_result(runner_catalog.gemini_access())
                except Exception:
                    future.set_result(("unknown", "暂未确认 Code Assist 可用性，可重新检查。"))
            threading.Thread(target=probe, daemon=True).start()
        return self.gemini_check

    def _login_catalog(self, actor, status, *, refresh):
        if status not in runner_catalog.READY_LOGINS:
            return {"models": {}, "default_model": None}
        if not refresh and self.catalog[actor]["login"] == status:
            return {}
        if actor == "gemini" and self.gemini_mode == "account":
            models, default = antigravity.model_catalog()
            return {"models": models, "default_model": default}
        source, models = runner_catalog.scan_models(actor)
        if actor == "claude":
            self._include_saved_claude_aliases(models)
        return {"models": models, "model_source": source}

    def _record_login(self, actor, status, catalog):
        info = dict(self.catalog[actor], login=status, installed=status != "missing", **catalog)
        if catalog.get("models") or status in ("needs_login", "missing"):
            info.pop("catalog_stale", None)
            info.pop("catalog_error", None)
        self._set_runner(actor, info, reuse=self.login_attempts.get(actor) != "reauthorizing")
        if actor == "gemini" and self.gemini_mode != "account":
            stamp = runner_catalog.gemini_account_stamp() if status == "logged_in" else None
            if status != "logged_in" or stamp != self.gemini_account_stamp:
                self.gemini_check = None
            self.gemini_account_stamp = stamp

    def _login_status(self, actor, refresh=False, completed_login=None):
        if actor != "gemini" or self.gemini_mode != "account":
            status = runner_catalog.login_status(actor)
            if actor == "gemini" and self.gemini_mode == "api_key" and status != "missing":
                try:
                    return "configured" if status == "configured" and drivers.gemini_auth_method() == "gemini-api-key" else "needs_login"
                except (OSError, ValueError, AttributeError):
                    return "unknown"
            return status
        ttl = 2 if self.login_attempts.get(actor) in ACTIVE_LOGINS else 30
        if not refresh and time.monotonic() - self.quota_checked < ttl:
            return self.catalog[actor]["login"]
        status, access, detail = antigravity.quota()
        if status == "unknown" and completed_login and completed_login.confirmed():
            status = "logged_in"
        with self.service.condition:
            self.quota_checked = time.monotonic()
            current = self.catalog[actor]
            if access == "unknown" and (current["cli_status"] == "blocked"
                                        or current["login"] == "needs_login" and not completed_login):
                return current["login"]
            self.catalog[actor] = dict(current, cli_status=access, cli_detail=detail)
        return status

    def _finish_login(self, actor, was_ready, interactive, method_id):
        error = None
        account_id = self.default_account_id(actor)
        try:
            runner_catalog.run_login(actor, account=account_id == "google-quota",
                                     interaction=interactive, method_id=method_id)
        except Exception as exc:
            error = runner_catalog.login_failure(exc)
        finally:
            self.login_sessions.finish(("account", account_id), interactive)
        with self.login_locks[actor]:
            if self.service.stop.is_set():
                return
            status = self._login_status(actor, refresh=True, completed_login=interactive if not error else None)
            if status == "unknown" and not error:
                error = "授权流程已结束，账号状态暂时无法确认，请稍后刷新模型。"
            catalog = self._login_catalog(actor, status, refresh=was_ready and not error)
            with self.service.condition:
                if self.service.stop.is_set():
                    return
                self._record_login(actor, status, catalog)
                if status in runner_catalog.READY_LOGINS:
                    self.login_attempts[actor] = error + "原账号仍可用。" if error and was_ready else None
                    if actor == "gemini" and self.gemini_mode != "account" and status == "logged_in":
                        self._check_gemini()
                else:
                    self.login_attempts[actor] = error or "登录流程已结束，尚未检测到认证，请重新登录。"

    def _login_snapshot(self, actor):
        current = self.catalog[actor]
        return dict(runner=actor, login=current["login"], installed=current["installed"],
                    catalog_pending=bool(current.get("catalog_pending")), **self._login_fields(actor))

    def login(self, actor, *, start=False, check_cli=False, account_id=None, for_turn=False, method_id=None):
        with self.login_locks[actor]:
            if account_id is not None and account_id != self.default_account_id(actor):
                return None
            with self.service.condition:
                if (actor == "gemini" and self.gemini_mode == "account"
                        and self.login_attempts.get(actor) in ACTIVE_LOGINS):
                    return self._login_snapshot(actor)
                if not start and self.catalog[actor].get("catalog_pending"):
                    # Reading the hub is immediate. An explicit check or a turn shares
                    # only its own client's probe, never the slowest client's.
                    if check_cli or for_turn:
                        self.service.condition.wait_for(lambda: not self.catalog[actor].get("catalog_pending")
                                                       or self.service.stop.is_set())
                        if (actor == "gemini" and self.gemini_mode != "account"
                                and self.catalog[actor]["login"] == "logged_in"):
                            self._check_gemini()
                    return self._login_snapshot(actor)
                previous = self.catalog[actor]["login"]
            status = self._login_status(actor, refresh=check_cli)
            catalog = self._login_catalog(actor, status, refresh=check_cli)
            with self.service.condition:
                installed = status != "missing"
                self._record_login(actor, status, catalog)
                if start and not installed:
                    raise ApiError(409, "未安装此 CLI，请先安装后重新扫描。")
                if start and actor == "gemini" and self.gemini_mode == "api_key":
                    raise ApiError(409, "请在 Agent 中心配置 Gemini API Key。")
                if start and self.login_attempts.get(actor) not in ACTIVE_LOGINS:
                    was_ready = status in runner_catalog.READY_LOGINS
                    self.login_attempts[actor] = "reauthorizing" if was_ready else "pending"
                    if actor == "gemini":
                        self.gemini_check = None
                    client = self._login_fields(actor)["client_name"]
                    interactive = self.login_sessions.begin(("account", self.default_account_id(actor)), client)
                    threading.Thread(target=self._finish_login, args=(actor, was_ready, interactive, method_id),
                                     daemon=True).start()
                elif (previous != status and status in runner_catalog.READY_LOGINS
                      and self.login_attempts.get(actor) not in ACTIVE_LOGINS):
                    self.login_attempts.pop(actor, None)
                if not start and actor == "gemini" and self.gemini_mode != "account" and status == "logged_in":
                    self._check_gemini(refresh=check_cli)
                return dict(runner=actor, login=status, installed=installed, **self._login_fields(actor))

    def turn_login(self, actor):
        with self.service.condition:
            if actor == "gemini" and self.gemini_mode == "account":
                current = self.catalog[actor]
                if (current["installed"] and not self.switching_gemini
                        and time.monotonic() - self.quota_checked >= 30):
                    self.start_catalog_refresh(actor, quota_only=bool(current["models"]) and not current.get("catalog_stale"))
                return self._login_snapshot(actor)
        info = self.login(actor, for_turn=True)
        if info["cli_status"] == "checking" and not info["reauth_pending"]:
            with self.service.condition:
                check = self.gemini_check
            if check is not None:
                check.result()
            return self.login(actor)
        return info

    def gemini_can_resume(self):
        current = self.catalog["gemini"]
        info = self._login_fields("gemini")
        if self.gemini_mode == "account":
            return antigravity.can_dispatch(current["login"], info["cli_status"], current["installed"], info["login_pending"])
        return not info["reauth_pending"] and (current["login"] == "configured" or
                                               current["login"] == "logged_in" and info["cli_status"] == "ready")

    @contextmanager
    def _change_gemini(self):
        with self.login_locks["gemini"]:
            sources = self.service.framework.sources
            with sources.login_lock:
                if sources.logins.keys() & {"google-quota", "gemini-cli"}:
                    raise ApiError(409, "Antigravity 或 Gemini CLI 正在登录，请完成授权后切换。")
            with self.service.condition:
                if self.login_attempts.get("gemini") in ACTIVE_LOGINS:
                    raise ApiError(409, "请先结束正在进行的 Gemini 授权。")
                if self.db.execute("SELECT 1 FROM runs WHERE actor='gemini' AND status IN ('queued','running','stopping') LIMIT 1").fetchone():
                    raise ApiError(409, "Gemini 正在执行，请等本轮结束后切换。")
                self.switching_gemini = True
            try:
                yield
            finally:
                with self.service.condition:
                    self.switching_gemini = False
                    self.service.condition.notify_all()

    def _save_connection(self, mode, info):
        with self.service.tx() as db:
            db.execute("INSERT OR REPLACE INTO runner_connections(runner,mode) VALUES('gemini',?)", (mode,))
            if (self.gemini_mode == "account") != (mode == "account"):
                old = self.service.framework.sources.one("auth_accounts", self.default_account_id("gemini"))
                db.execute("UPDATE auth_accounts SET status=?,detail=?,models=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                           (old["status"], old["detail"], json.dumps(old["models"]), old["id"]))
            same_mode = self.gemini_mode == mode
            self.gemini_mode = mode
            self.service.framework.sources.ensure_account_agents()
            self._set_runner("gemini", info, reuse=same_mode)
            self.gemini_check = None
            self.quota_checked = time.monotonic()
            self.login_attempts.pop("gemini", None)
            return {**{k: v for k, v in info.items() if k != "models"}, **self._login_fields("gemini")}

    def select_gemini(self, data):
        if data.keys() != {"mode"} or data["mode"] not in ("account", "api_key", "gemini_cli"):
            raise ApiError(400, "请选择 account、api_key 或 gemini_cli。")
        mode = data["mode"]
        with self._change_gemini():
            info = antigravity.inspect() if mode == "account" else runner_catalog.inspect_runner("gemini")
            if not info["installed"]:
                raise ApiError(409, "请先安装 Google Antigravity CLI（agy）。" if mode == "account" else "请先安装 Gemini CLI。")
            if mode == "api_key" and (info["login"] != "configured" or drivers.gemini_auth_method() != "gemini-api-key"):
                raise ApiError(409, "尚未配置 Gemini API Key，请先验证并保存。")
            return self._save_connection(mode, info)

    def configure_gemini_key(self, data):
        if data.keys() != {"api_key"}:
            raise ApiError(400, "请仅提交 api_key 字段。")
        with self._change_gemini():
            try:
                runner_catalog.configure_gemini_api_key(data.get("api_key"))
            except RuntimeError as exc:
                raise ApiError(502, str(exc)) from None
            info = runner_catalog.inspect_runner("gemini")
            return self._save_connection("api_key", dict(info, login="configured", installed=True))

    def models(self, aid):
        with self.service.condition:
            info = self.catalog[self._agent(aid)["runner"]]
            ready = info["login"] in runner_catalog.READY_LOGINS
            cached = bool(info.get("catalog_stale"))
            return {
                "source": info["model_source"],
                "revision": info.get("model_revision", 0),
                "status": ("ready" if info["models"] and not cached else "unavailable") if ready else (
                    "unknown" if info["login"] == "unknown" else "needs_login"),
                "catalog_stale": cached,
                "catalog_pending": bool(info.get("catalog_pending")),
                "manual_efforts": ["auto"],
                "models": runner_catalog.model_options(info["models"]) if ready or cached else [],
            }

    def set_attention(self, rid, data):
        fields(data, ("key", "ignored"))
        if not isinstance(data.get("key"), str) or not data["key"] or type(data.get("ignored")) is not bool:
            raise ApiError(400, "请指定当前提醒和是否忽略")
        with self.service.tx() as db:
            self.service.find(db, rid)
            chat = self.sidebar(room_id=rid)["chats"][0]
            if data["key"] != chat.get("attention_key"):
                raise ApiError(409, "待处理事项已变化，请查看最新提醒")
            if data["ignored"]:
                db.execute("INSERT OR REPLACE INTO ignored_attention VALUES(?,?)", (rid, data["key"]))
            else:
                db.execute("DELETE FROM ignored_attention WHERE room_id=?", (rid,))
            return dict(ignored=data["ignored"])

    def sidebar(self, *, room_id=None):
        """List all projects and chats without loading project files or resolving Agent settings."""
        with self.service.condition:
            projects = [dict(r) for r in self.db.execute(
                "SELECT id,name,path,folder_id,library_deleting FROM projects ORDER BY rowid")]
            folders = [dict(r) for r in self.db.execute(
                "SELECT id,name,project_id FROM sidebar_folders ORDER BY name,id")]
            pending = self.service.framework.native_approvals
            approvals = dict(self.db.execute(
                "SELECT room_id,max(id) FROM events WHERE id IN (SELECT value FROM json_each(?)) "
                "AND visibility!='private' GROUP BY room_id",
                (json.dumps(list(pending)),))) if pending else {}
            chats = []
            for row in self.db.execute(f"""
                SELECT c.id,c.title,c.phase,c.project_id,c.folder_id,c.library_deleting,
                  w.status AS workflow_status,w.current_entry_id,i.stop_key,
                  (SELECT max(id) FROM events WHERE room_id=c.id AND {ATTENTION_EVENT}) AS stop_event,
                  (SELECT max(id) FROM completion_reports f WHERE f.room_id=c.id) AS completion_id,
                  EXISTS(SELECT 1 FROM runs r WHERE r.room_id=c.id AND r.visibility!='private'
                         AND r.status IN ('queued','running','stopping')) AS busy,
                  EXISTS(SELECT 1 FROM runs r WHERE r.room_id=c.id AND r.visibility!='private'
                         AND r.status='waiting_user') AS waiting,
                  {workflow_status.FIELDS},NULL AS node_name
                FROM rooms c LEFT JOIN workflow_runs w ON w.room_id=c.id
                  AND w.status IN ('running','waiting_human','stopping')
                LEFT JOIN ignored_attention i ON i.room_id=c.id
                {workflow_status.JOINS} {"WHERE c.id=?" if room_id else ""} ORDER BY c.rowid
            """, (room_id,) if room_id else ()):
                chat = {k:row[k] for k in ("id", "title", "phase", "project_id", "folder_id", "library_deleting",
                                           "workflow_status", "completion_id")}
                attention = {"awaiting_approval": "待拍板", "paused": "已暂停",
                             "merge_conflict": "待合并", "ready": "待开发"}.get(row["phase"])
                reason = workflow_status.describe(row) if row["workflow_status"] == "waiting_human" else None
                if reason:
                    attention = reason["label"]
                if row["waiting"]:
                    attention = "待回答"
                if row["id"] in approvals:
                    attention = "待授权"
                chat["attention"] = "待清理" if row["library_deleting"] else attention
                if attention and not row["library_deleting"]:
                    stop = [row["id"], attention, row["phase"], row["current_entry_id"], row["task_id"],
                            row["stop_event"], row["waiting"], approvals.get(row["id"])]
                    key = hashlib.sha256(json.dumps(stop).encode()).hexdigest()
                    chat["attention_key"] = key
                    if row["stop_key"] == key:
                        chat["ignored_attention"], chat["attention"] = attention, None
                if reason and chat["attention"] == reason["label"]:
                    chat["attention_severity"] = reason["severity"]
                chat["busy"] = bool(row["busy"] or row["workflow_status"] in ("running", "stopping"))
                chats.append(chat)
            return dict(projects=projects, folders=folders, chats=chats)

    def chat(self, room, after=None):
        from backend.coordination import liaison
        from backend.framework import proposals

        rid = room["id"]
        snap = self.service.room_snapshot(room, after)
        for turn in snap["runs"]:
            turn["binding_id"] = turn.pop("chat_id")
            turn["chat_id"] = rid
        participants, profiles = self.service.framework.participant_views(self.db, room)
        contact = liaison(room, participants)
        snap["room"]["liaison"] = contact
        snap["room"]["liaison_edit"] = bool(contact and room["liaison_edit_seat"] == contact)
        active = {row["actor"]: row for row in snap["chats"] if row["active"]}
        members = []
        for seat in participants:
            runner = seat["id"]
            if runner == seat["agent_id"] and runner in profiles:
                settings, overrides = profiles[runner]
                members.append(dict(runner=runner, overrides=overrides, settings=settings,
                                    **self.binding_status(active.get(runner), seat["status"])))
        return dict(
            chat=snap["room"],
            native_issues=self.chat_native_issues(snap["room"]) if not after and not any(
                e["kind"] not in ("delta", "reasoning_delta") for e in snap["events"]
            ) else {},
            members=members,
            participants=participants,
            proposals=proposals(self.db, rid),
            bindings=snap["chats"],
            events=snap["events"],
            runs=snap["runs"],
            attachment_deliveries=snap["attachment_deliveries"],
        )

    def route(self, method, path, data, *, after=None):
        parts = path.strip("/").split("/")
        if parts[:1] != ["api"]:
            return None
        managed = self.service.library.route(method, parts[1:], data)
        if managed:
            return managed
        match method, parts[1:]:
            case "GET", ["sidebar"]:
                return 200, self.sidebar()
            case "GET", ["coding-convention"]:
                return 200, dict(instructions=project_sync.coding_convention())
            case "POST", ["chats", rid, "attention"]:
                return 200, self.set_attention(rid, data)
            case ("GET" | "POST" | "DELETE"), ["chat-defaults"]:
                with self.service.condition if method == "GET" else self.service.tx():
                    if method == "POST":
                        fields(data, ("chat_id",))
                        if not isinstance(data.get("chat_id"), str):
                            raise ApiError(400, "请选择要保存配置的群聊")
                        self.save_chat_defaults(data["chat_id"])
                    elif method == "DELETE":
                        self.db.execute("DELETE FROM new_chat_default WHERE id=1")
                    return 200, self.chat_defaults()
            case "POST", ["project-folders"]:
                return 200, browse_folders(data)
            case "POST", ["project-folders", "pick"]:
                return 200, self.pick_folder(data)
            case "GET", ["projects"]:
                with self.service.condition:
                    return 200, {
                        "projects": [
                            dict(r) for r in self.db.execute("SELECT id,name,path,folder_id,library_deleting FROM projects ORDER BY rowid")
                        ],
                        "folders": self.service.library.folders(),
                    }
            case "POST", ["projects"]:
                return 201, self.create_project(data)
            case "POST", ["projects", "open"]:
                project = self.create_project(data, open_existing=True)
                return (201 if project["created"] else 200), project
            case "POST", ["projects", pid, "activate"]:
                fields(data, ())
                return 200, self.sync(pid, {}, activate=True)
            case "GET", ["projects", pid]:
                return 200, self.project(pid)
            case "PATCH", ["projects", pid]:
                return 200, self.edit_project(pid, data)
            case "POST", ["projects", pid, "sync"]:
                return 200, self.sync(pid, data)
            case ("GET" | "POST"), ["projects", pid, "chats"]:
                return (201 if method == "POST" else 200), self.group_chats(
                    pid, data if method == "POST" else None
                )
            case "GET", ["chats", rid]:
                with self.service.condition:
                    return 200, self.chat(self.service.find(self.db, rid), after)
            case "POST", ["chats", rid, "messages"]:
                return 200, self.service.post(
                    rid, {"text": data.get("text"), "client_id": data.get("client_request_id")}
                )
            case ("GET" | "PATCH"), [("projects" | "chats") as kind, key, "members", runner]:
                return 200, self.member(kind, key, runner, data if method == "PATCH" else None)
            case "GET", ["agents"]:
                return 200, self.agents()
            case "POST", ["agents"]:
                return 201, self.save_agent(data)
            case "GET", ["agents", aid]:
                with self.service.condition:
                    agent = self.service.framework.sources.one("agents", aid)
                    return 200, self._canonical(agent["runner"], agent)
            case "POST", ["agents", "discover"]:
                fields(data, ("project_id",))
                with self.service.condition:
                    work = (
                        Path(self._project(data["project_id"])["path"]) if "project_id" in data else None
                    )
                self.refresh_catalog()
                return 200, dict(self.agents(), candidates=runner_catalog.local_profiles(work))
            case "PATCH", ["agents", aid]:
                return 200, self.save_agent(data, aid)
            case "GET", ["agents", aid, "models"]:
                with self.service.condition:
                    return 200, self.service.framework.sources.agent_catalog(aid)
            case "POST", ["agents", "gemini", "api-key"]:
                return 200, self.configure_gemini_key(data)
            case "POST", ["agents", "gemini", "connection"]:
                return 200, self.select_gemini(data)
            case ("GET" | "POST"), ["agents", aid, "login"]:
                fields(data, ("method_id",) if method == "POST" else ())
                return 200, self.service.framework.sources.agent_login(aid, start=method == "POST", method_id=data.get("method_id"))
            case "POST", ["agents", aid, "check"]:
                fields(data, ())
                return 200, self.service.framework.sources.agent_login(aid, check=True)
            case "GET", ["runs", run_id] if run_id.isascii() and run_id.isdigit():
                with self.service.condition:
                    row = self.db.execute("SELECT * FROM node_runs WHERE id=?", (run_id,)).fetchone()
                    if not row or row["visibility"] == "private":
                        raise ApiError(404, "运行不存在")
                    result = dict(row)
                    for key in ("effective_params", "token_usage", "supplement_ids", "injected_skill_ids"):
                        if result[key]:
                            result[key] = json.loads(result[key])
                    return 200, result
        return None
