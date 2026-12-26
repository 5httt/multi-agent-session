"""Account, models and execution through the native Antigravity CLI."""

import json
import os
import re
import subprocess
import threading
from pathlib import Path

from backend import ROOT
from backend.agents import cli_paths
from backend.paths import RUNTIME

_project_lock = threading.Lock()
_version_lock = threading.Lock()
_version_cache = {}

# Conversation permission presets and their native toolPermission policies.
PERMISSION_PRESETS = {
    "preset:request-review": ("Request Review · 逐条询问", "request-review"),
    "preset:default": ("Default · 敏感操作询问", "proceed-in-sandbox"),
    "preset:auto": ("Auto · 自动判断", "proceed-in-sandbox"),
    "preset:turbo": ("Turbo · 全部放行", "always-proceed"),
}
EXECUTION_MODES = {"accept-edits": "自动接受编辑", "plan": "计划", "auto": "自动执行（依客户端和账号支持）"}


def launcher():
    name = "agy.exe" if os.name == "nt" else "agy"
    local = Path.home() / ".local"
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or local)
    for path in (cli_paths.which(name), ROOT / RUNTIME / "agy" / name, local / "agy" / "bin" / name):
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return [str(path)]
    return []


def account_env():
    env = os.environ.copy()
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
                "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI"):
        env.pop(key, None)
    return env


def command(*, chat=False, mode=None):
    argv = launcher()
    if not argv:
        raise FileNotFoundError("账号额度需要安装 Google Antigravity CLI（agy）。")
    # Override the native user's provider for this process only. Stay within the plan's quota.
    settings = {"modelProvider": "", "useG1Credits": False}
    if not chat:
        # Account probes and native history maintenance do not execute chat tasks.
        settings["permissions"] = {"deny": [f"{action}(*)" for action in
                                         ("read_url", "execute_url", "mcp", "command", "read_file", "write_file")]}
    elif mode in PERMISSION_PRESETS:
        policy = PERMISSION_PRESETS[mode][1]
        settings.update(agentMode="auto" if mode == "preset:auto" else "accept-edits", toolPermission=policy,
                        enableTerminalSandbox=policy == "proceed-in-sandbox", allowNonWorkspaceAccess=policy == "always-proceed")
    elif mode:
        if mode not in EXECUTION_MODES:
            raise ValueError("未知的 Antigravity 权限预设或执行模式")
        argv = [*argv, "--mode", mode]
    return [*argv, "--settings", json.dumps(settings, separators=(",", ":"))]


