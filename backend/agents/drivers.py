"""Run a cancellable native CLI turn, retaining its explicit terminal event."""

import ctypes
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable

from backend import ROOT
from backend.paths import RUNTIME, file_reference, resolved_folder
from backend.room_context import LIBRARY_COMMAND
from backend.agents import antigravity, cli_paths, skill_reader, workflow_tools

NAMES = {"gemini": "gemini", "claude": "claude", "gpt": "codex"}
CODEX_TOOLS = {"command_execution", "file_change", "mcp_tool_call", "web_search", "collab_agent_tool_call",
               "dynamic_tool_call", "image_view", "image_generation", "sleep"}
SHELL_TOOLS = {"bash", "powershell", "command_execution", "run_shell_command", "run_command", "exec_command", "execute"}
# Codex on Windows may report a literal PowerShell read as an unclassified shell command.
_POWERSHELL = re.compile(
    r'^(?:"(?:[^"\r\n]*[\\/])?(?:powershell|pwsh)(?:\.exe)?"|(?:powershell|pwsh)(?:\.exe)?)'
    r'(?:\s+-(?:NoProfile|NonInteractive|NoLogo))*\s+-Command\s+', re.I)
_READ_OPTION = r"-(?:Raw|Encoding\s+[\w-]+|(?:TotalCount|Tail|First|Last)\s+[1-9]\d*)"
_READ_PATH = r"""(?:'(?:[^']|'')+'|"[^"]+"|(?![-@])[\w.:/\\+@-]+)"""
_GET_CONTENT = re.compile(
    rf"Get-Content\s+(?:{_READ_OPTION}\s+)*(?:(-LiteralPath|-Path)\s+)?"
    rf"({_READ_PATH}(?:\s*,\s*{_READ_PATH})*)(?:\s+{_READ_OPTION})*\s*", re.I)
PACKAGES = {
    "gemini": "@google/gemini-cli",
    "claude": "@anthropic-ai/claude-code",
    "gpt": "@openai/codex",
}


def _windows_store_codex():
    # The desktop app's CLI need not be on the PATH of a normal PowerShell window.
    import winreg

    key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    candidates = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as packages:
            for i in range(winreg.QueryInfoKey(packages)[0]):
                name = winreg.EnumKey(packages, i)
                package = re.fullmatch(r"OpenAI\.Codex_([\d.]+)_[^_]+__2p2nqsd0c76g0", name, re.I)
                if package:
                    try:
                        with winreg.OpenKey(packages, name) as entry:
                            root = winreg.QueryValueEx(entry, "PackageRootFolder")[0]
                        runtime = Path(root) / "app" / "resources" / "codex.exe"
                        if runtime.is_file():
                            candidates.append((tuple(map(int, package[1].split("."))), str(runtime)))
                    except (OSError, ValueError):
                        continue
    except OSError:
        pass
    return max(candidates)[1] if candidates else None


def _npm_entry(modules, actor):
    package = modules / PACKAGES[actor]
    try:
        manifest = json.loads((package / "package.json").read_text("utf-8"))
        entry = manifest["bin"]
        if manifest.get("name", PACKAGES[actor]) != PACKAGES[actor]:
            return None
        if isinstance(entry, dict):
            entry = entry[NAMES[actor]]
        target = (package / entry).resolve()
        if target.is_relative_to(package.resolve()) and target.is_file():
            return target
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass


def _launcher(actor, *, standalone=False):
    name = NAMES[actor]
    if actor == "gpt" and not standalone:
        # A global npm shim can precede the Codex desktop runtime and expose an older catalog.
        runtime = Path(os.getenv("CODEX_APP_RUNTIME_CLI_PATH") or "")
        if (runtime.is_absolute() and runtime.is_file() and os.access(runtime, os.X_OK)
                and (os.name == "nt" or runtime.suffix.lower() != ".exe")):
            return [str(runtime)]
        if os.name == "nt" and (native := _windows_store_codex() or cli_paths.which("codex.exe")):
            return [native]
    command = cli_paths.which(name)
    if not command and actor == "gpt" and not standalone and sys.platform == "darwin":
        for folder in (Path.home() / "Applications", Path("/Applications")):
            runtime = folder / "Codex.app/Contents/Resources/codex"
            if runtime.is_file() and os.access(runtime, os.X_OK):
                return [str(runtime)]
    roots = [ROOT / RUNTIME / "node_modules", ROOT / "node_modules"]
    # Execute npm's JS entry point directly. Windows command shims invoke cmd.exe.
    if command:
        path = Path(command)
        if (path.suffix.lower() not in (".cmd", ".bat", ".ps1")
                and not (standalone and "windowsapps" in str(path).lower())):
            return [str(path)]
        roots += [path.parent / "node_modules", path.parent.parent]
    for modules in roots:
        if (target := _npm_entry(modules, actor)) and (node := cli_paths.which("node")):
            return [node, str(target)]
    return []


def availability():
    return {actor: {"available": bool(_launcher(actor))} for actor in NAMES}


def gemini_home():
    return Path(os.environ.get("GEMINI_CLI_HOME") or Path.home()) / ".gemini"


def gemini_settings():
    path = gemini_home() / "settings.json"
    if not path.is_file():
        return {}
    # The native settings writer preserves JSONC comments and trailing commas.
    raw = path.read_text("utf-8-sig")
    quoted = r'"(?:\\.|[^"\\])*"'
    raw = re.sub(quoted + r'|//[^\r\n]*|/\*[\s\S]*?\*/',
                 lambda m: m[0] if m[0].startswith('"') else " ", raw)
    return json.loads(re.sub(quoted + r'|,(?=\s*[}\]])', lambda m: "" if m[0] == "," else m[0], raw))


