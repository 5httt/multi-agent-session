"""Route dispatch history into the project while keeping login/config out of it."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path

from backend.agents import native_history
from backend.paths import native_path
from backend.projects import project_sync

_lock = threading.Lock()
# Only these directories are linked out of the trusted runner home.
HISTORY = {"gpt": "sessions", "claude": "projects", "gemini": "tmp", "antigravity": "conversations"}
SHARED = {
    "gpt": ("auth.json", "config.toml", "AGENTS.md", "skills", "rules", "plugins", "models_cache.json"),
    "claude": (".credentials.json", "settings.json", "CLAUDE.md", "skills", "commands", "plugins"),
    "gemini": ("oauth_creds.json", "gemini-credentials.json", "google_accounts.json", "installation_id", "settings.json",
               "GEMINI.md", "trustedFolders.json", "extensions", "skills"),
    "antigravity": ("installation_id", "jetski_state.pbtxt", "settings.json", "bin"),
}


def _directory(root, name):
    path = project_sync.local_file(root, name)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _link_directory(target, link):
    if not os.path.lexists(link):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    if not link.samefile(target):
        raise ValueError(f"会话目录指向已变化，请核对 {link}")


def _share(source, link):
    # Both endpoints are in the user's trusted client profile. No credentials,
    # keys or executable configuration are linked into the workspace.
    if source.is_dir():
        _link_directory(source.resolve(), link)
    elif source.is_file():
        if link.exists() and link.samefile(source):
            return
        # A CLI login may replace auth.json atomically. Rebind on the next dispatch.
        if link.is_file() or link.is_symlink():
            link.unlink()
        if os.name == "nt":
            os.link(source.resolve(), link)
        else:
            link.symlink_to(source.resolve())
    elif link.is_symlink() or link.is_file():
        link.unlink()


def _profile(client, base, key, directory):
    # Keep a private SQLite index and a stable runtime home on the account's
    # volume. Windows file links cannot cross drives, directory junctions can.
    profile = _directory(base, ".workbench/" + key)
    home = profile
    if client in ("gemini", "antigravity"):
        home = _directory(profile, ".gemini")
    if client == "antigravity":
        for name in ("config", "skills"):
            _share(base.parent / name, home / name)
        home = _directory(home, "antigravity-cli")
        cache = _directory(home, "cache")
        for name in ("acp-auth-state.json", "onboarding.json"):
            _share(base / "cache" / name, cache / name)
    for name in SHARED[client]:
        _share(base / name, home / name)
    if client == "claude":
        state = base / ".claude.json"
        if base == Path.home() / ".claude" and not state.exists():
            state = base.parent / ".claude.json"
        _share(state, home / ".claude.json")
    folder = HISTORY[client]
    _link_directory(_directory(directory, folder), home / folder)
    project_sync.write_text(home / ".workbench-history", str(directory / folder))
    return home


def environment(client, home):
    if client == "gpt":
        return {"CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(home)}
    if client == "claude":
        return {"CLAUDE_CONFIG_DIR": str(home)}
    if client == "gemini":
        return {"GEMINI_CLI_HOME": str(home.parent)}
    if client == "antigravity":
        return {"HOME": str(home.parent.parent), "USERPROFILE": str(home.parent.parent)}
    return {}


def _previous_codex(base, sid, workspace):
    """Only import our own non-archived thread. Never scan or copy the whole account."""
    try:
        index = native_history.codex_state(base)
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT rollout_path,cwd FROM threads WHERE id=? AND originator='room-workbench' AND archived=0",
                (sid,)).fetchone()
    except (ValueError, sqlite3.Error):
        return None
    if not row or not row[0] or not native_history.same_path(row[1], workspace):
        return None
    path = native_path(row[0])
    if (not path.is_file() or path.resolve() != path or not path.is_relative_to(base / "sessions")
            or sid not in path.name or path.suffix != ".jsonl"):
        return None
    return path


def _adopt(path, base, directory):
    target = project_sync.local_file(directory, path.relative_to(base))
    if target.exists():
        raise ValueError("项目中已有同名历史，已停止导入以免覆盖")
    target.parent.mkdir(parents=True, exist_ok=True)
    before = path.stat()
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        shutil.copyfile(path, temp)
        if before.st_mtime_ns != path.stat().st_mtime_ns or before.st_size != temp.stat().st_size:
            raise ValueError("原会话仍在写入，请等待当前操作结束后重试")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def prepare(service, run, native, cfg):
    """Called after workspace selection, before spawning any client, outside a DB transaction."""
    src = run["source"]
    client = ("antigravity" if src["connection"] == "account" else src["runner"]) if cfg is not None else src.get("adapter")
    direct = client in ("pi", "dsh", "aider", "qwen") and src["kind"] == "custom_cli"
    if cfg is None and not direct:
        client = "external"
    base = (native_history.client_home(client, (src.get("account") or {}).get("config_dir")).resolve()
            if client in HISTORY else None)
    old_home = previous = None
    keep_original = False
    if native and client != "external":
        with service.condition:
            mirror = service.db.execute(
                "SELECT home,work FROM native_mirrors WHERE binding_id=? AND native=? AND client=? "
                "ORDER BY (route=?) DESC LIMIT 1",
                (run["chat_id"], native, client, src["route"])).fetchone()
        if not mirror:
            # Previously imported chats can belong to the user rather than this app.
            keep_original = True
        else:
            old_home = Path(mirror[0])
        if old_home and old_home == base:
            previous = _previous_codex(base, native, mirror[1]) if client == "gpt" else None
            keep_original = not previous
    project = service.workspace(run["room_id"]).resolve()
    agent = src["agent_id"]
    # Normalized default account aliases must still find the same history.
    scope = [os.path.normcase(str(project)), agent, os.path.normcase(str(base)), (src.get("provider") or {}).get("id"), client,
             run["room_id"], run["chat_id"]]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:20]
    tag = re.sub(r"[^a-zA-Z0-9_-]", "_", agent)[:24] or "agent"
    name = f"{tag}-{key}"
    if run["visibility"] == "private":
        # Private conversations must never become readable by workspace members.
        root = service.root.resolve() / "private-sessions"
    else:
        root = project_sync.ensure_session_exclusion(project)
    with _lock:
        if base and (base == root or root in base.parents):
            raise ValueError("账号目录不能放在项目会话目录内")
        if old_home and not previous and not keep_original and not (root / client / name).is_dir():
            raise ValueError("项目会话目录缺失，无法接续。请恢复 .agent/sessions 或新建会话")
        directory = _directory(root, f"{client}/{name}")
        if client == "external" or keep_original:
            return directory
        home = _profile(client, base, key, directory) if base else directory
        if previous:
            _adopt(previous, base, directory)
        elif old_home and home != old_home:
            raise ValueError("原生会话目录与已绑定目录不符，请检查项目路径和账号")
    if previous:
        with service.tx() as db:
            db.execute("UPDATE native_mirrors SET home=? WHERE binding_id=? AND client='gpt' AND native=? AND home=?",
                       (str(home), run["chat_id"], native, str(base)))
    src["_session_home"] = str(home)
    if direct:
        run["settings"]["session_dir"] = str(directory)
    else:
        if client == "gemini":
            cfg["gemini_profile"] = bool(cfg.get("process_env", {}).get("GEMINI_CLI_HOME"))
        cfg["process_env"] = {**cfg.get("process_env", {}), **environment(client, home)}
    return None


def record(service, directory, run, reply, notify):
    """Portable turn history for clients without configurable native storage."""
    try:
        with service.condition:
            row = service.db.execute(
                "SELECT text FROM events WHERE id=? AND room_id=? AND kind='user' AND visibility!='private'",
                (run["source_id"], run["room_id"])).fetchone()
        body = dict(agent=run["source"]["agent_id"], room=run["room_id"], binding=run["chat_id"],
                    run=run["id"], source=run["source_id"], question=row[0] if row else None, reply=reply)
        target = project_sync.local_file(directory, f"turn-{run['id']}.json")
        project_sync.write_text(target, json.dumps(body, ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error):
        # A mirror error must not cause work that has already succeeded to be replayed.
        notify("progress", "未能写入本轮会话副本，请检查会话目录权限及磁盘空间。")
