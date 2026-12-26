"""Manage project-bound native histories without asking a model to take a turn."""

import hashlib
import json
import os
import queue
import re
import sqlite3
import subprocess
import threading
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from backend.agents import antigravity, drivers
from backend.paths import is_session_path, resolved_folder


def client_home(client, config=None):
    if client == "antigravity":
        return Path.home() / ".gemini" / "antigravity-cli"
    if client == "gemini":
        return Path(config) / ".gemini" if config else drivers.gemini_home()
    if config:
        return Path(config)
    key, default = ("CODEX_HOME", ".codex") if client == "gpt" else ("CLAUDE_CONFIG_DIR", ".claude")
    return Path(os.environ.get(key) or Path.home() / default)


def same_path(path, work):
    return bool(path) and resolved_folder(path) == resolved_folder(work)


def within(path, root):
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("原生记录路径已重定向，请检查后再同步。")
    return path


def history_file(path, home):
    # Only the exact data directory linked by a managed client home is external.
    marker = home / ".workbench-history"
    if marker.is_file() and not marker.is_symlink():
        directory = Path(marker.read_text("utf8"))
        if (".workbench" not in home.parts or not (is_session_path(directory) or "private-sessions" in directory.parts)
                or directory.resolve() != directory or not same_path(home / directory.name, directory)):
            raise ValueError("项目会话目录已被重定向")
        return within(path, directory)
    return within(path, home)


def cli(client):
    command = drivers._launcher(client)
    if not command:
        raise ValueError(f"本机未找到 {client} CLI")
    return command