def gemini_auth_method():
    home = gemini_home()
    settings = gemini_settings()
    selected = settings.get("security", {}).get("auth", {}).get("selectedType")
    if selected:
        return selected
    if os.getenv("GOOGLE_GENAI_USE_GCA") == "true":
        return "oauth-personal"
    if os.getenv("GOOGLE_GENAI_USE_VERTEXAI") == "true":
        return "vertex-ai"
    if os.getenv("GOOGLE_GEMINI_BASE_URL"):
        return "gateway"
    if os.getenv("GEMINI_API_KEY"):
        return "gemini-api-key"
    if os.getenv("CLOUD_SHELL") == "true" or os.getenv("GEMINI_CLI_USE_COMPUTE_ADC") == "true":
        return "compute-default-credentials"
    # The OAuth callback saves tokens before Code Assist onboarding saves selectedType.
    if (home / "oauth_creds.json").is_file() or os.getenv("GEMINI_FORCE_ENCRYPTED_FILE_STORAGE") == "true":
        return "oauth-personal"
    return None


def claude_servers(servers):
    return {
        name: dict(config, type="http") if "url" in config else config
        for name, config in servers.items()
    }


def gemini_preset(model, effort):
    name = f"workbench-{model}-{effort}"
    thinking = (
        {"thinkingBudget": effort}
        if isinstance(effort, int)
        else {"thinkingLevel": effort}
    )
    return name, {
        "extends": model,
        "modelConfig": {
            "model": model,
            "generateContentConfig": {"thinkingConfig": thinking},
        },
    }


def _args(actor, role, session_id, config_dir, settings=None, *, persistent=False):
    settings = settings or {}
    account = actor == "gemini" and settings.get("connection_mode") == "account"
    native = settings.get("native_permissions") or {}
    mode = native.get("mode")
    args = antigravity.command(chat=True, mode=mode) if account else _launcher(actor)
    if not args:
        raise RuntimeError(f"找不到 {NAMES[actor]} CLI。请先安装该运行器。")
    if session_id and not re.fullmatch(r"[0-9a-fA-F-]{36}", session_id):
        raise ValueError("会话 ID 格式异常，已取消本次投递。")
    model, effort, servers = settings.get("model"), settings.get("native_effort"), settings.get("mcp_servers")
    if mode and not account:
        if actor == "claude":
            args += ["--permission-mode", mode]
        elif actor == "gemini":
            args += ["--approval-mode", mode]
        elif not persistent:
            args += ["-c", "sandbox_mode=" + json.dumps(mode)]
    if actor == "gpt" and not persistent and native.get("approval"):
        args += ["-c", "approval_policy=" + json.dumps(native["approval"])]
    if actor == "gpt" and not persistent and native.get("reviewer"):
        args += ["-c", "approvals_reviewer=" + json.dumps(native["reviewer"])]
    if account:
        if not persistent:
            args += ["--input-format", "stream-json", "--output-format", "stream-json"]
            if session_id:
                args += ["--conversation", session_id]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
    elif actor == "gemini":
        if persistent:
            args += ["--acp"]
        else:
            args += ["--output-format", "stream-json", "--prompt", "请阅读标准输入中的消息。"]
            if session_id:
                args += ["--resume", session_id]
        if settings.get("extension"):
            args += ["--extensions", settings["extension"]]
        if model:
            args += ["--model", gemini_preset(model, effort)[0] if effort else model]
    elif actor == "claude":
        args += ["--print", "--verbose", "--output-format", "stream-json"]
        if native.get("service_tier") in ("fast", "standard") and not settings.get("borrow_url"):
            # --settings only affects this invocation, including --resume.
            options = {"fastMode": native["service_tier"] == "fast"}
            if "--settings" in args:
                index = args.index("--settings") + 1
                args[index] = json.dumps({**json.loads(args[index]), **options})
            else:
                args += ["--settings", json.dumps(options)]
        if persistent:
            args += ["--input-format", "stream-json", "--permission-prompt-tool", "stdio"]
        if session_id:
            args += ["--resume", session_id]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if reader := settings.get("skill_server"):
            servers = {**(servers or {}), skill_reader.SERVER: reader}
        if workflow := settings.get("workflow_server"):
            servers = {**(servers or {}), workflow_tools.SERVER: workflow}
        if servers:
            args += ["--mcp-config", json.dumps({"mcpServers": claude_servers(servers)})]
    else:
        if settings.get("profile"):
            args += ["--profile", settings["profile"]]
        env = settings.get("process_env", {})
        if env.get("CODEX_SQLITE_HOME") and env["CODEX_SQLITE_HOME"] == env.get("CODEX_HOME"):
            args += ["-c", "sqlite_home=" + json.dumps(env["CODEX_SQLITE_HOME"], ensure_ascii=False)]
        if url := settings.get("borrow_url"):
            args += ["-c", 'model_provider="room_gateway"', "-c", 'model_providers.room_gateway.name="Room gateway"',
                     "-c", "model_providers.room_gateway.base_url=" + json.dumps(url), "-c", 'model_providers.room_gateway.wire_api="responses"',
                     "-c", 'model_providers.room_gateway.env_key="ROOM_PROVIDER_KEY"']
        if not persistent:
            args += ["exec"]
            if session_id:
                args += ["resume"]
            args += ["--skip-git-repo-check", "--json"]
        if model and not persistent:
            args += ["--model", model]
        if effort:
            args += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        for name, config in (servers or {}).items():
            for key, value in config.items():
                args += ["-c", f"mcp_servers.{name}.{key}=" + json.dumps(value, ensure_ascii=False)]
        if persistent:
            return args + ["app-server", "--listen", "stdio://"]
        if session_id:
            args += [session_id]
        args += ["-"]
    return args