def _probe(*args, cwd=ROOT):
    return subprocess.run([*command(), *args], env=account_env(), cwd=cwd,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=15,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _project_for_folder(work, preferred):
    # agy writes raw file://C:/... URIs on Windows. Other clients also use escaped file:/// URIs.
    uris = {os.path.normcase(uri.rstrip("/")) for uri in ("file://" + work.as_posix(), work.as_uri())}
    files = (Path.home() / ".gemini/config/projects").glob("*.json")
    for file in sorted(files, key=lambda p: (p.stem != preferred, p.name)):
        try:
            project = json.loads(file.read_text("utf-8-sig"))
            resources = project["projectResources"]["resources"]
            if project["id"] == file.stem and len(resources) == 1:
                uri = resources[0].get("folderUri", "")
                if isinstance(uri, str) and os.path.normcase(uri.rstrip("/")) in uris:
                    return file.stem
        except (KeyError, IndexError, AttributeError, TypeError, ValueError, OSError):
            continue


def ensure_project(work, preferred=None):
    work = work.resolve(strict=True)
    with _project_lock:
        existing = _project_for_folder(work, preferred)
        if existing:
            return existing
        # This built-in command initializes the native project without submitting a model turn.
        try:
            result = _probe("--new-project", "--print", "/help", "--output-format", "json", cwd=work)
        except subprocess.SubprocessError as exc:
            raise ValueError("Antigravity 建立本机项目超时，请重试同步。") from exc
        native = _project_for_folder(work, preferred)
        if result.returncode or not native:
            raise ValueError("Antigravity 未能登记此工作目录，请检查 CLI 后重试同步。")
        return native


def quota():
    """The native /usage command makes no model turn. Publish quota, never credentials."""
    try:
        result = _probe("--print", "/usage", "--output-format", "json")
        try:
            body = json.loads(result.stdout)
        except ValueError:
            body = {}
        cmd = body.get("command") or {}
        if result.returncode == 0 and body.get("status") == "SUCCESS" and cmd.get("name") == "usage":
            groups = []
            for group in (cmd.get("data") or {}).get("groups", []):
                limits = {b["window"]: b["remaining_fraction"] for b in group.get("buckets", [])
                          if b.get("window") in ("weekly", "5h") and type(b.get("remaining_fraction")) in (int, float)}
                if limits:
                    summary = " · ".join(f"{label}剩余 {limits[key]:.0%}" for key, label in
                                         (("weekly", "周额度"), ("5h", "五小时额度")) if key in limits)
                    groups.append((group.get("name") or "Antigravity", min(limits.values()) > 0, summary))
            if groups:
                detail = groups[0][2] if len(groups) == 1 else "；".join(f"{name} {summary}" for name, _, summary in groups)
                return "logged_in", ("ready" if any(available for _, available, _ in groups) else "blocked"), detail
        error = str(body.get("error") or result.stdout) + " " + result.stderr
        if re.search(r"authentication (?:is )?required|(?:log|sign)[ -]?in required|not (?:logged|signed) in|please (?:log|sign) in|unauthenticated|\b401\b", error, re.I):
            return "needs_login", "unchecked", "请登录 Antigravity。"
    except FileNotFoundError:
        return "missing", "unchecked", "请先安装 Google Antigravity CLI（agy）。"
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return "unknown", "unknown", "暂未取得 Antigravity 额度，可重新检查。"


def can_dispatch(login, access, installed, pending):
    """An inconclusive /usage is advisory. The native client still enforces access."""
    return bool(installed and not pending and (
        login in ("logged_in", "configured") and access == "ready" or
        login in ("logged_in", "unknown") and access == "unknown"
    ))


EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def selection(model, effort, models):
    base, _, level = model.rpartition("-")
    if model not in models and level in models.get(base, {}):
        return base, level if effort == "auto" else effort
    return model, effort


def turn_selection(model, effort, models, default=None):
    """A cold directory is not evidence that a saved native model was removed."""
    if model in (None, "auto"):
        model = default
    if model is not None:
        if not isinstance(model, str) or not re.fullmatch(r"[\w][\w./:-]{0,149}", model, re.ASCII):
            raise ValueError("Antigravity 模型 ID 无效")
        model, effort = selection(model, effort, models)
        if models and model not in models:
            raise ValueError("请从该 Antigravity 账号的扫描结果选择模型。")
    if effort == "auto":
        return model, None
    if not models and model and effort in EFFORTS:
        return model, effort
    if not isinstance(effort, str) or effort not in models.get(model, {}):
        raise ValueError("该 Antigravity 模型未声明此强度")
    return model, models[model][effort]


def model_catalog():
    models = {}
    default = None
    try:
        result = _probe("models")
        if result.returncode:
            return models, default
        tabular = "\t" in result.stdout
        for line in result.stdout.splitlines():
            model, separator, _ = line.strip().partition("\t")
            if (tabular and not separator or model.casefold() in ("id", "model", "models")
                    or not re.fullmatch(r"[\w][\w./:-]{0,149}", model, re.ASCII) or model.endswith(":")):
                continue
            family, _, effort = model.rpartition("-")
            if effort in EFFORTS:
                models.setdefault(family, {})[effort] = effort
            else:
                models.setdefault(model, {})
        result = _probe("--print", "/model", "--output-format", "json")
        if not result.returncode:
            reply = json.loads(result.stdout)
            if reply.get("status") == "SUCCESS":
                selected = reply["command"]["data"]["id"]
                family, _, effort = selected.rpartition("-")
                if selected in models or effort in models.get(family, {}):
                    default = selected
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return models, default


def _version():
    for _ in range(2):
        try:
            result = _probe("--version")
        except OSError as exc:
            code = getattr(exc, "winerror", None)
        except subprocess.SubprocessError:
            return None
        else:
            if result.returncode == 0:
                return result.stdout.strip() or None
            code = result.returncode
        # Windows may close the launcher's pipe before this read-only probe starts.
        if code is None or (code & 0xffffffff) not in (232, 0x800700e8):
            break
    return None


def _installed_version(path):
    try:
        stat = Path(path).stat()
    except OSError:
        return _version()
    key = (path, stat.st_mtime_ns, stat.st_size)
    with _version_lock:
        if key not in _version_cache:
            version = _version()
            if version is None:
                return None
            _version_cache.clear()
            _version_cache[key] = version
        return _version_cache[key]


def inspect():
    path = launcher()
    info = dict(runner="gemini", path=path[0] if path else None, installed=bool(path), version=None,
                model_source="antigravity", models={}, default_model=None, login="unknown")
    info["version"] = _installed_version(path[0]) if path else None
    info["login"], info["cli_status"], info["cli_detail"] = quota()
    if info["login"] == "logged_in":
        info["models"], info["default_model"] = model_catalog()
    return info
