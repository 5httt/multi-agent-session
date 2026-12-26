"""Prepare project-local instructions and runner configuration."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from backend import ROOT
from backend.agents import runner_catalog
from backend.agents.drivers import claude_servers, gemini_preset
from backend.paths import SESSION_DIR
from backend.room_context import excerpt

_session_lock = threading.Lock()


def local_file(root, relative):
    target = root / relative
    if target.resolve() != target or not target.is_relative_to(root):
        raise ValueError(f"{relative} 是链接，请在项目内使用普通文件。")
    return target


def ensure_session_exclusion(root):
    """Protect local transcripts before the first write, without editing tracked rules."""
    from backend.projects.worktree_runs import git as local_git

    root = Path(root).resolve(strict=True)
    with _session_lock:
        directory = local_file(root, SESSION_DIR)
        repo = next((p for p in (root, *root.parents) if (p / ".git").exists()), None)
        if repo and local_git(root, "ls-files", "--cached", "--", f":(icase){SESSION_DIR}"):
            raise ValueError(f"{SESSION_DIR} 已有 Git 跟踪文件，不能写入会话。")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        local_repo = repo == root and (root / ".git").is_dir()
        if local_repo:
            exclude = local_file(root, ".git/info/exclude")
            rule = f"/{SESSION_DIR}/".encode()
            exclude.parent.mkdir(exist_ok=True)
            with exclude.open("a+b") as stream:
                if os.fstat(stream.fileno()).st_nlink != 1:
                    raise ValueError("Git 本地忽略文件是硬链接，请先检查。")
                stream.seek(0)
                raw = stream.read()
                if rule not in raw.splitlines():
                    stream.write((b"\n" if raw and not raw.endswith(b"\n") else b"") + rule + b"\n")
        else:
            # A plain project may be placed under Git later. Never edit a parent repository.
            ignore = local_file(directory, ".gitignore")
            if not ignore.exists():
                ignore.write_bytes(b"*\n")
            elif ignore.read_bytes().strip() != b"*":
                raise ValueError(f"请检查 {SESSION_DIR}/.gitignore，需忽略全部会话文件。")
        if repo:
            try:
                probe = f"{SESSION_DIR}/" if local_repo else f"{SESSION_DIR}/history.jsonl"
                local_git(root, "check-ignore", "-q", "--", probe)
            except ValueError as exc:
                raise ValueError(f"Git 未忽略 {SESSION_DIR}，请先检查项目忽略规则。") from exc
        return directory


def write_text(path, value):
    if path.is_file() and path.read_text("utf-8-sig") == value:
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    out = tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False)
    try:
        with out:
            out.write(value)
        os.replace(out.name, path)
    finally:
        Path(out.name).unlink(missing_ok=True)


def instruction_details(root, name):
    try:
        path = local_file(root, "AGENTS.md")
        if not path.exists():
            return dict(instructions="", instructions_status="missing", instructions_revision="missing")
        if not path.is_file():
            raise ValueError("AGENTS.md 需要是普通文件")
        body = path.read_text("utf-8-sig")
    except (OSError, ValueError, RuntimeError):
        return dict(instructions="", instructions_status="unreadable", instructions_revision=None)
    # New projects get just a heading, which may predate a project rename.
    status = "configured" if body.strip() else "empty"
    if body.strip() in (f"# {name}", f"# {root.name}"):
        status = "template"
    return dict(instructions=body, instructions_status=status,
                instructions_revision=hashlib.sha256(body.encode()).hexdigest())


def coding_convention():
    return (ROOT / "docx" / "AGENTS.md").read_text("utf-8-sig")


def append_instructions(parts, db, project_id, root, options, previous, *, coding):
    """Only changed instructions belong in a resumed conversation. Never write a fallback."""
    name = db.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()[0]
    info = instruction_details(root, name)
    status = info["instructions_status"]
    label = "项目共享说明"
    text = ""
    if status == "configured":
        text = excerpt(info["instructions"], 8000)
    elif status == "unreadable":
        raise ValueError("无法读取项目 AGENTS.md，请检查普通文件和 UTF-8 编码后重试。")
    elif coding and status in ("missing", "template"):
        label = "默认编码公约（仅用于代码实现步骤。工作台专属说明与验收命令只适用于工作台仓库，其他项目按各自的测试入口验证）"
        text = coding_convention()
    if not text:
        if previous.get("project_note_hash"):
            parts.append("此前的项目说明或默认编码公约不再适用于当前步骤。")
        return
    digest = hashlib.sha256((label + "\n" + text).encode()).hexdigest()
    options["project_note_hash"] = digest
    if digest != previous.get("project_note_hash"):
        parts.append(label + "\n" + text)


def shared_instructions(root, name, instructions):
    path = local_file(root, "AGENTS.md")
    if path.exists():
        if instructions is not None and path.read_text("utf-8-sig") != instructions:
            raise ValueError("该目录已有不同的 AGENTS.md。省略 instructions 可沿用现有说明。")
    else:
        write_text(path, instructions if instructions is not None else f"# {name}\n")


def check_servers(servers):
    if not isinstance(servers, dict):
        raise ValueError("mcp_servers 应按服务名提供配置")
    for name, config in servers.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or not isinstance(config, dict):
            raise ValueError("MCP 服务名或配置无效")
        if set(config) == {"url"} and isinstance(config["url"], str):
            address = urlsplit(config["url"])
            if (
                address.scheme in ("https", "http")
                and address.hostname
                and not address.username
                and not address.password
            ):
                continue
        if (
            set(config) <= {"command", "args"}
            and isinstance(config.get("command"), str)
            and config["command"].strip()
            and isinstance(config.get("args", []), list)
            and all(isinstance(x, str) for x in config.get("args", []))
        ):
            continue
        raise ValueError(f"{name} 需要 command/args 或 HTTP url")
    return servers


def _merge_servers(settings, servers, previous):
    if servers or previous:
        existing = settings.setdefault("mcpServers", {})
        if not isinstance(existing, dict):
            raise ValueError("mcpServers 需要是对象")
        for name in servers.keys() | previous.keys():
            if name in existing and existing[name] not in (servers.get(name), previous.get(name)):
                raise ValueError(f"已有同名 MCP 配置 {name}，请先核对文件。")
            if name in servers:
                existing[name] = servers[name]
            else:
                existing.pop(name, None)


def prepare(work, actor, servers, models, previous):
    if actor == "gpt":
        return
    if actor == "claude":
        path = local_file(work, "CLAUDE.md")
        body = path.read_text("utf-8-sig") if path.exists() else ""
        if "@AGENTS.md" not in body.splitlines():
            write_text(path, (body.rstrip("\n") + "\n\n" if body else "") + "@AGENTS.md\n")
        if not servers and not previous:
            return
        path = local_file(work, ".mcp.json")
        config = json.loads(path.read_text("utf-8-sig")) if path.exists() else {}
        _merge_servers(config, claude_servers(servers), claude_servers(previous))
    else:
        path = local_file(work, ".gemini/settings.json")
        config = json.loads(path.read_text("utf-8-sig")) if path.exists() else {}
        context = config.setdefault("context", {})
        names = context.get("fileName", "GEMINI.md")
        names = [names] if isinstance(names, str) else names
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("context.fileName 应为文件名或文件名列表")
        context["fileName"] = list(dict.fromkeys([*names, "AGENTS.md"]))
        for model, choices in models.items():
            for effort in choices.values():
                alias, preset = gemini_preset(model, effort)
                aliases = config.setdefault("modelConfigs", {}).setdefault("customAliases", {})
                if aliases.setdefault(alias, preset) != preset:
                    raise ValueError(f"项目已有不同的 Gemini 配置 {alias}，请核对后同步。")

        def gemini_servers(values):
            return {k: {"httpUrl": v["url"]} if "url" in v else v for k, v in values.items()}

        _merge_servers(config, gemini_servers(servers), gemini_servers(previous))
    if path.is_file() and json.loads(path.read_text("utf-8-sig")) == config:
        return
    write_text(path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")


def sync_member(work, actor, servers, installation, previous):
    trust = None
    account = actor == "gemini" and installation["model_source"] == "antigravity"
    models = {} if account else installation["models"]
    try:
        prepare(work, actor, servers, models, previous)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return "failed", str(exc), trust, False
    if actor == "gemini" and not account:
        try:
            trust = runner_catalog.gemini_trust(work)
        except (OSError, ValueError, TypeError, AttributeError):
            trust = "unknown"
    status, detail = readiness(installation, trust)
    return status, detail, trust, True


def readiness(installation, trust):
    if installation["installed"] and installation.get("catalog_pending") and installation["login"] == "unknown":
        return "unknown", "正在检查本机客户端"
    if not installation["installed"] or not installation["version"]:
        return "failed", "找不到可执行的 CLI 或无法读取版本"
    if installation["login"] == "needs_login":
        return "needs_login", "在 Agent 中心登录此运行器"
    if trust == "needs_trust":
        return "needs_trust", "请在项目目录打开 Gemini 并确认目录信任"
    if installation["login"] == "unknown" or trust == "unknown":
        return "unknown", "本机认证或目录信任状态待确认"
    return "ready", "已准备项目文件并检测到本机认证配置"


def git(work, *args):
    try:
        subprocess.run(
            [
                "git",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Local Workbench",
                "-c",
                "user.email=workbench@localhost",
                *args,
            ],
            cwd=work,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"git {args[0]} 未完成，请检查目录、仓库地址及本机 Git 配置。") from exc


def initial_commit(work):
    git(work, "init", "-q")
    if (
        subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=work, capture_output=True
        ).returncode
        == 0
    ):
        return
    managed = [
        p
        for p in ("AGENTS.md", "CLAUDE.md", ".gemini/settings.json", ".mcp.json")
        if (work / p).is_file()
    ]
    git(work, "add", "-f", "--", *managed)
    git(work, "commit", "-q", "--only", "-m", "Initialize workbench project", "--", *managed)