def _diagnostic(value, *, limit=900, multiline=False):
    if isinstance(value, dict):
        value = value.get("message") or value.get("type") or value.get("code")
    if not isinstance(value, str):
        return ""
    value = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", value)
    value = re.sub(
        r"""(?ix)((?:[\w-]*(?:api[_-]?key|token|password|secret)|authorization|cookie|signature)["']?
                  (?:[ \t]*[:=][ \t]*|[ \t]+))
             (?:"[^"\r\n]*"|'[^'\r\n]*'|(?:bearer|basic)[ \t]+[^\s"',;&}]+|[^\s"',;&}]+)""",
        r"\1[已隐藏]", value,
    )
    value = re.sub(r"(?i)\b(bearer|basic)[ \t]+[^\s,'\"]+", r"\1 [已隐藏]", value)
    value = re.sub(r"(?:sk-|AIza|ya29\.|gh[pousr]_|wb-file-)[A-Za-z0-9_.-]{8,}", "[已隐藏]", value)
    if multiline:
        value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()
        return value if len(value) <= limit else value[:limit] + "…"
    return " ".join(value.split())[:limit]


def _error_rank(detail):
    if not detail:
        return 0
    if re.search(r"\b(401|402|403|429)\b|unauthori[sz]ed|authentication|not logged in|choose.*auth|please set.*auth|quota|billing|rate limit", detail, re.I):
        return 3
    if re.search(r"warn(?:ing)?\b|cleanup|retrying|reconnecting", detail, re.I):
        return 1
    return 2


def file_read_tool(name):
    return isinstance(name, str) and name.lower() in {"read", "read_file", "readfile", "view_file"}


def input_paths(inputs):
    if not isinstance(inputs, dict):
        return []
    keys = ("file_path", "path", "filePath", "TargetFile", "AbsolutePath", "absolute_path", "Path",
            "absolutePath", "fileUri", "file_uri")
    return [inputs[k] for k in keys if isinstance(inputs.get(k), str) and inputs[k]]


def read_succeeded(status, exit_code=None):
    return str(status).lower() in ("completed", "success", "done", "返回") and (
        exit_code is None or type(exit_code) is int and exit_code == 0)


def workflow_tool_status(status):
    if read_succeeded(status):
        return "completed"
    value = str(status).lower()
    if value in ("denied", "declined"):
        return "denied"
    if value in ("failed", "error", "interrupted", "cancelled", "canceled", "失败"):
        return "failed"
    if value in ("pending", "started", "running", "in_progress", "inprogress", "active", "调用"):
        return "started"
    return None


def _powershell_reads(command):
    """Recognize a single literal Get-Content invocation, never evaluate shell text."""
    if re.search(r"[;&<>$`{}()\r\n]", command):
        return []
    command = command.strip()
    if wrapper := _POWERSHELL.match(command):
        command = command[wrapper.end():]
        if command and command[0] in "\"'" and command[-1] == command[0]:
            command = command[1:-1].strip()
    source, *filters = command.split("|")
    if any(not re.fullmatch(r"\s*Select-(?:String|Object)\s+.+", f, re.I) for f in filters):
        return []
    if not (reader := _GET_CONTENT.fullmatch(source)):
        return []
    literal = (reader[1] or "").lower() == "-literalpath"
    paths = []
    for path in re.findall(_READ_PATH, reader[2]):
        if path[0] == "'":
            path = path[1:-1].replace("''", "'")
        elif path[0] == '"':
            path = path[1:-1]
        if not literal and re.search(r"[*?\[\]]", path):
            return []
        paths.append(path)
    return paths


def command_reads(command, actions):
    if isinstance(actions, list):
        reads = [a["path"] for a in actions if isinstance(a, dict) and a.get("type") == "read"
                 and isinstance(a.get("path"), str)]
        if reads:
            return reads
    if not isinstance(command, str):
        return []
    if not command.startswith("cat "):
        return _powershell_reads(command)
    # Only a literal cat invocation can stand in for a native read action.
    if re.search(r"""[;&|<>$`*?\[\]{}~\\#\r\n]""", command):
        return []
    try:
        paths = shlex.split(command)[1:]
    except ValueError:
        return []
    if paths[:1] == ["--"]:
        paths = paths[1:]
    return paths if paths and all(p and not p.startswith("-") for p in paths) else []


def codex_tool_status(item):
    exit_code = item.get("exitCode", item.get("exit_code"))
    status = item.get("status")
    if status is None:
        statusless = item["type"] in ("imageView", "image_view", "webSearch", "web_search", "sleep")
        status = "completed" if statusless or type(exit_code) is int else "unknown"
    result = item.get("result")
    if item.get("success") is False or item.get("failure") or item.get("error") or isinstance(result, dict) and result.get("isError") or (
            read_succeeded(status) and not read_succeeded(status, exit_code)):
        return "failed"
    return status