def invoke(args, env, work):
    return subprocess.run(args, input="", capture_output=True, env=env, cwd=work, text=True,
                          encoding="utf-8", errors="replace", timeout=45,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@contextmanager
def codex_server(home, work):
    env = dict(os.environ, CODEX_HOME=str(home))
    command = [*cli("gpt")]
    if (home / '.workbench-history').is_file():
        env['CODEX_SQLITE_HOME'] = str(home)
        command += ["-c", "sqlite_home=" + json.dumps(str(home), ensure_ascii=False)]
    proc = subprocess.Popen([*command, "app-server", "--listen", "stdio://"], cwd=work,
                            env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    messages = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                try:
                    messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            messages.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    seq = 0

    def rpc(method, params):
        nonlocal seq
        seq += 1
        proc.stdin.write(json.dumps(dict(id=seq, method=method, params=params)) + "\n")
        proc.stdin.flush()
        while True:
            try:
                msg = messages.get(timeout=25)
            except queue.Empty as exc:
                raise ValueError(f"Codex {method} 等待响应超时") from exc
            if msg is None:
                raise ValueError(f"Codex 服务在 {method} 时退出")
            if msg.get("id") == seq:
                if "error" in msg:
                    raise ValueError(f"Codex {method}：{msg['error'].get('message','请求失败')}")
                return msg["result"]

    try:
        rpc("initialize", {"clientInfo": {"name": "room-workbench", "version": "1"},
                           "capabilities": {"experimentalApi": True}})
        proc.stdin.write('{"method":"initialized","params":{}}\n')
        proc.stdin.flush()
        yield rpc
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        reader.join()
        proc.stdout.close()


def codex_items(rpc, method, params):
    cursor = None
    while True:
        page = rpc(method, dict(params, cursor=cursor))
        yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            break


def codex_project(rpc, work):
    for item in codex_items(rpc, "project/list", {}):
        roots = item.get("roots", [])
        if len(roots) == 1 and same_path(roots[0].get("path"), work):
            return item


def codex_state(home):
    for path in sorted(home.glob("state_*.sqlite"), key=lambda p: int(p.stem[6:]) if p.stem[6:].isdigit() else 0,
                       reverse=True):
        if path.stem[6:].isdigit():
            return within(path, home)
    raise ValueError("Codex 原生会话索引缺失")


def claude_file(home, work, sid):
    projects = home / "projects"
    # Short Windows paths and longer encoded project names can differ between CLI versions.
    for f in projects.glob(f"*/{sid}.jsonl"):
        history_file(f, home)
        with f.open(encoding="utf-8-sig") as stream:
            for line in stream:
                record = json.loads(line)
                if record.get("cwd"):
                    if record.get("sessionId") == sid and same_path(record["cwd"], work):
                        return f
                    break
    return None


def gemini_dirs(home, work):
    digest = hashlib.sha256(str(work).encode()).hexdigest()
    for directory in (home / "tmp").glob("*"):
        marker = directory / ".project_root"
        if directory.name == digest or (marker.is_file() and same_path(marker.read_text("utf-8-sig").strip(), work)):
            yield history_file(directory / "chats", home)


def gemini_files(home, work, sid):
    for directory in gemini_dirs(home, work):
        for f in directory.glob(f"session-*-{sid[:8]}*.json*"):
            if f.suffix not in (".json", ".jsonl"):
                continue
            history_file(f, home)
            with f.open(encoding="utf-8-sig") as stream:
                head = stream.read(12000)
            if re.search(r'"sessionId"\s*:\s*"' + re.escape(sid) + '"', head):
                yield f


def agy_row(home, work, sid):
    index = within(home / "conversation_summaries.db", home)
    if not index.exists():
        return None
    with closing(sqlite3.connect(index)) as db:
        row = db.execute("SELECT workspace_uris,project_id FROM conversation_summaries WHERE conversation_id=?",
                         (sid,)).fetchone()
    if row:
        uris = json.loads(row[0])
        allowed = {os.path.normcase(work.as_uri()), os.path.normcase("file://" + work.as_posix())}
        if len(uris) != 1 or os.path.normcase(uris[0].rstrip("/")) not in allowed:
            raise ValueError("Antigravity 会话属于其他工作目录")
    return row


def proto_bytes(field, value):
    """A length-delimited protobuf field. The summary fields below have single-byte tags."""
    length = len(value)
    tag = bytearray([field * 8 + 2])
    while length >= 128:
        tag.append((length & 127) | 128)
        length >>= 7
    tag.append(length)
    return bytes(tag) + value


def replace_index(path, transform):
    original = path.read_bytes()
    updated = transform(original)
    if updated == original:
        return
    with NamedTemporaryFile("wb", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(updated)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if original != path.read_bytes():
            raise ValueError("原生索引同时被其他客户端更新，请重试")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def remove_agy_indexes(home, sid):
    key = proto_bytes(1, sid.encode())
    def without_session(data):
        # Jetbox summaries are a protobuf map. Copy all other complete entries byte-for-byte.
        kept = bytearray()
        pos = 0
        while pos < len(data):
            start = pos
            if data[pos] != 10:
                raise ValueError("Antigravity 摘要索引格式已变更")
            pos += 1
            length = 0
            shift = 0
            while pos < len(data) and shift <= 63:
                val = data[pos]
                pos += 1
                length |= (val & 127) << shift
                if val < 128:
                    break
                shift += 7
            else:
                raise ValueError("Antigravity 摘要索引长度无效")
            end = pos + length
            if end > len(data) or not data.startswith(b"\x0a", pos):
                raise ValueError("Antigravity 摘要索引条目不完整")
            if not data.startswith(key, pos, end):
                kept.extend(data[start:end])
            pos = end
        return bytes(kept)

    path = within(home / "jetbox_summaries_proto.pb", home)
    if path.exists():
        replace_index(path, without_session)
    for name in ("conversation_metadata", "last_conversations"):
        path = within(home / "cache" / (name + ".json"), home)
        if path.is_file():
            def forget(data):
                index = json.loads(data)
                if name == "conversation_metadata":
                    if sid not in index.get("conversations", {}):
                        return data
                    del index["conversations"][sid]
                else:
                    if sid not in index.values():
                        return data
                    index = {k: v for k, v in index.items() if v != sid}
                return json.dumps(index, ensure_ascii=False, indent=2).encode()
            replace_index(path, forget)


class NativeStore:
    def delete(self, client, home, work, native):
        sid = str(uuid.UUID(native))
        if client == "gpt":
            with codex_server(home, work if work.is_dir() else home) as rpc:
                try:
                    item = rpc("thread/read", {"threadId": sid})["thread"]
                except ValueError as exc:
                    if not re.search(r"no rollout found|thread (?:not found|not loaded|does not exist)|unknown thread", str(exc), re.I):
                        raise
                    with closing(sqlite3.connect(codex_state(home))) as db:
                        if db.execute("SELECT 1 FROM threads WHERE id=?", (sid,)).fetchone():
                            raise
                else:
                    if not same_path(item["cwd"], work):
                        raise ValueError("Codex 会话属于其他工作目录")
                    rpc("thread/delete", {"threadId": sid})
        elif client == "claude":
            if path := claude_file(home, work, sid):
                path.unlink()
        elif client == "gemini":
            for path in gemini_files(home, work, sid):
                path.unlink()
        elif client == "antigravity":
            row = agy_row(home, work, sid)
            data = history_file(home / "conversations" / (sid + ".db"), home)
            if row and data.exists():
                env = antigravity.account_env()
                if (home / ".workbench-history").is_file():
                    from backend.agents.session_storage import environment
                    env.update(environment("antigravity", home))
                result = invoke([*antigravity.command(), "conversations", "clean", "--yes", sid],
                                env, work if work.is_dir() else home)
                if result.returncode:
                    raise ValueError("Antigravity 未完成指定会话的清理")
            if data.exists():
                raise ValueError("Antigravity 原生记录仍存在，请关闭该会话后重试")
            remove_agy_indexes(home, sid)
            if row:
                with closing(sqlite3.connect(home / "conversation_summaries.db")) as db, db:
                    db.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (sid,))

    def forget_project(self, client, home, work, project):
        if client == "gpt":
            with codex_server(home, work if work.is_dir() else home) as rpc:
                item = codex_project(rpc, work)
                if not item or (item.get("metadata") or {}).get("workbenchId") != project["id"]:
                    return
                with closing(sqlite3.connect(codex_state(home))) as db:
                    if any(pid == item["id"] or same_path(cwd, work)
                           for pid, cwd in db.execute("SELECT project_id,cwd FROM threads")):
                        return
                rpc("project/delete", {"projectId": item["id"]})
        elif client in ("claude", "gemini") and project.get("native_folder"):
            folder = Path(project["native_folder"])
            base = home / ("projects" if client == "claude" else "tmp")
            within(folder, home)
            if folder.parent.resolve() != base.resolve():
                raise ValueError("原生项目目录与登记位置不一致")
            if client == "claude":
                if any(folder.glob("*.jsonl")):
                    return
                disposable = [folder / "memory", folder]
            else:
                chats = folder / "chats"
                if any(chats.glob("session-*.json*")):
                    return
                marker = within(folder / ".project_root", home)
                if marker.is_file() and not same_path(marker.read_text("utf-8-sig").strip(), work):
                    raise ValueError("Gemini 项目标记已指向其他目录")
                registry = within(home / "projects.json", home)
                if registry.is_file():
                    def unregister(data):
                        obj = json.loads(data)
                        entries = obj["projects"]
                        matching = [path for path, slug in entries.items() if slug == folder.name and same_path(path, work)]
                        if not matching:
                            return data
                        for path in matching:
                            del entries[path]
                        return json.dumps(obj, ensure_ascii=False, indent=2).encode()
                    replace_index(registry, unregister)
                marker.unlink(missing_ok=True)
                disposable = [chats, folder]
            for path in disposable:
                if path.is_dir() and not any(within(path, home).iterdir()):
                    path.rmdir()
        elif client == "antigravity" and project.get("agy_owned"):
            pid = project["agy_owned"]
            if antigravity._project_for_folder(work, pid) != pid:
                return
            index = home / "conversation_summaries.db"
            if index.exists():
                with closing(sqlite3.connect(index)) as db:
                    if db.execute("SELECT 1 FROM conversation_summaries WHERE project_id=? LIMIT 1", (pid,)).fetchone():
                        return
            configs = Path.home() / ".gemini/config/projects"
            within(configs / (str(uuid.UUID(pid)) + ".json"), configs).unlink(missing_ok=True)

