"""Source registration, native account isolation and project-scoped local discovery."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from typing import NamedTuple

from backend.agents import antigravity, cli_paths, drivers, installations, model_providers as api, pi_provider, runner_catalog, workbuddy_auth
from backend.paths import resolved_folder
from backend.projects import chat_index
from backend.workbench import ApiError, fields, label

SCHEMA = """
CREATE TABLE IF NOT EXISTS providers(id TEXT PRIMARY KEY,name TEXT,protocol TEXT,base_url TEXT,secret_ref TEXT,
 headers TEXT DEFAULT '{}',extra_body TEXT DEFAULT '{}',enabled INTEGER DEFAULT 1,models TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS auth_accounts(id TEXT PRIMARY KEY,runner TEXT,label TEXT,mode TEXT,config_dir TEXT,status TEXT,
 detail TEXT,models TEXT DEFAULT '{}',updated_at TEXT);
CREATE TABLE IF NOT EXISTS project_native_permissions(
 project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,
 client TEXT,options TEXT NOT NULL,PRIMARY KEY(project_id,agent_id,client));
CREATE TABLE IF NOT EXISTS seat_native_permissions(
 room_id TEXT,seat_id TEXT,client TEXT,options TEXT NOT NULL,PRIMARY KEY(room_id,seat_id,client),
 FOREIGN KEY(room_id,seat_id) REFERENCES chat_participants(room_id,id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS acp_mode_catalog(agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE, modes TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model_aliases(agent_id TEXT REFERENCES agents(id),model TEXT,alias TEXT,PRIMARY KEY(agent_id,model));
"""
OPTIONS = (
    "model",
    "effort",
    "temperature",
    "top_p",
    "max_tokens",
    "thinking_budget",
    "timeout_sec",
    "stream",
    "api",
    "extra_headers",
    "extra_body",
    "permissions",
    "ask_user",
    "tools",
    "mcp",
    "account_id",
    "provider_id",
)
PERMISSIONS = ("native", "discuss_only", "read_only", "workspace_write", "workspace_terminal", "custom")


class PendingLogin(NamedTuple):
    cancel: threading.Event
    worker: threading.Thread
    dismissed: threading.Event
    reauthorizing: bool


def merged(*layers):
    result = {}
    for layer in layers:
        result.update({k: v for k, v in layer.items() if v is not None})
    return result


def profile_env(account):
    if not account.get("config_dir"):
        return {}
    home = account["config_dir"]
    name = {"gpt": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR", "gemini": "GEMINI_CLI_HOME"}[account["runner"]]
    env = {name: home}
    # A named account must use its own saved login, even if the parent has an API key.
    credentials = {
        "gpt": ("OPENAI_API_KEY", "CODEX_API_KEY"),
        "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"),
        "gemini": (
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_CLOUD_ACCESS_TOKEN",
            "GOOGLE_GENAI_USE_VERTEXAI",
            "AGY_ADC_AUTH",
        ),
    }
    env.update({k: None for k in credentials[account["runner"]]})
    return env


def discovered(work=None, directory=None):
    found = runner_catalog.local_profiles(work) if directory is None else []
    for item in found:
        if item["kind"] == "agent":
            item.update(read_profile(item))
        elif item["kind"] == "extension":
            try:
                ext = json.loads(Path(item["path"]).read_text("utf-8-sig"))
                item["extension"] = ext["name"]
                item["description"] = str(ext.get("description", ""))[:600]
            except (OSError, ValueError, KeyError):
                continue
        elif item["kind"] == "profile":
            try:
                doc = tomllib.loads(Path(item["path"]).read_text("utf-8-sig"))
                profile = doc["profiles"][item["name"]]
                item.update(
                    {
                        k: profile[v]
                        for k, v in (("model", "model"), ("effort", "model_reasoning_effort"))
                        if isinstance(profile.get(v), str)
                    }
                )
            except (OSError, KeyError, ValueError, TypeError):
                pass
    found.extend(installations.candidates(directory))
    search_path = None
    if directory is not None:
        search_path = os.pathsep.join(str(Path(directory) / sub) for sub in (".", "bin", "agent/bin"))

    def client(name):
        path = search_path
        if path and name in ("opencode", "pi", "kimi"):
            sub = ".pi/agent/bin" if name == "pi" else f".{name}/bin"
            path += os.pathsep + str(Path(directory) / sub)
        return cli_paths.which(name, path=path)

    for name in ("opencode", "aider", "qwen", "pi"):
        if path := client(name):
            found.append({"kind": "cli", "name": name, "runner": "custom_cli", "path": path})
    if path := client("kimi"):
        # Keep the POSIX symlink name. Kimi uses the "acp" subcommand, not "--acp".
        entry = Path(path)
        entry = entry.parent.resolve() / entry.name if os.name == "posix" else entry.resolve()
        found.append(dict(kind="acp", runner="acp", name="Kimi Code", path=str(entry),
                          status="unverified", runnable=False, detail="使用 kimi acp 接入。"))
    found.extend(installations.harness_candidates(directory, search_path or cli_paths.search_path()))
    for commands, title in ((("deepseek", "deepseek-tui"), "DeepSeek TUI"),
                            (("tutti-agent",), "Tutti Agent")):
        for name in commands:
            if path := client(name):
                found.append(dict(kind="installed_cli", runner="custom_cli", name=title, path=path,
                                  status="installed", runnable=False, detail="已找到命令行程序，工作台尚未适配其会话协议。"))
                break
    for item in found:
        identity = [item["kind"], item["path"], item["name"]]
        if item["kind"] == "acp":
            info = Path(item["path"]).stat()
            identity.extend((info.st_mtime_ns, info.st_size))
        item["candidate_id"] = hashlib.sha256(
            json.dumps(identity).encode()
        ).hexdigest()[:32]
    by_path = {Path(i["path"]): i for i in found if i["kind"] == "acp"}
    for item in found:
        if item["kind"] == "desktop":
            path = Path(item["path"]).resolve()
            bundled = installations.workbuddy_bundle(path if path.is_dir() else path.parent)
            if peer := by_path.get(bundled):
                item["detail"] = peer["detail"]
                if peer["status"] != "missing_runtime":
                    item["acp_candidate_id"] = peer["candidate_id"]
    return found


def read_profile(item):
    path = Path(item["path"])
    if path.resolve() != path.absolute() or path.stat().st_size > 256000:
        return {}
    text = path.read_text("utf-8-sig")
    match = re.match(r"^---\s*\n(.*?)\n---[ \t]*(?:\n|$)(.*)", text, re.S)
    meta = {}
    if match:
        last = None
        for line in match[1].splitlines():
            field = re.fullmatch(r"(name|description|model|tools):\s*(.*)", line)
            if field:
                last = field[1]
                val = field[2].strip("'\" ")
                if field[1] == "tools":
                    meta["tools"] = [s.strip(" '\"") for s in val.strip("[]").split(",") if s.strip()]
                elif field[1] == "name":
                    meta["display_name"] = val
                else:
                    meta[field[1]] = val
            elif last == "tools" and (entry := re.fullmatch(r"\s*-\s+(.+)", line)):
                meta["tools"].append(entry[1].strip(" '\""))
            elif line and not line.startswith(" "):
                last = None
        if meta.get("model") == "inherit":
            meta.pop("model")
        text = match[2]
    return dict(meta, role_prompt=text.strip()[:12000])


def native_sessions(work, accounts=()):
    """Read only project metadata, never return transcript contents or credential records."""
    result = {}
    work = resolved_folder(work)
    matches = {str(work): True}

    def in_project(cwd):
        if not isinstance(cwd, str) or not cwd:
            return False
        if cwd not in matches:
            try:
                matches[cwd] = resolved_folder(cwd) == work
            except (OSError, RuntimeError, ValueError):
                matches[cwd] = False
        return matches[cwd]

    homes = [
        ("claude", Path(os.getenv("CLAUDE_CONFIG_DIR", Path.home() / ".claude")), None),
        ("gpt", Path(os.getenv("CODEX_HOME", Path.home() / ".codex")), None),
        ("gemini", drivers.gemini_home(), None),
    ]
    homes.extend(
        (
            a["runner"],
            Path(a["config_dir"]) / ".gemini" if a["runner"] == "gemini" else Path(a["config_dir"]),
            a["id"],
        )
        for a in accounts
        if a["config_dir"]
    )

    def record(runner, sid, path, account, updated=None):
        if isinstance(sid, str) and re.fullmatch(r"[\da-fA-F-]{36}", sid):
            result[runner, sid, account] = dict(
                runner=runner, native=sid, account_id=account, updated_at=path.stat().st_mtime if updated is None else updated
            )

    for runner, home, account in homes:
        if runner == "claude":
            code = re.sub(r"[^A-Za-z0-9]", "-", str(work))
            for f in (home / "projects" / code).glob("*.jsonl"):
                # Different paths can produce the same Claude directory name.
                try:
                    with f.open(encoding="utf8") as stream:
                        for line in stream:
                            cwd = json.loads(line).get("cwd")
                            if cwd:
                                if in_project(cwd):
                                    record(runner, f.stem, f, account)
                                break
                except (OSError, ValueError, AttributeError):
                    continue
        elif runner == "gpt":
            for f in home.glob("state_*.sqlite"):
                try:
                    with closing(sqlite3.connect(f.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                        updated = f.stat().st_mtime
                        for sid, cwd in db.execute("SELECT id,cwd FROM threads"):
                            if in_project(cwd):
                                record(runner, sid, f, account, updated)
                except (OSError, ValueError, sqlite3.Error):
                    pass
            for f in (home / "sessions").glob("*/*/*/*.jsonl"):
                try:
                    with f.open(encoding="utf8") as stream:
                        packet = json.loads(stream.readline(200000))
                    meta = packet.get("payload", {})
                    if packet.get("type") == "session_meta" and isinstance(meta, dict) and in_project(meta.get("cwd")):
                        record(runner, meta.get("id"), f, account)
                except (OSError, ValueError, AttributeError):
                    continue
        else:
            digest = hashlib.sha256(str(work).encode()).hexdigest()
            for directory in (home / "tmp").glob("*"):
                origin = directory / ".project_root"
                if directory.name != digest and not (
                    origin.is_file() and in_project(origin.read_text("utf-8-sig").strip())
                ):
                    continue
                for f in (directory / "chats").glob("session-*.json*"):
                    try:
                        with f.open(encoding="utf-8-sig") as stream:
                            content = stream.read(4000)
                        sid = re.search(r'"sessionId"\s*:\s*"([\da-fA-F-]{36})"', content)
                        if sid:
                            record(runner, sid[1], f, account)
                    except OSError:
                        pass
    agy = Path.home() / ".gemini/antigravity-cli"
    index = agy / "conversation_summaries.db"
    if index.is_file():
        try:
            with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                sql = ("SELECT conversation_id FROM conversation_summaries WHERE json_valid(workspace_uris) "
                       "AND json_array_length(workspace_uris)=1 AND json_extract(workspace_uris,'$[0]')=?")
                for sid, in db.execute(sql + (" COLLATE NOCASE" if os.name == "nt" else ""), (work.as_uri(),)):
                    file = agy / "conversations" / f"{sid}.db"
                    if file.is_file():
                        record("antigravity", sid, file, None)
        except (OSError, sqlite3.Error):
            pass
    return sorted(result.values(), key=lambda x: -x["updated_at"])


class Sources:
    def __init__(self, service):
        self.s = service
        self.db = service.db
        self.logins = {}
        self.local_logins = {}
        self.local_login_urls = {}
        self.local_probes = set()
        self.workbuddy_checks = set()
        self.verified = {}
        self.login_lock = threading.RLock()

    def validate_options(self, d):
        fields(d, OPTIONS)
        for key, value in d.items():
            if value is None:
                continue
            if key == "model" and (
                not isinstance(value, str) or not api.MODEL.fullmatch(value) or len(value) > 160
            ):
                raise ApiError(400, "模型 ID 无效")
            if key == "effort" and (
                not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", value)
            ):
                raise ApiError(400, "推理档位无效")
            if key in ("temperature", "top_p") and (
                type(value) not in (int, float) or not 0 <= value <= (2 if key == "temperature" else 1)
            ):
                raise ApiError(400, "生成参数越界")
            if key in ("thinking_budget", "max_tokens", "timeout_sec") and (
                type(value) is not int
                or not int(key != "thinking_budget") <= value <= (3600 if key == "timeout_sec" else 2000000)
            ):
                raise ApiError(400, "预算或超时无效")
            if (
                key == "permissions"
                and value not in PERMISSIONS
                or key in ("stream", "ask_user")
                and type(value) is not bool
                or key == "api"
                and value not in ("chat", "responses")
            ):
                raise ApiError(400, "权限或请求模式无效")
            if key in ("tools", "mcp") and (
                not isinstance(value, list) or not all(isinstance(s, str) for s in value)
            ):
                raise ApiError(400, "工具需要名称列表")
            if key in ("extra_headers", "extra_body"):
                api.public_json(value, key == "extra_headers")
            if key in ("account_id", "provider_id"):
                self.one("auth_accounts" if key == "account_id" else "providers", value)

    def one(self, table, key):
        if not isinstance(key, str):
            raise ApiError(400, "需要有效的资源 ID")
        r = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
        if not r:
            raise ApiError(404, "找不到请求的配置")
        result = dict(r)
        for k in ("models", "headers", "extra_body", "source_config"):
            if k in result:
                result[k] = json.loads(result[k])
        if table == "auth_accounts":
            runner = result["runner"]
            wb = self.s.workbench
            active = wb.default_account_id(runner)
            target = active if result["mode"] == "default" else key
            client = "antigravity" if result["mode"] == "account" or target == "google-quota" else runner
            result.update(client_id=client, client_name=runner_catalog.CLIENT_NAMES[client], login_account_id=target)
            if key in (runner, "google-quota", "gemini-cli"):
                result["label"] = result["client_name"]
            if client == "antigravity":
                result["credential_scope"] = "system_shared"
            if target == active:
                info = wb.catalog[runner]
                login = wb._login_fields(runner)
                status = "logged_in" if info["login"] in runner_catalog.READY_LOGINS else info["login"]
                if login["cli_status"] == "blocked" and status == "logged_in":
                    status = "quota_exhausted" if client == "antigravity" else "blocked"
                result.update(models=info["models"], status="logging_in" if login["login_pending"] else status,
                              detail=login.get("login_error") or info.get("catalog_error") or login.get("cli_detail"),
                              catalog_pending=bool(info.get("catalog_pending")), catalog_stale=bool(info.get("catalog_stale")))
                if client == "antigravity":
                    result["dispatch_ready"] = antigravity.can_dispatch(info["login"], login["cli_status"],
                                                                         info["installed"], login["login_pending"])
            result["login_methods"] = runner_catalog.login_methods(client)
            result.update(wb.login_sessions.fields(("account", target)))
            if result["status"] not in ("logged_in", "quota_exhausted") and not result.get("catalog_stale"):
                result["models"] = {}
        return result

    def identity(self, agent):
        """Bind display names to clients without changing stored Agent or seat IDs."""
        src = agent["source_config"]
        cfg = merged(src, src.get("params", {}))
        runner = agent["runner"]
        if agent["source_kind"] == "custom_cli":
            adapter = src.get("adapter")
            title = {"pi":"Pi", "opencode":"OpenCode", "qwen":"Qwen Code", "aider":"Aider"}.get(adapter)
            if adapter == "dsh":
                title = installations.harness_name((src.get("command") or ["dsh"])[0])
            return dict(client_id=agent["id"], client_name=title or agent["name"], login_account_id=None)
        if agent["source_kind"] == "acp":
            return dict(client_id=agent["id"], client_name=agent["name"], login_account_id=None)
        if cfg.get("provider_id"):
            row = self.db.execute("SELECT name FROM providers WHERE id=?", (cfg["provider_id"],)).fetchone()
            return dict(client_id="api", client_name=row[0] if row else "API", login_account_id=None)
        if runner in chat_index.ACTORS:
            login_id = cfg.get("account_id")
            if not login_id or login_id == runner:
                login_id = self.s.workbench.default_account_id(runner)
            client = "antigravity" if login_id == "google-quota" else runner
            return dict(client_id=client, client_name=runner_catalog.CLIENT_NAMES[client], login_account_id=login_id)
        return dict(client_id=agent["source_kind"], client_name=agent["name"], login_account_id=None)

    def refresh_workbuddy_paths(self):
        """At startup retain registered seats when the desktop updater relocates its CLI."""
        for aid, raw in self.db.execute("SELECT id, source_config FROM agents WHERE source_kind='acp'").fetchall():
            source = json.loads(raw)
            if not (path := installations.updated_workbuddy_path(source)):
                continue
            source["command"][1] = source["discovered_from"] = path
            for key in ("verified_capabilities", "local_catalog", "acp_models"):
                source.pop(key, None)
            self.db.execute("UPDATE agents SET source_config=? WHERE id=?", (json.dumps(source), aid))

    def ensure_account_agents(self):
        """Give unrepresented native accounts an assignable Agent, never a new chat seat."""
        covered = set()
        names = set()
        for row in self.db.execute("SELECT * FROM agents"):
            names.add(row["name"])
            if row["source_kind"] == "cli":
                covered.add(self.identity(dict(row, source_config=json.loads(row["source_config"])))["login_account_id"])
        for row in self.db.execute("SELECT id,runner,label FROM auth_accounts WHERE id != 'gemini'").fetchall():
            if row["id"] in covered:
                continue
            title = runner_catalog.CLIENT_NAMES["antigravity" if row["id"] == "google-quota" else row["runner"]]
            if row["id"] not in (*chat_index.ACTORS, "google-quota", "gemini-cli"):
                title = (title + " · " + row["label"])[:74]
            name, index = title, 1
            while name in names:
                index += 1
                name = f"{title} {index}"
            self.save_agent(dict(name=name, runner=row["runner"], account_id=row["id"]))
            names.add(name)

    def agent_catalog(self, aid, overrides=None):
        a = self.one("agents", aid)
        src = a["source_config"]
        config = merged(src, src.get("params", {}), overrides or {})
        favorites = dict(self.db.execute("SELECT model,alias FROM model_aliases WHERE agent_id=?", (aid,)))
        result = dict(agent_id=aid, favorites=favorites, **self.identity(a))
        driver = installations.catalog_driver(a)
        desktop = driver == "acp" and installations.is_workbuddy(src.get("command") or [])
        if pid := config.get("provider_id"):
            p = self.one("providers", pid)
            if driver == "pi":
                result.update(source="pi", provider_id=pid, provider_name=p["name"], models=p["models"],
                              login_agent_id=aid, auth_methods=[], can_refresh_models=True, catalog_loaded=True,
                              login_status="configured" if p["enabled"] else "blocked",
                              login_url=None, login_error=None if p["enabled"] else "API 提供方已禁用")
            else:
                result.update(source="api", client_id="api", client_name=p["name"], login_account_id=None,
                              provider_id=pid, models=p["models"])
        elif a["runner"] in chat_index.ACTORS:
            account = self.one("auth_accounts", config.get("account_id") or a["runner"])
            if account["runner"] != a["runner"]:
                raise ApiError(400, "账号不属于该运行器")
            result.update({k: account[k] for k in ("client_id", "client_name", "login_account_id")})
            if not config.get("account_id"):
                result.update(self.s.workbench.models(aid))
                return dict(result, model_options=result["models"])
            available = account["status"] in ("logged_in", "quota_exhausted")
            result.update(source="account", models=account["models"], login_status=account["status"],
                          catalog_pending=account.get("catalog_pending", False), catalog_stale=account.get("catalog_stale", False),
                          status=("ready" if account["models"] else "unavailable") if available else account["status"])
        elif driver:
            cached = src.get("local_catalog", {})
            methods = cached.get("auth_methods", src.get("verified_capabilities", {}).get("auth_methods"))
            if driver in ("pi", "dsh"):
                methods = []
            elif driver == "opencode":
                methods = [dict(id="native", type="terminal", name="在 OpenCode 终端登录")]
            result.update(source=driver,
                          models=cached.get("models", src.get("acp_models", {})),
                          can_refresh_models=True, catalog_loaded="models" in cached,
                          auth_methods=methods, login_agent_id=aid, login_url=self.local_login_urls.get(aid),
                          login_status="logging_in" if aid in self.local_logins else cached.get("dispatch_status") or cached.get("login_status", "unknown"),
                          login_error=cached.get("login_error") or cached.get("dispatch_error"))
            result.update(self.s.workbench.login_sessions.fields(("agent", aid)))
            if desktop:
                status, result["workbuddy_auth"] = workbuddy_auth.present(cached)
                if aid not in self.local_logins:
                    result["login_status"] = status
                result["catalog_stale"] = (not result["models"] or set(result["models"]) <= installations.WORKBUDDY_TIERS
                                           or bool(cached.get("catalog_error")) or status not in ("logged_in", "not_required"))
                result["catalog_error"] = cached.get("catalog_error")
            if driver == "pi" and result["login_status"] in ("unknown","needs_login"):
                result["login_status"] = "select_api"
            if driver == "dsh" and result["login_status"] == "unknown":
                result["login_status"] = "external"
        elif a["source_kind"] == "custom_cli":
            result.update(source="manual", models={}, auth_methods=[], login_status="external", login_url=None)
        else:
            result.update(source="manual", models={})
        options = runner_catalog.model_options(result["models"])
        cached = {} if config.get("provider_id") else src.get("local_catalog", {})
        labels = cached.get("model_labels", {})
        names = Counter(labels.values()) if desktop else None
        for opt in options:
            if labels.get(opt["id"]) and labels[opt["id"]] != opt["id"]:
                opt["name"] = labels[opt["id"]]
            if desktop:
                label = labels.get(opt["id"]) or opt["id"]
                if opt["id"] in installations.WORKBUDDY_TIERS:
                    opt["name"] = "自动路由 · " + label
                elif names[label] > 1:
                    opt["name"] = f"{label} ({opt['id']})"
            if group := cached.get("model_providers", {}).get(opt["id"]):
                opt["provider"] = group
            elif driver in ("pi", "opencode", "dsh") and not config.get("provider_id") and "/" in opt["id"]:
                opt["provider"] = opt["id"].split("/", 1)[0]
        return dict(result, model_options=options)

    def providers(self, method, pid, data):
        if method == "GET" and not pid:
            return {"providers": [self.one("providers", r[0]) for r in self.db.execute("SELECT id FROM providers")]}
        p = (
            self.one("providers", pid)
            if pid
            else dict(id=uuid.uuid4().hex, headers={}, extra_body={}, enabled=True, secret_ref=None, models={})
        )
        if method == "GET":
            return p
        if method == "DELETE":
            if self.db.execute(
                "SELECT 1 FROM agents WHERE json_extract(source_config,'$.provider_id')=?", (pid,)
            ).fetchone():
                raise ApiError(409, "仍有成员绑定此提供方")
            self.db.execute("DELETE FROM providers WHERE id=?", (pid,))
            if p.get("secret_ref") == "keyring:" + pid:
                api.vault(pid, remove=True)
            return {"removed": True}
        fields(data, ("name", "protocol", "base_url", "secret_ref", "api_key", "headers", "extra_body", "enabled"))
        p.update({k: v for k, v in data.items() if k != "api_key"})
        label(p.get("name"), "提供方")
        if (
            p.get("protocol") not in api.PROTOCOLS
            or type(p["enabled"]) not in (bool, int)
            or p["enabled"] not in (0, 1)
        ):
            raise ApiError(400, "提供方协议或启用状态无效")
        p["base_url"] = api.check_url(p.get("base_url"))
        api.public_json(p["headers"], True)
        api.public_json(p["extra_body"])
        if p.get("secret_ref"):
            api.check_ref(p["secret_ref"])
        if "api_key" in data:
            key = data["api_key"]
            if not isinstance(key, str) or not 0 < len(key.strip()) <= 1200:
                raise ApiError(400, "无效的凭据")
            api.vault(p["id"], key.strip())
            p["secret_ref"] = "keyring:" + p["id"]
        self.db.execute(
            "INSERT INTO providers(id,name,protocol,base_url,secret_ref,headers,extra_body,enabled) "
            "VALUES(:id,:name,:protocol,:base_url,:secret_ref,:headers,:extra_body,:enabled) ON CONFLICT(id) DO UPDATE SET "
            "name=excluded.name,protocol=excluded.protocol,base_url=excluded.base_url,secret_ref=excluded.secret_ref,"
            "headers=excluded.headers,extra_body=excluded.extra_body,enabled=excluded.enabled,models='{}'",
            dict(p, headers=json.dumps(p["headers"]), extra_body=json.dumps(p["extra_body"])),
        )
        return self.one("providers", p["id"])

    def save_agent(self, data, aid=None):
        fields(
            data,
            (
                "name",
                "runner",
                "model",
                "effort",
                "role_prompt",
                "source_kind",
                "provider_id",
                "account_id",
                "borrow_runner",
                "params",
                "permissions",
                "tools",
                "command",
                "adapter",
                "tool_name",
                "discovered_from",
                "follow_source",
                "profile",
                "extension",
            ),
        )
        agent = (
            self.one("agents", aid)
            if aid
            else dict(
                id=uuid.uuid4().hex,
                source_kind="cli",
                source_config={},
                runner=None,
                model=None,
                effort="auto",
                role_prompt="",
                core=0,
            )
        )
        source = dict(agent["source_config"])
        if data.get("source_kind", agent["source_kind"]) != agent["source_kind"]:
            for key in ("command", "adapter", "account_id", "provider_id", "borrow_runner", "tool_name",
                        "profile", "extension", "discovered_from", "follow_source"):
                source.pop(key, None)
            source.pop("params", None)
        if (data.get("command", source.get("command")) != source.get("command")
                or data.get("source_kind", agent["source_kind"]) != agent["source_kind"]
                or data.get("runner", agent["runner"]) != agent["runner"]
                or data.get("adapter", source.get("adapter")) != source.get("adapter")):
            if aid in self.local_logins:
                raise ApiError(409, "原生客户端正在登录，请稍后更换来源")
            source.pop("verified_capabilities", None)
            source.pop("acp_models", None)
            source.pop("local_catalog", None)
        for k in ("name", "runner", "model", "effort", "role_prompt", "source_kind"):
            if k in data:
                agent[k] = data[k]
        previous_params = source.get("params", {})
        for k in set(data) - set(agent):
            if data[k] is None:
                source.pop(k, None)
            else:
                source[k] = data[k]
        if isinstance(data.get("params"), dict):
            source["params"] = {
                k: v
                for k, v in dict(previous_params, **data["params"]).items()
                if v is not None
            }
        kind = agent["source_kind"]
        label(agent.get("name"), "成员")
        if agent["core"] and (kind != "cli" or agent["runner"] != aid):
            raise ApiError(409, "内置账号运行器需使用派生成员切换来源")
        if not isinstance(agent["role_prompt"], str) or len(agent["role_prompt"]) > 16000:
            raise ApiError(400, "角色说明过长")
        if kind not in ("cli", "local_profile", "api", "custom_cli", "webhook", "mcp", "acp"):
            raise ApiError(400, "不支持的成员来源")
        opts = source.get("params", {})
        if not isinstance(opts, dict):
            raise ApiError(400, "params 需要对象")
        self.validate_options(
            merged(
                opts,
                {k: source.get(k) for k in ("provider_id", "account_id", "permissions", "tools")},
                {k: agent[k] for k in ("model", "effort")},
            )
        )
        if kind in ("api", "webhook") or source.get("borrow_runner") or kind == "mcp" and source.get("provider_id"):
            p = self.one("providers", source.get("provider_id"))
            if kind == "webhook" and p["protocol"] != "webhook":
                raise ApiError(400, "Webhook 成员需要 Webhook 提供方")
            agent["runner"] = source.get("borrow_runner") or kind
        if source.get("borrow_runner") and source["borrow_runner"] not in ("gpt", "claude"):
            raise ApiError(400, "借壳请选择 Codex 或 Claude")
        if kind in ("cli", "local_profile") and agent["runner"] not in chat_index.ACTORS:
            raise ApiError(400, "未知原生客户端")
        if kind in ("custom_cli", "acp") or kind == "mcp" and not source.get("provider_id"):
            if kind == "custom_cli" and source.get("adapter", "json") not in ("json","text","pi","opencode","qwen","aider","dsh"):
                raise ApiError(400, "请选择支持的本地命令协议")
            if pid := opts.get("provider_id") or source.get("provider_id"):
                if kind != "custom_cli" or source.get("adapter") != "pi":
                    raise ApiError(400, "当前客户端使用自己的模型来源，无法绑定工作台 API")
                pi_provider.validate(self.one("providers", pid), agent["model"], opts, require_model=False)
            cmd = source.get("command")
            if (
                not isinstance(cmd, list)
                or not cmd
                or not all(isinstance(x, str) and x and "\0" not in x for x in cmd)
            ):
                raise ApiError(400, "本地命令需要可执行文件和参数数组")
            agent["runner"] = kind
        if (
            source.get("account_id")
            and self.one("auth_accounts", source["account_id"])["runner"] != agent["runner"]
        ):
            raise ApiError(400, "账号运行器与成员不匹配")
        if (
            source.get("borrow_runner") == "claude"
            and p["protocol"] != "anthropic"
            or source.get("borrow_runner") == "gpt"
            and p["protocol"] != "openai_compatible"
        ):
            raise ApiError(400, "接入网关必须支持目标 CLI 的原生协议")
        if self.db.execute("SELECT 1 FROM agents WHERE name=? AND id!=?", (agent["name"], agent["id"])).fetchone():
            raise ApiError(409, "成员名称已存在")
        self.db.execute(
            "INSERT INTO agents(id,name,runner,model,effort,role_prompt,source_kind,source_config) "
            "VALUES(:id,:name,:runner,:model,:effort,:role_prompt,:source_kind,:source_config) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name,runner=excluded.runner,model=excluded.model,"
            "effort=excluded.effort,role_prompt=excluded.role_prompt,source_kind=excluded.source_kind,source_config=excluded.source_config",
            dict(agent, source_config=json.dumps(source)),
        )
        return self.one("agents", agent["id"])

    def account_action(self, aid, start, method_id=None):
        with self.s.condition:
            account = self.one("auth_accounts", aid)
            runner = account["runner"]
            if method_id is not None and (not start or not any(m["id"] == method_id for m in account["login_methods"])):
                raise ApiError(400, "此账号没有该登录方式")
        with self.s.workbench.login_locks[runner]:
            return self._account_action(aid, start, method_id)

    def _account_action(self, aid, start, method_id):
        with self.s.condition:
            account = self.one("auth_accounts", aid)
        if aid != account["login_account_id"]:
            return dict(self.account_action(account["login_account_id"], start, method_id), id=aid, mode=account["mode"])
        runner = account["runner"]
        info = self.s.workbench.login(runner, start=start, check_cli=not start, account_id=aid, method_id=method_id)
        if info is not None:
            with self.s.condition:
                return dict(self.one("auth_accounts", aid), native=info)

        def update(status, details="", models=None):
            with self.s.tx() as db:
                if self.s.stop.is_set():
                    return account
                db.execute(
                    "UPDATE auth_accounts SET status=?,detail=?,models=coalesce(?,models),updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (status, details, json.dumps(models) if models is not None else None, aid),
                )
                return self.one("auth_accounts", aid)

        env = {k: v for k, v in {**os.environ, **profile_env(account)}.items() if v is not None}
        sessions = self.s.workbench.login_sessions
        key = ("account", aid)

        def probe(completed_login=None):
            args = [sys.executable, "-X", "utf8", "-m", "backend.agents.agent_sources", runner, account["mode"], "check"]
            child = subprocess.run(
                args,
                env=env,
                cwd=drivers.ROOT,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf8",
                errors="replace",
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if child.returncode:
                return update("unknown", "原生账号检查未完成，请重试。", {})
            result = json.loads(child.stdout.strip().splitlines()[-1])
            if result["status"] == "unknown" and completed_login and completed_login.confirmed():
                result.update(status="logged_in", models=antigravity.model_catalog()[0])
            return update(result["status"], result.get("detail", ""), result.get("models", {}))

        if not start:
            with self.login_lock:
                if aid in self.logins:
                    return account
            return probe()

        def finish(interactive):
            try:
                try:
                    runner_catalog.run_login(runner, account=account["mode"] == "account", env=env,
                                             interaction=interactive, method_id=method_id)
                finally:
                    sessions.finish(key, interactive)
                if not self.s.stop.is_set():
                    probe(interactive)
            except Exception as exc:
                if not self.s.stop.is_set():
                    if account["status"] in ("logged_in", "quota_exhausted"):
                        update(account["status"], runner_catalog.login_failure(exc) + "已保留原账号信息，请刷新核对。")
                    else:
                        update("needs_login", runner_catalog.login_failure(exc))
            finally:
                with self.login_lock:
                    self.logins.pop(aid, None)

        with self.login_lock:
            if aid in self.logins:
                return account
            state = update("logging_in")
            interactive = sessions.begin(key, account["label"])
            state.update(sessions.fields(key))
            worker = threading.Thread(target=finish, args=(interactive,), daemon=True)
            self.logins[aid] = worker
            worker.start()
            return state

    def record_local_result(self, db, source, availability=None, error=None, *, workbuddy_account=None):
        if source["kind"] != "acp" and not (source["kind"] == "custom_cli" and source.get("adapter") in ("pi", "opencode", "dsh")):
            return
        status = {"authentication":"needs_login", "quota":"quota_exhausted"}.get(availability)
        if error and not status:
            return
        binding = (source["agent_id"], source["kind"], json.dumps(source["command"]))
        guard = " WHERE id=? AND source_kind=? AND json_extract(source_config,'$.command')=json(?)"
        if source["kind"] == "acp" and installations.is_workbuddy(source["command"]) and status != "quota_exhausted":
            now = time.time()
            changes = dict(session_status="rejected" if error else "verified", session_checked_at=now,
                           dispatch_status=status, dispatch_error=error, check_failed=False, login_error=None,
                           catalog_error=None)
            if workbuddy_account or not error:
                changes.update(login_status=workbuddy_account or "logged_in", checked_at=now)
            if workbuddy_account == "needs_login":
                # The preflight stopped before opening a session.
                changes.update(session_status=None, session_checked_at=None, dispatch_status=None, dispatch_error=None)
            db.execute("UPDATE agents SET source_config=json_patch(source_config,json(?))" + guard,
                       (json.dumps(dict(local_catalog=changes)), *binding))
            return
        if status:
            db.execute("UPDATE agents SET source_config=json_set(source_config,'$.local_catalog.dispatch_status',?,"
                       "'$.local_catalog.dispatch_error',?)" + guard, (status, error, *binding))
        else:
            db.execute("UPDATE agents SET source_config=json_remove(source_config,'$.local_catalog.dispatch_status',"
                       "'$.local_catalog.dispatch_error')" + guard +
                       " AND json_extract(source_config,'$.local_catalog.dispatch_status') IS NOT NULL", binding)

    def save_local_catalog(self, agent, changes):
        aid = agent["id"]
        with self.s.tx() as db:
            current = self.one("agents", aid)
            if (installations.catalog_driver(current) != installations.catalog_driver(agent) or
                    current["source_config"].get("provider_id") != agent["source_config"].get("provider_id") or
                    current["source_config"].get("command") != agent["source_config"]["command"]):
                raise ApiError(409, "Agent 接入已更改，请重新读取")
            catalog = dict(current["source_config"].get("local_catalog", {}))
            if current["source_kind"] == "acp" and installations.is_workbuddy(current["source_config"]["command"]):
                changes = dict(changes)
                if "login_status" in changes:
                    changes.update(checked_at=time.time())
                    changes.setdefault("check_failed", False)
                    if changes["login_status"] == "needs_login" and "session_status" not in changes:
                        changes.update(session_status="unknown", session_checked_at=None)
                    elif changes["login_status"] == "logged_in" and catalog.get("login_status") == "needs_login":
                        changes.setdefault("catalog_error", None)
                if changes.get("session_status") in ("verified", "rejected"):
                    changes.update(session_checked_at=time.time())
                    if catalog.get("dispatch_status") == "needs_login":
                        changes.update(dispatch_status=None, dispatch_error=None)
            elif changes.get("login_status") in ("logged_in", "configured") and catalog.get("dispatch_status") == "needs_login":
                changes = dict(changes, dispatch_status=None, dispatch_error=None)
            elif changes.get("login_status") == "available" and catalog.get("login_status") == "logged_in":
                changes = dict(changes, login_status="logged_in")
            catalog.update(changes)
            db.execute("UPDATE agents SET source_config=json_set(source_config,'$.local_catalog',json(?)) WHERE id=?",
                       (json.dumps(catalog), aid))
            return self.agent_catalog(aid)

    @contextmanager
    def local_probe(self, cancel=None):
        cancel = cancel or threading.Event()
        with self.s.condition:
            if self.s.stop.is_set():
                raise ApiError(409, "工作台正在关闭")
            self.local_probes.add(cancel)
        try:
            yield cancel
        finally:
            with self.s.condition:
                self.local_probes.discard(cancel)
                self.s.condition.notify_all()

    def check_workbuddy(self, agent):
        aid = agent["id"]
        command = agent["source_config"]["command"]
        key = tuple(command)
        with self.s.condition:
            if key in self.workbuddy_checks:
                self.s.condition.wait_for(lambda: key not in self.workbuddy_checks or self.s.stop.is_set())
                return self.agent_catalog(aid)
            if aid in self.local_logins:
                return self.agent_catalog(aid)
            started = time.time()
            self.workbuddy_checks.add(key)
        try:
            with self.local_probe() as signal:
                try:
                    changes = workbuddy_auth.probe(command, signal)
                    if changes["login_status"] == "unknown":
                        changes.pop("login_status")
                        changes["check_failed"] = True
                except (OSError, ApiError, ValueError, RuntimeError):
                    changes = dict(check_failed=True)
                if changes.get("check_failed"):
                    changes.update(login_error="WorkBuddy 账号检查暂不可用，已保留上次结果。")
                else:
                    changes.update(login_error=None)
                with self.s.condition:
                    if not self.s.stop.is_set():
                        # Several seats may share one desktop. Never give an old check priority over a later dispatch.
                        rows = self.db.execute("SELECT id FROM agents WHERE source_kind='acp' AND "
                                               "json_extract(source_config,'$.command')=json(?)", (json.dumps(command),)).fetchall()
                        for row in rows:
                            current = self.one("agents", row[0])
                            catalog = current["source_config"].get("local_catalog", {})
                            if (row[0] not in self.local_logins and (catalog.get("checked_at") or 0) <= started
                                    and (catalog.get("session_checked_at") or 0) <= started):
                                self.save_local_catalog(current, changes)
                    return self.agent_catalog(aid)
        finally:
            with self.s.condition:
                self.workbuddy_checks.discard(key)
                self.s.condition.notify_all()

    def maintain_workbuddy(self):
        # Schedule after startup; all native I/O happens outside the service lock.
        delays = {}
        due = {}
        while not self.s.stop.wait(10):
            with self.s.condition:
                agents = [self.one("agents", row[0]) for row in self.db.execute(
                    "SELECT id FROM agents WHERE source_kind='acp' AND json_extract(source_config,'$.discovered_from') IS NOT NULL")]
            for agent in agents:
                source = agent["source_config"]
                key = tuple(source.get("command", []))
                if self.s.stop.is_set():
                    return
                if time.monotonic() < due.get(key, 0):
                    continue
                try:
                    if not workbuddy_auth.managed(source):
                        continue
                    result = self.check_workbuddy(agent)
                    failed = result["workbuddy_auth"]["check_failed"]
                except (ApiError, OSError, ValueError):
                    failed = True
                delays[key] = min(300, 2 * delays.get(key, 15)) if failed else 15
                due[key] = time.monotonic() + (delays[key] if failed else 300)

    def refresh_local_catalog(self, agent, *, cancel=None):
        driver = installations.catalog_driver(agent)
        command = agent["source_config"].get("command")
        if not driver:
            raise ApiError(400, "此来源未提供本机模型目录")
        if driver == "pi" and (pid := agent["source_config"].get("provider_id")):
            self.route("POST", ["providers", pid, "test"], {})
            with self.s.condition:
                return self.agent_catalog(agent["id"])
        with self.s.condition:
            pending = self.local_logins.get(agent["id"])
        with self.local_probe(cancel) as signal:
            try:
                if driver == "acp":
                    method = agent["source_config"].get("local_catalog", {}).get("workbuddy_method")
                    kwargs = {"workbuddy_method": method} if method else {}
                    changes = installations.acp_catalog(agent["name"], command, cancel=signal, **kwargs)
                elif driver == "dsh":
                    from backend.agents import dsh
                    changes = dsh.catalog(command, signal)
                else:
                    if os.name == "posix" and command[0] == driver:
                        command = [cli_paths.which(driver) or command[0], *command[1:]]
                    changes = installations.cli_catalog(driver, command, agent.get("model"))
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ApiError(502, "客户端读取模型失败：" + str(exc)) from exc
            if changes.get("login_status") in ("configured", "logged_in", "not_required"):
                changes["login_error"] = None
            # A browser may have returned to the desktop client, leaving authenticate blocked.
            # Only independent, positive authentication evidence can retire that pending call.
            if pending and not pending.reauthorizing and cancel is None and changes.get("login_status") == "logged_in":
                if not installations.is_workbuddy(command) or changes.get("session_status") == "verified":
                    self.cancel_local_login(agent["id"], expected=pending)
            with self.s.condition:
                if cancel is not None and pending and pending.dismissed.is_set():
                    return self.agent_catalog(agent["id"])
                return self.save_local_catalog(agent, changes)

    def cancel_local_login(self, aid, expected=None):
        with self.s.condition:
            pending = self.local_logins.get(aid)
            if not pending or expected is not None and pending is not expected:
                return
            pending.dismissed.set()
            pending.cancel.set()
        pending.worker.join()

    def local_login(self, agent, *, start=False, check=False, method_id=None):
        aid = agent["id"]
        with self.s.condition:
            catalog = self.agent_catalog(aid)
        driver = installations.catalog_driver(agent)
        if driver in ("pi", "dsh"):
            if start:
                if driver == "dsh":
                    raise ApiError(409, "请在 DeepSeek Harness 配置提供方，然后刷新模型")
                raise ApiError(409, "请在 Pi 客户端配置模型，然后刷新模型")
            if check:
                catalog = self.refresh_local_catalog(agent)
            return dict(login=catalog["login_status"], login_pending=False, methods=[], login_url=None,
                        detail=catalog.get("login_error"))
        if (check and driver == "acp" and catalog["login_status"] != "logging_in"
                and installations.is_workbuddy(agent["source_config"]["command"])):
            catalog = self.check_workbuddy(agent)
        elif check:
            # An explicit return from browser login still needs a successful session handshake.
            catalog = self.refresh_local_catalog(agent)
        elif catalog["auth_methods"] is None:
            with self.local_probe() as signal:
                details = installations.acp_catalog(agent["name"], agent["source_config"]["command"], methods_only=True, cancel=signal)
                catalog = self.save_local_catalog(agent, details)
        methods = catalog["auth_methods"] or []
        status = catalog["login_status"]
        response = dict(login=status, login_pending=status == "logging_in", methods=methods,
                        login_url=catalog["login_url"], detail=catalog["login_error"] or catalog.get("catalog_error"))
        sessions = self.s.workbench.login_sessions
        key = ("agent", aid)
        response.update(sessions.fields(key))
        if not start or response["login_pending"]:
            return response
        if not method_id and len(methods) == 1:
            method_id = methods[0]["id"]
        selected = next((m for m in methods if m["id"] == method_id), None)
        if not selected:
            raise ApiError(400, "请选择客户端提供的登录方式")
        cancel = threading.Event()
        dismissed = threading.Event()

        def publish_url(url):
            with self.s.condition:
                if not dismissed.is_set():
                    self.local_login_urls[aid] = url

        def finish():
            authenticated = False
            try:
                if interactive:
                    try:
                        installations.authenticate(agent, method_id, cancel, publish_url, interaction=interactive)
                    finally:
                        sessions.finish(key, interactive)
                else:
                    installations.authenticate(agent, method_id, cancel, publish_url)
                with self.s.condition:
                    if dismissed.is_set():
                        return
                    authenticated = True
                    changes = dict(login_status="logged_in", login_error=None, dispatch_status=None, dispatch_error=None)
                    if driver == "acp" and installations.is_workbuddy(agent["source_config"]["command"]):
                        changes.update(session_status="unknown", session_checked_at=None, catalog_error=None,
                                       workbuddy_method=method_id)
                    self.save_local_catalog(agent, changes)
                    latest = self.one("agents", aid)
                self.refresh_local_catalog(latest, cancel=cancel)
            except Exception as exc:
                with self.s.condition:
                    if self.s.stop.is_set() or dismissed.is_set() or cancel.is_set():
                        return
                    detail = (runner_catalog.login_failure(exc) if interactive and not isinstance(exc, RuntimeError) else
                              re.sub(r"https?://\S+", "[授权链接]", str(exc), flags=re.I))
                    self.save_local_catalog(agent, dict(login_status="logged_in" if authenticated else "unknown",
                                                        login_error=drivers._diagnostic(detail)))
            finally:
                with self.s.condition:
                    self.local_login_urls.pop(aid, None)
                    self.local_logins.pop(aid, None)

        with self.s.condition:
            if self.s.stop.is_set():
                raise ApiError(409, "工作台正在关闭")
            if aid not in self.local_logins:
                current = self.one("agents", aid)
                if current["source_config"].get("command") != agent["source_config"]["command"]:
                    raise ApiError(409, "Agent 接入已更改，请重新选择")
                interactive = sessions.begin(key, agent["name"], cancel) if selected.get("type") == "terminal" else None
                worker = threading.Thread(target=finish, daemon=True)
                # A separate login check can still see the previous account during a switch.
                switching = status in ("logged_in", "quota_exhausted") or catalog.get("workbuddy_auth", {}).get("account_status") == "logged_in"
                self.local_logins[aid] = PendingLogin(cancel, worker, dismissed, switching)
                worker.start()
            response.update(sessions.fields(key))
        return dict(response, login="logging_in", login_pending=True, detail=None)

    def close_local_logins(self):
        with self.s.condition:
            active = list(self.local_logins.values())
            for pending in active:
                pending.cancel.set()
            for cancel in self.local_probes:
                cancel.set()
            self.s.condition.wait_for(lambda: not self.local_probes)
        for pending in active:
            pending.worker.join()

    def agent_login(self, aid, *, start=False, check=False, method_id=None):
        with self.s.condition:
            agent = self.one("agents", aid)
        if installations.catalog_driver(agent):
            return self.local_login(agent, start=start, check=check, method_id=method_id)
        with self.s.condition:
            account_id = self.agent_catalog(aid)["login_account_id"]
            if not account_id:
                raise ApiError(409, "此 Agent 使用其来源的认证方式，没有原生 CLI 登录入口。")
            account = self.one("auth_accounts", account_id)
        if method_id is not None:
            result = self.account_action(account_id, start, method_id)
            return dict(result, login=result["status"], login_pending=result["status"] == "logging_in")
        info = self.s.workbench.login(account["runner"], start=start, check_cli=check, account_id=account_id)
        if info is not None:
            return info
        if start or check:
            account = self.account_action(account_id, start)
        return dict(account, login=account["status"], login_pending=account["status"] == "logging_in")

    def verify_candidate(self, item):
        key = item["candidate_id"]
        self.verified.pop(key, None)
        with self.local_probe() as signal:
            caps = installations.verify(Path(item["path"]), cancel=signal)
            self.verified[key] = caps
            return caps

    def route(self, method, parts, data):
        s = self.s
        match method, parts:
            case "GET", ["client-releases"]:
                from backend.agents.release_api import catalog
                return 200, catalog()
            case "POST", ["client-releases", "check"]:
                from backend.agents.release_api import catalog
                return 200, catalog(data)
            case "POST", ["agents", aid, "login", "cancel"]:
                fields(data, ())
                self.cancel_local_login(aid)
                with s.condition:
                    return 200, self.agent_catalog(aid)
            case "POST", ["providers", pid, "test"]:
                with s.condition:
                    p = self.one("providers", pid)
                try:
                    if p["protocol"] == "webhook":
                        with api.http(p, "", {"type": "ping"}) as response:
                            response.read(1024)
                    result = api.models(p)
                except (OSError, RuntimeError, ValueError) as exc:
                    raise ApiError(502, drivers._diagnostic(str(exc))) from exc
                with s.tx() as db:
                    db.execute("UPDATE providers SET models=? WHERE id=?", (json.dumps(result["models"]), pid))
                return 200, result
            case _, ["providers"] | ["providers", _] if method in ("GET", "POST", "PATCH", "DELETE"):
                pid = parts[1] if len(parts) > 1 else None
                if (not pid and method not in ("GET", "POST")) or (pid and method == "POST"):
                    raise ApiError(405, "请求方法不适用")
                with s.tx():
                    return (201 if method == "POST" else 200), self.providers(method, pid, data)
            case "GET", ["accounts"]:
                with s.condition:
                    linked = {}
                    for agent in s.workbench.agents()["agents"]:
                        if login_id := agent["login_account_id"]:
                            linked.setdefault(login_id, []).append(agent["id"])
                    accounts = [
                        self.one("auth_accounts", r[0]) for r in self.db.execute("SELECT id FROM auth_accounts")
                    ]
                    clients = {}
                    for a in accounts:
                        a["agent_ids"] = linked.get(a["login_account_id"], [])
                        if a["id"] == a["login_account_id"]:
                            group = clients.setdefault(a["client_id"], dict(client_id=a["client_id"],
                                                       client_name=a["client_name"], account_ids=[]))
                            group["account_ids"].append(a["id"])
                    groups = list(clients.values())
                    for row in self.db.execute("SELECT id FROM agents WHERE source_kind IN ('acp','custom_cli') ORDER BY rowid"):
                        agent = self.one("agents", row[0])
                        catalog = self.agent_catalog(agent["id"])
                        groups.append(dict(client_id=agent["id"], client_name=catalog["client_name"], agent_id=agent["id"],
                                           account_ids=[], login_status=catalog["login_status"], login_url=catalog.get("login_url"),
                                           **self.s.workbench.login_sessions.fields(("agent", agent["id"])),
                                           catalog_stale=catalog.get("catalog_stale", False),
                                           source=catalog["source"], provider_id=catalog.get("provider_id"),
                                           can_refresh_models=bool(catalog.get("can_refresh_models"))))
                        if "workbuddy_auth" in catalog:
                            groups[-1]["workbuddy_auth"] = catalog["workbuddy_auth"]
                    return 200, {"accounts": accounts, "clients": groups}
            case "POST", ["accounts"]:
                fields(data, ("runner", "label", "mode"))
                runner, mode = data.get("runner"), data.get("mode", "cli")
                if (
                    runner not in chat_index.ACTORS
                    or mode not in ("cli", "oauth", "account")
                    or mode != "cli"
                    and runner != "gemini"
                ):
                    raise ApiError(400, "账号类型无效")
                if mode == "account":
                    # Antigravity authenticates through the OS keychain shared with its desktop app.
                    with s.condition:
                        return 200, dict(
                            self.one("auth_accounts", "google-quota"), credential_scope="system_shared"
                        )
                aid = uuid.uuid4().hex
                account_label = label(data.get("label"), "账号")
                home = str(s.root / "accounts" / aid)
                Path(home).mkdir(parents=True, exist_ok=True)
                with s.tx() as db:
                    db.execute(
                        "INSERT INTO auth_accounts(id,runner,label,mode,config_dir,status) VALUES(?,?,?,?,?,'needs_login')",
                        (aid, runner, account_label, mode, home),
                    )
                    self.ensure_account_agents()
                    return 201, self.one("auth_accounts", aid)
            case "POST", ["accounts", aid, ("login" | "check") as op]:
                fields(data, ("method_id",) if op == "login" else ())
                return 200, self.account_action(aid, op == "login", data.get("method_id"))
            case "GET", ["accounts", aid, "quota"]:
                with s.condition:
                    account = self.one("auth_accounts", aid)
                if account["runner"] != "gpt":
                    raise ApiError(400, "此接口用于 Codex 账号额度。")
                env = {k: v for k, v in {**os.environ, **profile_env(account)}.items() if v is not None}
                return 200, runner_catalog.codex_quota(env)
            case "POST", ["agents", "discover"] | ["agents", "discover", "verify"]:
                fields(data, ("project_id", "directory", "candidate_id"))
                with s.condition:
                    work = Path(s.workbench._project(data["project_id"])["path"]) if "project_id" in data else None
                profiles = discovered(work, data["directory"]) if "directory" in data else discovered(work)
                if parts[-1] == "verify":
                    item = next((i for i in profiles if i["candidate_id"] == data.get("candidate_id")), None)
                    if not item or item["kind"] != "acp":
                        raise ApiError(400, "请选择扫描到的 ACP 命令行候选")
                    caps = self.verify_candidate(item)
                    return 200, dict(candidate_id=item["candidate_id"], status="verified", capabilities=caps)
                if "directory" not in data:
                    s.workbench.refresh_catalog()
                catalog = s.workbench.agents()
                registered = {Path(path): a["id"] for a in catalog["agents"]
                              if a["source_kind"] in ("acp", "custom_cli")
                              and (path := a["source_config"].get("discovered_from"))}
                by_id = {item["candidate_id"]: item for item in profiles}
                for i in profiles:
                    if caps := self.verified.get(i["candidate_id"]):
                        i.update(status="verified", runnable=True, capabilities=caps)
                    candidate = by_id.get(i.get("acp_candidate_id"), i)
                    if candidate["kind"] in ("acp", "cli") and (aid := registered.get(Path(candidate["path"]))):
                        i["agent_id"] = aid
                return 200, dict(
                    catalog,
                    candidates=[{k: i[k] for k in (("kind", "name", "runner", "path", "candidate_id", "status", "runnable",
                                "capabilities", "detail", "acp_candidate_id", "agent_id") if i["kind"] in ("desktop", "acp", "cli", "installed_cli")
                                else ("kind", "name", "runner", "path")) if k in i} for i in profiles],
                    profiles=[{k: v for k, v in i.items() if k != "role_prompt"} for i in profiles],
                )
            case "POST", ["agents", "import"]:
                fields(data, ("project_id", "directory", "candidate_id", "name", "follow_source", "verify"))
                if "verify" in data and type(data["verify"]) is not bool:
                    raise ApiError(400, "verify 需要布尔值")
                with s.condition:
                    work = (
                        Path(s.workbench._project(data["project_id"])["path"]) if data.get("project_id") else None
                    )
                found = discovered(work, data["directory"]) if "directory" in data else discovered(work)
                item = next((i for i in found if i["candidate_id"] == data.get("candidate_id")), None)
                if not item:
                    raise ApiError(404, "未找到本次扫描的来源")
                if item.get("acp_candidate_id") and data.get("verify"):
                    item = next(i for i in found if i["candidate_id"] == item["acp_candidate_id"])
                caps = None
                if item["kind"] == "acp":
                    caps = self.verify_candidate(item) if data.get("verify") else self.verified.get(item["candidate_id"])
                    if caps is None:
                        raise ApiError(409, "请先验证此 ACP 运行器")
                with s.tx():
                    cfg = {
                        "runner": item["runner"],
                        "name": data.get("name", item.get("display_name", item["name"])),
                        "source_kind": "local_profile",
                        "role_prompt": item.get("role_prompt", ""),
                        "model": item.get("model"),
                        "effort": item.get("effort", "auto"),
                        "discovered_from": item["path"],
                        "follow_source": bool(data.get("follow_source")),
                    }
                    if item["kind"] == "desktop":
                        raise ApiError(409, "已发现桌面应用，请选择并验证它的命令行接入")
                    if item["kind"] == "installed_cli":
                        raise ApiError(409, item["detail"])
                    if item["kind"] == "acp":
                        cfg.update(source_kind="acp", command=installations.acp_command(Path(item["path"])))
                    elif item["kind"] == "cli":
                        cfg.update(source_kind="custom_cli", command=[item["path"]], adapter=item.get("adapter", item["name"]))
                    elif item["kind"] == "profile":
                        cfg["profile"] = item["name"]
                    elif item["kind"] == "extension" and item.get("extension"):
                        cfg["extension"] = item["extension"]
                    elif item["kind"] != "agent":
                        raise ApiError(400, "此来源是扩展或提供方，请先绑定原生运行器")
                    if item.get("tools"):
                        cfg.update(permissions="custom", tools=item["tools"])
                    agent = self.save_agent(cfg)
                    if item["kind"] == "acp":
                        self.db.execute("UPDATE agents SET source_config=json_set(source_config,'$.verified_capabilities',json(?)) WHERE id=?",
                                        (json.dumps(caps), agent["id"]))
                        agent = self.one("agents", agent["id"])
                    return 201, agent
            case ("POST" | "PATCH"), ["agents", *tail] if len(tail) <= 1:
                with s.tx():
                    aid = tail[0] if tail else None
                    special = set(data) - {"name", "runner", "model", "effort", "role_prompt"}
                    stored = self.one("agents", aid) if aid else None
                    if special or stored and (stored["source_kind"] != "cli" or stored["source_config"]):
                        saved = self.save_agent(data, aid)
                        if stored and stored["source_kind"] == "cli":
                            self.ensure_account_agents()
                        return (200 if aid else 201), saved
            case "POST", ["agents", aid, "models", "refresh"]:
                fields(data, ())
                with s.condition:
                    agent = self.one("agents", aid)
                return 200, self.refresh_local_catalog(agent)
            case "GET", ["agents", aid, "capabilities"]:
                with s.condition:
                    a = self.one("agents", aid)
                    src = merged(a["source_config"], a["source_config"].get("params", {}))
                    if src.get("provider_id") and not src.get("borrow_runner") and installations.catalog_driver(a) != "pi":
                        provider = self.one("providers", src["provider_id"])
                        protocol = provider["protocol"]
                        supported = [
                            "temperature",
                            "top_p",
                            "max_tokens",
                            "timeout_sec",
                            "stream",
                            "extra_headers",
                            "extra_body",
                            "effort",
                        ]
                        if protocol in ("anthropic", "gemini_api"):
                            supported.append("thinking_budget")
                        if protocol == "openai_compatible":
                            supported.append("api")
                        return 200, dict(
                            protocol=protocol,
                            parameters=supported,
                            models=provider["models"],
                            permissions=["discuss_only"],
                            image_input="unsupported" if protocol == "webhook" or a["source_kind"] == "mcp" else "protocol",
                        )
                    models = s.workbench.catalog.get(a["runner"], {}).get("models", {})
                    if installations.catalog_driver(a):
                        models = self.agent_catalog(aid)["models"]
                    elif src.get("provider_id"):
                        models = self.one("providers", src["provider_id"])["models"]
                    elif acct := src.get("account_id"):
                        models = self.one("auth_accounts", acct)["models"]
                    return 200, dict(
                        protocol=a["runner"],
                        parameters=["model", "effort", "timeout_sec", "ask_user"],
                        models=models,
                        permissions=("native",),
                        image_input=(src.get("verified_capabilities", {}).get("image", "negotiated") if a["source_kind"] == "acp"
                                     else "negotiated" if a["runner"] == "gemini" else "protocol" if a["runner"] in ("claude","gpt")
                                     else "unsupported"),
                    )
            case ("GET" | "PATCH"), ["agents", aid, "favorites"]:
                with s.tx() as db:
                    self.one("agents", aid)
                    if method == "PATCH":
                        model = data.get("model")
                        self.validate_options(dict(model=model))
                        if not model:
                            raise ApiError(400, "需要模型 ID")
                        if data.get("alias") is None:
                            db.execute("DELETE FROM model_aliases WHERE agent_id=? AND model=?", (aid, model))
                        else:
                            db.execute(
                                "INSERT OR REPLACE INTO model_aliases VALUES(?,?,?)",
                                (aid, model, label(data["alias"], "别名")),
                            )
                    return 200, dict(
                        favorites=dict(db.execute("SELECT model,alias FROM model_aliases WHERE agent_id=?", (aid,)))
                    )
            case ("GET" | "PATCH"), ["projects", pid, "agents", aid]:
                with s.tx() as db:
                    s.workbench._project(pid)
                    agent = self.one("agents", aid)
                    row = db.execute(
                        "SELECT overrides FROM agent_project_settings WHERE project_id=? AND agent_id=?", (pid, aid)
                    ).fetchone()
                    values = json.loads(row[0]) if row else {}
                    if method == "PATCH":
                        self.validate_options(data)
                        values = {k: v for k, v in dict(values, **data).items() if v is not None}
                        db.execute(
                            "INSERT OR REPLACE INTO agent_project_settings VALUES(?,?,?)",
                            (pid, aid, json.dumps(values)),
                        )
                    return 200, {"overrides": values}
            case "GET", ["projects", pid, "native-sessions"]:
                with s.condition:
                    work = Path(s.workbench._project(pid)["path"])
                    accounts = list(
                        map(dict, self.db.execute("SELECT * FROM auth_accounts WHERE config_dir IS NOT NULL"))
                    )
                    bound = [
                        dict(r)
                        for r in self.db.execute(
                            "SELECT c.actor AS runner,c.native,c.name,c.room_id FROM chats c "
                            "JOIN rooms r ON r.id=c.room_id WHERE r.project_id=? AND c.native IS NOT NULL AND instr(c.actor,':')=0",
                            (pid,),
                        )
                    ]
                    bound.extend(
                        dict(r)
                        for r in self.db.execute(
                            "SELECT 'antigravity' AS runner,c.account_native AS native,c.name,c.room_id "
                            "FROM chats c JOIN rooms r ON r.id=c.room_id WHERE r.project_id=? AND c.account_native IS NOT NULL AND instr(c.actor,':')=0",
                            (pid,),
                        )
                    )
                launchers = {runner: drivers._launcher(runner) for runner in chat_index.ACTORS}
                launchers["antigravity"] = antigravity.launcher()
                return 200, {"sessions": native_sessions(work, accounts), "bindings": bound, "launchers": launchers}
        return None


def profile_status(actor, mode):
    if mode == "account":
        status, access, detail = antigravity.quota()
        if access == "blocked" and status == "logged_in":
            status = "quota_exhausted"
        models = antigravity.model_catalog()[0] if status == "logged_in" else {}
    else:
        status = runner_catalog.login_status(actor)
        detail = ""
        if actor == "gemini" and status == "logged_in":
            access, detail = runner_catalog.gemini_access()
            if access == "blocked":
                status = "blocked"
        models = runner_catalog.scan_models(actor)[1] if status in runner_catalog.READY_LOGINS else {}
    return dict(status="logged_in" if status == "configured" else status, detail=detail or "", models=models)


if __name__ == "__main__":
    actor, mode, action = sys.argv[1:]
    auth_error = ""
    if action == "login":
        try:
            runner_catalog.run_login(actor, account=mode == "account")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            auth_error = runner_catalog.login_failure(exc)
    result = profile_status(actor, mode)
    result["detail"] = " ".join(filter(None, (auth_error, result["detail"])))
    print(json.dumps(result))