class Turn:
    def __init__(self, actor, role, cwd, notify, account=False, *, workflow=False):
        self.actor = actor
        self.role = role
        self.cwd = resolved_folder(cwd)
        self.notify = notify
        self.session = None
        self.model = None
        self.text = ""
        self.error = ""
        self.completed = False
        self.tools = {}
        self.read_requests = {}
        self.tool_paths = {}
        self.pending_details = {}
        self.finished_tools = set()
        self.workflow = workflow
        self.account = account
        self._streamed_prefix = ""

    def failure(self, detail, terminal=False):
        detail = _diagnostic(detail)
        if detail and (_error_rank(detail) > _error_rank(self.error) or
                       (terminal and _error_rank(detail) == _error_rank(self.error))):
            self.error = detail

    def _emit_stream_chunk(self, chunk, cumulative=False):
        if not isinstance(chunk, str) or not chunk:
            return
        if cumulative:
            if chunk.startswith(self._streamed_prefix):
                chunk = chunk[len(self._streamed_prefix):]
            self._streamed_prefix += chunk
        if chunk:
            self.notify("delta", chunk)

    def append_text(self, chunk):
        if isinstance(chunk, str) and chunk:
            self.text += chunk
            self.notify("delta", chunk)

    def public(self, text, terminal=False):
        if not isinstance(text, str) or not text.strip():
            return
        text = text.strip()
        final_line = text.splitlines()[-1].strip()
        if (LIBRARY_COMMAND.fullmatch(final_line) or skill_reader.REQUEST.fullmatch(final_line)
                or re.fullmatch(r"\[\[(?:READ_MESSAGE\s+\d+\s+\d+|LIST_MESSAGES\s+\d+)\]\]", final_line)):
            self.text = final_line
            return
        if terminal:
            aggregate = " " + " ".join(self.text.split())
            if aggregate.endswith(" " + " ".join(text.split())):
                return
        if self.text != text and not self.text.endswith("\n\n" + text):
            sep = "\n\n" if self.text else ""
            self.text = (self.text + sep + text).strip()
            if not terminal and not re.fullmatch(
                r"\[\[(?:ASK_USER|IMPLEMENTED|APPROVED|CHANGES_REQUESTED|PLAN_READY|CONSENSUS|DEBATE_MORE|STANCE:[^\]]+|SCOPE:[^\]]+)\]\]",
                text,
            ):
                self.notify("delta", sep + text)

    def project_path(self, raw):
        try:
            path, *_ = file_reference(self.cwd, raw)
            return path.relative_to(self.cwd).as_posix()
        except (OSError, ValueError, RuntimeError):
            return None

    def tool(self, name, status, paths=(), *, call_id=None, inputs=None, output=None, exit_code=None, shell=False,
             title=None, local_read=False, command_actions=None):
        inputs = inputs if isinstance(inputs, dict) else {}
        call_id = call_id if isinstance(call_id, str) and call_id else None
        if call_id in self.finished_tools:
            if workflow_tool_status(status) != "started":
                return
            self.finished_tools.discard(call_id)
        previous = self.pending_details.get(call_id, {})
        label = re.sub(r"[^\w.:-]", "", str(name or previous.get("name") or "tool"))[:80]
        if read_succeeded(status) and not read_succeeded(status, exit_code):
            status = "failed"
        state = workflow_tool_status(status)
        terminal = state in ("completed", "failed", "denied")
        relative = []
        targets = [*paths, *input_paths(inputs)]
        for raw in targets:
            path = self.project_path(raw)
            if path and path != "." and path not in relative:
                relative.append(path)
        command = inputs.get("command") or inputs.get("cmd") or inputs.get("CommandLine")
        cwd = inputs.get("cwd") or inputs.get("dir_path") or inputs.get("Cwd") or inputs.get("workdir")
        shell = shell or label.lower() in SHELL_TOOLS
        if self.role in ("review", "direct_review"):
            reads = list(self.read_requests.get(call_id, ()))
            if local_read:
                reads.extend(relative)
            if shell and (cwd is None or isinstance(cwd, str)):
                for raw in command_reads(command, command_actions):
                    if not raw.startswith(("//", "\\\\")) and (path := self.project_path(str(self.cwd / (cwd or ".") / raw))):
                        reads.append(path)
            reads = list(dict.fromkeys(reads))
            if read_succeeded(status, exit_code):
                for path in reads:
                    self.record_read(path)
                    if path not in relative:
                        relative.append(path)
            if terminal:
                self.read_requests.pop(call_id, None)
            elif call_id and reads:
                self.read_requests[call_id] = reads
        receipt = dict(previous, name=label, status=status, paths=list(dict.fromkeys([*previous.get("paths", ()), *relative])))
        if call_id:
            receipt["call_id"] = call_id[:256]
        if isinstance(title, str) and title and title != name:
            receipt["title"] = _diagnostic(title, limit=512)
        if isinstance(command, list):
            command = json.dumps(command, ensure_ascii=False)
        if isinstance(command, str) and command:
            receipt["command"] = _diagnostic(command, limit=4096, multiline=True)
        if isinstance(cwd, str) and cwd:
            receipt["cwd"] = _diagnostic(cwd, limit=512, multiline=True)
        arguments = {key: _diagnostic(str(inputs[key]), limit=512) for key in
                     ("query", "pattern", "glob", "url", "offset", "limit", "server", "subagent_type", "description")
                     if isinstance(inputs.get(key), (str, int)) and inputs[key] != ""}
        if arguments:
            receipt["arguments"] = arguments
        if type(exit_code) is int:
            receipt["exit_code"] = exit_code
        if call_id:
            if terminal:
                self.pending_details.pop(call_id, None)
                self.finished_tools.add(call_id)
            else:
                self.pending_details[call_id] = receipt.copy()
        if shell or "command" in receipt:
            if isinstance(output, dict):
                output = output.get("output") or output.get("stdout") or output.get("stderr")
            if isinstance(output, list):
                blocks = [part.get("content", part) for part in output if isinstance(part, dict)]
                output = "\n".join(part["text"] for part in blocks if isinstance(part, dict) and
                                   part.get("type") == "text" and isinstance(part.get("text"), str))
            if isinstance(output, str) and output:
                receipt["output"] = _diagnostic(output, limit=3072, multiline=True)
        self.notify("tool", receipt)
        if self.workflow and call_id and state:
            self.notify("workflow_tool", dict(name=label, status=state, call_id=call_id, paths=receipt["paths"]))

    def record_read(self, filename):
        if self.role not in ("review", "direct_review") or not isinstance(filename, str) or not filename:
            return
        try:
            path = (self.cwd / filename).resolve()
            if path.is_relative_to(self.cwd) and path.is_file():
                self.notify("read", path.relative_to(self.cwd).as_posix())
        except (OSError, ValueError):
            return

    def receive(self, e):
        if e.get("type") in ("result", "turn.completed") and isinstance(e.get("usage"), dict):
            self.notify("usage",e["usage"])
        if self.account:
            event = e.get("event")
            payload = e.get("result") or {}
            sid = e.get("conversation_id") if event == "init" else payload.get("conversation_id")
            if sid and event in ("init", "result"):
                if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", sid) or (self.session and sid != self.session):
                    raise ValueError("Antigravity 返回了异常的会话 ID。")
                self.session = sid
            if event == "result":
                self.completed = payload.get("status") == "SUCCESS"
                if self.completed:
                    self.public(payload.get("response"), terminal=True)
                else:
                    self.failure(payload.get("error") or "Antigravity 返回失败状态", terminal=True)
            elif event == "step_update":
                step = e.get("step_update") or {}
                stype = str(step.get("step_type") or "").lower()
                if stype == "tool" and step.get("tool_name"):
                    params = (step.get("tool_info") or {}).get("parameters") or {}
                    paths = [params.get(k) for k in ("Path","TargetFile","AbsolutePath","file_path")] if isinstance(params, dict) else []
                    info = step.get("tool_info") or {}
                    self.tool(step["tool_name"], "failed" if info.get("error") else step.get("state", "调用"), paths,
                              call_id=step.get("tool_call_id") or info.get("id"), inputs=params,
                              output=info.get("output") or info.get("result"), exit_code=info.get("exit_code"),
                              local_read=file_read_tool(step["tool_name"]))
                elif stype in ("text", "message", "assistant", "response", "commentary", "planner_response", "output"):
                    if isinstance(step.get("delta"), str) and step["delta"]:
                        self._emit_stream_chunk(step["delta"], cumulative=False)
                    else:
                        text = step.get("text") or step.get("content") or step.get("message")
                        if isinstance(text, str) and text.strip():
                            self._emit_stream_chunk(text, cumulative=True)
            elif event in ("delta", "text_delta", "content_delta", "message"):
                chunk = e.get("delta") or e.get("text") or e.get("content") or e.get("message")
                if isinstance(chunk, str) and chunk:
                    self._emit_stream_chunk(chunk, cumulative=False)
            return
        kind = e.get("type")
        model = None
        if self.actor == "gemini" and kind == "result":
            # init.model is the selection. Terminal usage names the model that produced tokens.
            used = [
                name
                for name, stats in (e.get("stats") or {}).get("models", {}).items()
                if stats.get("output_tokens", 0) > 0
            ]
            if len(used) == 1:
                model = used[0]
                self.notify("usage",e["stats"]["models"][model])
        elif (
            self.actor == "claude"
            and kind == "assistant"
            and not e.get("parent_tool_use_id")
        ):
            model = e.get("message", {}).get("model")
        if (
            isinstance(model, str)
            and model != self.model
            and re.fullmatch(r"[\w][\w./:-]{0,149}", model, re.ASCII)
        ):
            self.model = model
            self.notify("model", model)
        if self.actor == "gemini":
            if kind == "init":
                self.session = e.get("session_id")
            elif kind == "message" and e.get("role") == "assistant":
                self.append_text(e.get("content"))
            elif kind == "tool_use":
                self.tool(e.get("tool_name"), "调用", call_id=e.get("tool_id"), inputs=e.get("parameters"),
                          local_read=file_read_tool(e.get("tool_name")))
            elif kind == "tool_result":
                self.tool(
                    None, "error" if e.get("error") else e.get("status", "unknown"),
                    call_id=e.get("tool_id"), output=e.get("output") or e.get("error"), exit_code=e.get("exit_code"),
                )
            elif kind == "error" and e.get("severity") != "warning":
                self.failure(e.get("message"))
            elif kind == "result":
                self.completed = e.get("status") == "success"
                if not self.completed:
                    self.failure(e.get("error") or "Gemini 返回失败状态", terminal=True)
        elif self.actor == "claude":
            if e.get("session_id"):
                self.session = e["session_id"]
            if kind in ("assistant", "user"):
                message = e.get("message", {})
                for block in message.get("content", []):
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        self.tool(block.get("name"), "调用", call_id=block.get("id"), inputs=block.get("input"),
                                  local_read=file_read_tool(block.get("name")))
                    elif block.get("type") == "tool_result":
                        tool_id = block.get("tool_use_id")
                        self.tool(
                            None, "失败" if block.get("is_error") else "返回", call_id=tool_id, output=block.get("content"),
                        )
                    elif block.get("type") == "text":
                        if e.get("error"):
                            self.failure(block.get("text"))
                        elif kind == "assistant":
                            self.public(block.get("text"))
            elif kind == "system" and e.get("subtype") == "compact_boundary":
                self.notify("progress", "Claude 已压缩原生会话上下文")
            elif kind == "result":
                self.completed = e.get("subtype") == "success" and not e.get("is_error")
                if self.completed:
                    self.public(e.get("result"), terminal=True)
                else:
                    errors = e.get("errors") or []
                    self.failure(
                        e.get("result") or (errors[0] if errors else e.get("subtype")),
                        terminal=True,
                    )
        else:
            if kind == "thread.started":
                self.session = e.get("thread_id")
            elif kind in ("item.started", "item.completed"):
                item = e.get("item", {})
                item_type = item.get("type")
                if item_type == "agent_message" and kind == "item.completed":
                    self.public(item.get("text"))
                elif item_type in CODEX_TOOLS:
                    arguments = item.get("arguments") or item.get("action") or {}
                    inputs = {**item, **arguments} if isinstance(arguments, dict) else item
                    paths = [change.get("path") for change in item.get("changes", []) if isinstance(change, dict)]
                    if item_type == "image_generation" and item.get("savedPath"):
                        paths.append(item["savedPath"])
                    exit_code = item.get("exitCode", item.get("exit_code"))
                    self.tool(
                        item.get("tool") or item_type,
                        (
                            "调用"
                            if kind == "item.started"
                            else codex_tool_status(item)
                        ),
                        paths, call_id=item.get("id"), inputs=inputs,
                        output=item.get("aggregated_output"), exit_code=exit_code,
                        shell=item_type == "command_execution", local_read=item_type == "image_view",
                        command_actions=item.get("commandActions") or item.get("command_actions"),
                    )
                    if item_type == "command_execution" and "app runtime provisioning service is unavailable" in str(item.get("aggregated_output", "")):
                        self.notify("tool", "Codex 桌面命令服务不可用，命令未启动。恢复该客户端的终端服务后可重试本步。")
                elif item_type == "context_compaction":
                    self.notify("progress", "Codex 上下文压缩 · " + kind)
            elif kind in ("error", "turn.failed"):
                self.failure(e.get("error") or e.get("message"), terminal=kind == "turn.failed")
            elif kind == "turn.completed":
                self.completed = True


class ProcessExitUnknown(RuntimeError):
    """The driver could not verify that its owned processes exited."""

    def __init__(self, message, tree=None):
        super().__init__(message)
        self.tree = tree


def boot_id():
    if os.name == "nt":
        info = ctypes.create_string_buffer(64)
        if ctypes.windll.ntdll.NtQuerySystemInformation(90, info, len(info), None) == 0:
            return info.raw[:16].hex()  # SYSTEM_BOOT_ENVIRONMENT_INFORMATION.BootIdentifier
    else:
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            pass
    return None


def tree_exited(tree):
    """A dead parent PID alone cannot establish that its children have exited."""
    if tree.get("boot") and (current := boot_id()) and current != tree["boot"]:
        return True
    if os.name == "nt" and tree.get("job"):
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.OpenJobObjectW.restype = wintypes.HANDLE
        handle = kernel.OpenJobObjectW(4, False, tree["job"])  # JOB_OBJECT_QUERY
        if not handle:
            return ctypes.get_last_error() == 2  # A job is destroyed after its last process and handle are gone.
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
    elif os.name != "nt" and type(tree.get("pgid")) is int and tree["pgid"] > 0:
        try:
            os.killpg(tree["pgid"], 0)
            return Path("/proc/self/stat").exists() and not _live_group_members(tree["pgid"])
        except ProcessLookupError:
            return True
        except OSError:
            pass
    return False


# A writer must join its Windows job before it can spawn a child.
SUSPENDED = 0x00000004 if os.name == "nt" else 0


def _resume_main_thread(kernel, pid):
    from ctypes import wintypes

    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    entry = (wintypes.DWORD * 7)()  # THREADENTRY32: size, usage, thread ID, owner PID, priorities, flags
    entry[0] = ctypes.sizeof(entry)
    kernel.Thread32First.argtypes = kernel.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    snapshot = kernel.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        found = kernel.Thread32First(snapshot, entry)
        while found and entry[3] != pid:
            found = kernel.Thread32Next(snapshot, entry)
        if not found:
            raise ctypes.WinError(ctypes.get_last_error())
        thread = kernel.OpenThread(2, False, entry[2])  # THREAD_SUSPEND_RESUME
        if not thread:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel.ResumeThread(thread) == 0xffffffff:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(thread)
    finally:
        kernel.CloseHandle(snapshot)


def _stop_windows_job(kernel, job, limits):
    from ctypes import wintypes

    # Close admission before taking the snapshot. No later child can acquire the directory.
    ctypes.c_uint32.from_buffer(limits, 16).value = 0x2008  # KILL_ON_JOB_CLOSE | ACTIVE_PROCESS, limit 0
    if not kernel.SetInformationJobObject(job, 9, limits, len(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    capacity = 16
    while True:
        buf = ctypes.create_string_buffer(8 + capacity * ctypes.sizeof(ctypes.c_size_t))
        if kernel.QueryInformationJobObject(job, 3, buf, len(buf), None):  # JobObjectBasicProcessIdList
            break
        if ctypes.get_last_error() != 234:  # ERROR_MORE_DATA
            raise ctypes.WinError(ctypes.get_last_error())
        capacity *= 2
    count = ctypes.c_uint32.from_buffer(buf, 4).value
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    handles = []
    with ExitStack() as cleanup:
        for pid in (ctypes.c_size_t * count).from_buffer(buf, 8):
            handle = kernel.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
            if not handle:
                if ctypes.get_last_error() == 87:  # PID exited before OpenProcess
                    continue
                raise ctypes.WinError(ctypes.get_last_error())
            cleanup.callback(kernel.CloseHandle, handle)
            owned = wintypes.BOOL()
            if not kernel.IsProcessInJob(handle, job, ctypes.byref(owned)):
                raise ctypes.WinError(ctypes.get_last_error())
            if owned.value:
                handles.append(handle)
        if not kernel.TerminateJobObject(job, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        for handle in handles:
            if kernel.WaitForSingleObject(handle, 0xffffffff) != 0:
                raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _process_tree(proc, *, suspended=False):
    """The Windows job closes with its owner, including after a server crash."""
    job = None
    tree = {"boot": boot_id()}
    try:
        if os.name == "nt":
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE,
                wintypes.HANDLE,
            ]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                         wintypes.DWORD, ctypes.c_void_p]
            tree["job"] = "Global\\agent-workbench-" + uuid.uuid4().hex
            job = kernel.CreateJobObjectW(None, tree["job"])
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            # JOBOBJECT_EXTENDED_LIMIT_INFORMATION. BasicLimitInformation.LimitFlags
            # follows two LARGE_INTEGER values at offset 16 on both Windows ABIs.
            info = ctypes.create_string_buffer(
                144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112
            )
            ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(job, 9, info, len(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel.AssignProcessToJobObject(job, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            if suspended:
                _resume_main_thread(kernel, proc.pid)
        else:
            tree["pgid"] = proc.pid
        yield tree
    finally:
        try:
            if job:
                _stop_windows_job(kernel, job, info)
            elif os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                while True:
                    os.killpg(proc.pid, 0)  # ESRCH confirms the process group has gone.
                    if Path("/proc/self/stat").exists() and not _live_group_members(proc.pid):
                        break
                    time.sleep(0.02)
        except ProcessLookupError:
            pass
        except OSError as exc:
            raise ProcessExitUnknown("无法核实旧任务已经退出：" + str(exc), tree) from exc
        finally:
            if job:
                kernel.CloseHandle(job)
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def _live_group_members(pgid):
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            if os.getpgid(int(stat.parent.name)) != pgid:
                continue
            fields = stat.read_bytes().rsplit(b") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if int(fields[2]) == pgid and fields[0] not in (b"Z", b"X"):
            return True
    return False


def _collect(proc, prompt, turn, cancel):
    # Keep both pipes draining while the worker checks cancellation, including
    # when the provider is silent or fails before it finishes reading stdin.
    messages = queue.Queue()

    def read(stream, source):
        try:
            for line in stream:
                messages.put((source, line))
        finally:
            stream.close()
            messages.put((source, None))

    def write():
        try:
            proc.stdin.write(prompt)
            proc.stdin.flush()
            turn.notify("request_sent", "")
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    for stream, source in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
        threading.Thread(target=read, args=(stream, source), daemon=True).start()
    threading.Thread(target=write, daemon=True).start()
    closed = 0
    drain_deadline = None
    first_diagnostic = first_error = ""
    while True:
        if cancel.is_set():
            raise InterruptedError("运行已取消，当前轮结果未提交")
        if proc.poll() is not None:
            # A grandchild can hold the pipe handles beyond the CLI's exit.
            # Drain buffered terminal events before releasing the process tree.
            if closed == 2:
                break
            if drain_deadline is None:
                drain_deadline = time.monotonic() + 1
        try:
            source, line = messages.get(timeout=0.15)
        except queue.Empty:
            if drain_deadline is not None and time.monotonic() >= drain_deadline:
                break
            continue
        if line is None:
            closed += 1
            continue
        if source == "stdout":
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if isinstance(event, dict):
                previous_session = turn.session
                turn.receive(event)
                if previous_session is None and turn.session:
                    turn.notify("session", turn.session)
                continue
        detail = _diagnostic(line)
        first_diagnostic = first_diagnostic or detail
        if re.search(
            r"error|failed|denied|quota|rate limit|please set.*auth|not logged in|unauthorized|\b(401|402|403|429)\b",
            detail,
            re.I,
        ):
            if _error_rank(detail) > _error_rank(first_error):
                first_error = detail
    if (
        proc.returncode
        or not turn.completed
        or not turn.text.strip()
        or not turn.session
    ):
        detail = max((turn.error, first_error), key=_error_rank)
        if not detail:
            detail = (
                first_diagnostic
                if proc.returncode
                else "缺少完整的结束事件、公开回复或会话 ID"
            )
        raise RuntimeError(
            f"{NAMES[turn.actor]} 未完成（exit {proc.returncode}）：{detail}"
        )


def _start_cli(command, cwd, env):
    return subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | SUSPENDED,
    )


def _native_command(actor, role, session_id, cwd, temp, settings, *, persistent=False):
    account = actor == "gemini" and (settings or {}).get("connection_mode") == "account"
    if actor == "gemini" and not account and settings and settings.get("native_effort"):
        name, preset = gemini_preset(settings["model"], settings["native_effort"])
        path = cwd / ".gemini/settings.json"
        data = json.loads(path.read_text("utf-8-sig")) if path.is_file() else {}
        if data.get("modelConfigs", {}).get("customAliases", {}).get(name) != preset:
            raise ValueError(
                "当前目录缺少匹配的 Gemini 模型配置，请同步本项目的 Gemini 成员。"
            )
    command = _args(actor, role, session_id, Path(temp), settings, persistent=persistent)
    if account:
        if role != "worktree":
            # ACP receives cwd on session/new and session/load. Registering an
            # unknown folder via --new-project can launch interactive OAuth.
            project = antigravity._project_for_folder(cwd, settings.get("native_project_id"))
            if project:
                command += ["--project", project]
        if persistent:
            command.append("acp")
        # In ACP these switches must reach the subcommand that handles tool requests.
        mode = (settings.get("native_permissions") or {}).get("mode")
        if mode == "preset:turbo":
            command.append("--dangerously-skip-permissions")
        elif mode in ("preset:default", "preset:auto"):
            command.append("--sandbox")
    instructions = cwd / "AGENTS.md"
    if actor == "claude" and instructions.is_file():
        if instructions.resolve() != instructions:
            raise ValueError("项目说明必须是项目内的普通文件")
        command += ["--append-system-prompt-file", str(instructions)]
    env = None
    if account:
        env = antigravity.account_env()
    elif actor == "gemini":
        env = {**os.environ, "NO_BROWSER": "true"}
        configured_home = (settings or {}).get("process_env", {}).get("GEMINI_CLI_HOME")
        if (settings or {}).get("gemini_profile", configured_home) or gemini_auth_method() == "oauth-personal":
            env["GOOGLE_GENAI_USE_GCA"] = "true"
    if settings and settings.get("process_env"):
        env = {
            k: v
            for k, v in {**(env if env is not None else os.environ), **settings["process_env"]}.items()
            if v is not None
        }
    return command, env


@contextmanager
def dispatch_runner(runner, actor):
    """Own one native process for the initial request and every receipt of this dispatch."""
    if actor not in NAMES or runner is not run_agent:
        yield runner
        return
    from backend.agents.codex_turns import CodexThread
    from backend.agents.native_turns import AcpSession, StreamTurns

    with ExitStack() as stack:
        thread = None

        def send(actor, role, prompt, session_id, cwd, on_event, cancel, *, settings=None):
            nonlocal thread
            settings = settings or {}
            if thread is None:
                if cancel.is_set():
                    raise InterruptedError("运行在投递前已取消")
                if roots := settings.get("skill_read_dirs"):
                    settings = dict(settings, skill_server=stack.enter_context(skill_reader.grant(roots)))
                temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="debate-cli-"))
                command, env = _native_command(actor, role, session_id, cwd, temp, settings, persistent=True)
                args = stack, command, env, role, session_id, cwd, on_event, cancel, settings
                if actor == "gpt":
                    thread = CodexThread(*args)
                elif actor == "gemini":
                    thread = AcpSession(*args, gemini=True)
                else:
                    thread = StreamTurns(actor, *args)
            return thread.turn(prompt, session_id, on_event, images=settings.get("input_images", ()))

        yield send


def run_agent(
    actor: str,
    role: str,
    prompt: str,
    session_id: str | None,
    cwd: Path,
    on_event: Callable[[str, str], None],
    cancel: threading.Event,
    *,
    settings=None,
) -> tuple[str, str | None]:
    """Return only completed public text. Never auto-replay a failed invocation."""
    if cancel.is_set():
        raise InterruptedError("运行在投递前已取消")
    settings = settings or {}
    if (settings.get("input_images") or settings.get("skill_read_dirs") or settings.get("workflow_server")
            or actor == "gpt" and (settings.get("native_permissions") or {}).get("service_tier")):
        with dispatch_runner(run_agent, actor) as send:
            return send(actor, role, prompt, session_id, cwd, on_event, cancel, settings=settings)
    account = actor == "gemini" and settings.get("connection_mode") == "account"
    turn = Turn(actor, role, cwd, on_event, account, workflow=bool(settings.get("workflow_step")))
    with tempfile.TemporaryDirectory(prefix="debate-cli-") as temp:
        command, env = _native_command(actor, role, session_id, cwd, temp, settings)
        if account:
            prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        proc = _start_cli(command, cwd, env)
        with _process_tree(proc, suspended=bool(SUSPENDED)) as tree:
            on_event("process_started", {"pid": proc.pid, "tree": tree})
            _collect(proc, prompt, turn, cancel)
    if session_id and session_id != turn.session:
        raise RuntimeError("原生运行器返回了不同的会话 ID，需核对本轮结果")
    if actor == "gemini":
        _check_gemini_model(settings, turn.model)
    return turn.text.strip(), turn.session


def _check_gemini_model(settings, actual):
    if settings.get("native_effort") and actual and actual != settings["model"]:
        if settings.get("connection_mode") == "account" and actual == f"{settings['model']}-{settings['native_effort']}":
            return
        client = "Antigravity" if settings.get("connection_mode") == "account" else "Gemini"
        raise RuntimeError(f"{client} 使用了 {actual}，指定模型为 {settings['model']}，请核对运行器的模型路由。")
