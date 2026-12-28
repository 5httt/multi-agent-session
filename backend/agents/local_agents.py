"""Cancelable stdio adapters for registered commands and JSON-RPC agents."""

import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager

from backend.agents import cli_paths, drivers, model_providers as api
from backend.agents.native_turns import AcpSession, JsonLines, RpcError, RpcProcess
from backend.agents import native_modes, skill_reader
from backend.room_context import WRITE_ROLES


class McpToolError(ValueError):
    """The MCP server returned an explicit failure for this request."""


@contextmanager
def mcp_receipt(name, request_id, notify, workflow):
    receipt = dict(name=name, call_id=f"mcp-{request_id}", paths=[])
    sent = False

    def publish(status):
        if sent and notify:
            notify("tool", dict(receipt, status=status))
            # A lost transport cannot settle the remote call in recovery.
            if workflow and status != "interrupted":
                notify("workflow_tool", dict(receipt, status=drivers.workflow_tool_status(status)))

    def on_sent(kind, value):
        nonlocal sent
        sent = True
        if notify:
            notify(kind, value)
        publish("in_progress")

    try:
        yield on_sent
    except Exception as exc:
        publish("failed" if isinstance(exc, (McpToolError, RpcError)) else "interrupted")
        raise
    else:
        publish("completed")


def mcp_http(source, packet, options, cancel, callback=None, *, session=None):
    provider = source["provider"]
    session = {} if session is None else session
    headers = session.setdefault("headers", {"Accept": "application/json, text/event-stream"})

    def send(body, sent=None):
        if cancel.is_set():
            raise InterruptedError("MCP 调用已取消")
        with api.http(
            provider, "", body, dict(options, extra_headers={**options.get("extra_headers", {}), **headers}), cancel=cancel,
            on_sent=(lambda: sent("request_sent", "")) if sent else None
        ) as response:
            if sid := response.headers.get("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = sid
            if "id" not in body:
                return {}
            if response.headers.get_content_type() == "text/event-stream":
                for raw in api.sse_data(response):
                    if cancel.is_set():
                        raise InterruptedError("MCP 调用已取消")
                    if not raw.strip():
                        continue
                    result = json.loads(raw)
                    if result.get("id") == body["id"]:
                        break
                else:
                    raise ValueError("MCP 缺少请求回执")
            else:
                result = json.load(response)
            if result.get("id") != body["id"]:
                raise ValueError("MCP 响应 ID 与请求不匹配")
            if "error" in result:
                raise McpToolError("MCP 请求失败：" + body["method"])
            return result["result"]

    if "MCP-Protocol-Version" not in headers:
        init = send(
            dict(
                jsonrpc="2.0",
                id=1,
                method="initialize",
                params={
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "room", "version": "1"},
                },
            )
        )
        headers["MCP-Protocol-Version"] = init["protocolVersion"]
        send(dict(jsonrpc="2.0", method="notifications/initialized"))
    session["id"] = session.get("id", 1) + 1
    name = source.get("tool_name", "chat")
    with mcp_receipt(name, session["id"], callback, options.get("workflow_step")) as sent:
        result = send(dict(jsonrpc="2.0", id=session["id"], method="tools/call",
                           params={"name": name, "arguments": packet}), sent)
        return mcp_text(result)


def mcp_text(result):
    if result.get("isError"):
        raise McpToolError("MCP 工具执行失败")
    return "\n".join(c["text"] for c in result["content"] if c.get("type") == "text")


@contextmanager
def dispatch(source, cwd, options, cancel, *, role=None):
    """Keep the registered ACP or MCP session alive for one workbench dispatch."""
    kind = source["kind"]
    session = {}
    with ExitStack() as stack:
        pi_env = None
        if kind == "custom_cli" and source.get("adapter") == "pi" and source.get("provider"):
            from backend.agents import pi_provider

            pi_env = stack.enter_context(pi_provider.connect(source, cwd, options))
        client = None

        def send(prompt, native, notify):
            nonlocal client
            images = options.get("input_images", ())
            if images and kind != "acp":
                raise ValueError("该本地接入没有图片输入协议")
            packet = dict(prompt=prompt, session_id=native, cwd=str(cwd),
                          model=options.get("model"), effort=options.get("effort"))
            if kind == "custom_cli" and source.get("adapter") == "dsh":
                from backend.agents import dsh
                return dsh.run(source["command"], packet, cwd, options, notify, cancel, role)
            if kind == "mcp" and source.get("provider"):
                return mcp_http(source, packet, options, cancel, notify, session=session), native
            if kind not in ("acp", "mcp"):
                return _command(source, packet, cwd, options, notify, cancel, role, pi_env=pi_env)
            if client is None:
                command = source["command"]
                env = {**os.environ, **options.get("process_env", {})}
                if kind == "acp":
                    settings = dict(options, agent_name=source.get("agent_name"))
                    settings["workbuddy_method"] = source.get("local_catalog", {}).get("workbuddy_method")
                    if roots := options.get("skill_read_dirs"):
                        settings["skill_server"] = stack.enter_context(skill_reader.grant(roots))
                    client = AcpSession(stack, command, env, role, native, cwd, notify, cancel, settings)
                else:
                    client = RpcProcess(stack, "MCP", command, cwd, env, notify, cancel, jsonrpc=True)
                    client.call("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                               "clientInfo": {"name": "room", "version": "1"}})
                    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            if kind == "acp":
                return client.turn(prompt, native, notify, images=images)
            name = source.get("tool_name", "chat")
            with mcp_receipt(name, client.sequence + 1, notify, options.get("workflow_step")) as sent:
                result = client.call("tools/call", {"name": name, "arguments": packet}, sent=sent)
                return mcp_text(result), native

        yield send


def call(source, prompt, native, cwd, options, callback, cancel):
    with dispatch(source, cwd, options, cancel) as send:
        return send(prompt, native, callback)


def cli_event(adapter, event, turn):
    if adapter == "qwen":
        # Qwen emits the same assistant/tool_use and user/tool_result envelopes as Claude.
        turn.receive(event)
        return
    if adapter == "opencode":
        part = event.get("part", {})
        if event.get("sessionID"):
            turn.session = event["sessionID"]
        if event["type"] == "text":
            turn.public(part.get("text"))
        elif event["type"] == "tool_use":
            state = part.get("state", {})
            metadata = state.get("metadata") or {}
            turn.tool(part.get("tool"), state.get("status", "pending"),
                      call_id=part.get("callID") or part.get("id") or part.get("partID"),
                      inputs=state.get("input"), output=state.get("output") or state.get("error"),
                      exit_code=metadata.get("exit"), local_read=drivers.file_read_tool(part.get("tool")))
        elif event["type"] == "error":
            turn.failure(event.get("error") or "OpenCode 运行失败", terminal=True)
        return
    if event["type"] in ("tool_execution_start", "tool_execution_end"):
        status = "in_progress"
        if event["type"] == "tool_execution_end":
            status = "completed" if event.get("isError") is False else "failed"
        result = event.get("result") or {}
        turn.tool(event.get("toolName"), status, call_id=event.get("toolCallId"), inputs=event.get("args"),
                  output=result.get("content") if isinstance(result, dict) else None,
                  local_read=drivers.file_read_tool(event.get("toolName")))
    elif event["type"] == "message_end":
        msg = event.get("message", {})
        if msg.get("role") == "assistant":
            if msg.get("stopReason") in ("error", "aborted"):
                turn.failure(msg.get("errorMessage") or "pi 运行中断", terminal=True)
            for block in msg.get("content", []):
                if isinstance(block, dict) and block.get("type") == "text":
                    turn.public(block.get("text"))


def _pi_rpc(command, cwd, env, turn, native, prompt, notify, cancel):
    """Pi accepts a steer on the running process, independently of prompt completion."""
    with ExitStack() as stack:
        client = JsonLines(stack, "Pi", command, cwd, env, notify, cancel)
        client.send(dict(id="request", type="prompt", message=prompt), notify)
        inbox = disposition = None
        ready = ended = settled = False

        def steer(text):
            client.send(dict(id=f"contact-{inbox.inflight}", type="steer", message=text))

        # A prompt acknowledgement is not a result. Pi can start streaming before it arrives.
        while True:
            event = client.receive()
            kind = event.get("type")
            if kind == "response" and event.get("id") == "request" and not ready:
                if event.get("success") is not True:
                    raise ValueError(drivers._diagnostic(event.get("error")) or "Pi 未接受任务")
                disposition = (event.get("data") or {}).get("disposition")
                if disposition == "handled":
                    raise ValueError("Pi 扩展已处理请求，未启动模型任务")
                notify("session", native)
                ready = True
                if not ended and not settled:
                    inbox = stack.enter_context(client.steering(notify, steer))
            elif kind == "response" and event.get("command") == "steer":
                if inbox and inbox.inflight and event.get("id") == f"contact-{inbox.inflight}":
                    ok = event.get("success")
                    inbox.settle("accepted" if ok is True else "rejected" if ok is False else "uncertain")
            elif kind == "extension_ui_request" and event.get("id"):
                client.send(dict(type="extension_ui_response", id=event["id"], cancelled=True))
            elif kind == "agent_settled":
                settled = True
            elif kind == "agent_end":
                ended = not event.get("willRetry")
            elif kind == "auto_retry_start":
                turn.error = ""
                ended = False
            elif kind:
                cli_event("pi", event, turn)
            # Older clients send agent_end before the prompt ACK and have no disposition.
            if ready and (settled or (ended and disposition is None)):
                if turn.error or not turn.text.strip():
                    raise ValueError(turn.error or "Pi 缺少完整答复")
                return turn.text, native


def _pi_flags(permissions):
    flags = []
    if mode := permissions.get("mode"):
        if mode not in native_modes.PI_TOOLS:
            raise ValueError("Pi 工具权限无效，请重新选择")
        tools = native_modes.PI_TOOLS[mode][1]
        # Pi keeps MCP tools even with a built-in allowlist. Extensions may
        # also register their own tools after the session has started.
        flags.extend(["--no-extensions", "--no-mcp"])
        flags.extend(["--tools", tools] if tools else ["--no-tools"])
    if trust := permissions.get("trust"):
        flags.append({"ignore": "--no-approve", "trust": "--approve"}[trust])
    if permissions.get("skills") == "off":
        flags.append("--no-skills")
    if permissions.get("context_files") == "off":
        flags.append("--no-context-files")
    return flags


def _command(source, packet, cwd, options, callback, cancel, role=None, *, pi_env=None):
    command = list(source["command"])
    env = pi_env if pi_env is not None else {**os.environ, **options.get("process_env", {})}
    prompt, native = packet["prompt"], packet["session_id"]
    adapter = source.get("adapter", "json")
    if (os.name == "posix" and adapter in ("pi", "opencode") and command[0] == adapter
            and "PATH" not in options.get("process_env", {})):
        command[0] = cli_paths.which(adapter) or command[0]
    permissions = options.get("native_permissions") or {}
    structured = adapter in ("opencode", "qwen", "pi")
    turn = drivers.Turn("claude" if adapter == "qwen" else adapter, role, cwd, callback,
                        workflow=bool(options.get("workflow_step"))) if structured else None
    if adapter == "opencode":
        from backend.agents import opencode
        command = opencode.command(command, env, options, native)
    elif adapter == "aider":
        editable = role in WRITE_ROLES or (role == "direct" and options.get("liaison_edit"))
        if directory := options.get("session_dir"):
            env.update(AIDER_CHAT_HISTORY_FILE=os.path.join(directory, "chat.history.md"),
                       AIDER_INPUT_HISTORY_FILE=os.path.join(directory, "input.history"))
        command += [
            "--no-auto-commits",
            "--no-gitignore",
            "--chat-mode",
            "code" if editable and permissions.get("mode") != "ask" else "ask",
            *(["--no-auto-lint"] if permissions.get("lint") == "off" else []),
            *(["--no-suggest-shell-commands"] if permissions.get("shell_suggestions") == "off" else []),
            *(["--model", options["model"]] if options.get("model") else []),
            "--message",
            prompt,
        ]
    elif adapter == "pi":
        native = str(uuid.UUID(native)) if native else str(uuid.uuid4())
        rpc = bool(getattr(callback, "steering", None))
        command += (["--mode", "rpc"] if rpc else ["--print", "--mode", "json"]) + ["--session-id", native]
        command += _pi_flags(permissions)
        if pi_env is not None:
            command += ["--provider", "workbench"]
        elif options.get("session_dir"):
            env["PI_CODING_AGENT_SESSION_DIR"] = options["session_dir"]
        if model := options.get("model"):
            if os.name == "nt" and command[0].lower().endswith((".cmd", ".bat")) and not re.fullmatch(r"[\w./:@+-]+", model):
                raise ValueError("Pi 的 Windows 批处理入口无法传递该模型名")
            command += ["--model", model]
        if options.get("effort") in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
            command += ["--thinking", options["effort"]]
        if rpc:
            return _pi_rpc(command, cwd, env, turn, native, prompt, callback, cancel)
    elif adapter == "qwen":
        if directory := options.get("session_dir"):
            env["QWEN_RUNTIME_DIR"] = directory
        if mode := permissions.get("mode"):
            if mode not in native_modes.MODES["qwen"]:
                raise ValueError("Qwen Code 审批模式无效，请重新选择")
            command += ["--approval-mode", mode]
        command += [
            "--output-format",
            "stream-json",
            *(["--resume", native] if native else []),
            *(["--model", options["model"]] if options.get("model") else []),
            "--prompt",
            prompt,
        ]
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf8",
        errors="replace",
        start_new_session=os.name != "nt",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | drivers.SUSPENDED,
    )
    q = queue.Queue()

    def reader():
        try:
            for line in proc.stdout:
                q.put(line)
        finally:
            proc.stdout.close()
            q.put(None)

    def send(obj):
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    drain_deadline = None

    def line():
        nonlocal drain_deadline
        while not cancel.is_set():
            if proc.poll() is not None and drain_deadline is None:
                drain_deadline = time.monotonic() + 1
            try:
                return q.get(timeout=0.1)
            except queue.Empty:
                # Descendants may retain stdout after the CLI exits; consume all queued data first.
                if drain_deadline is not None and time.monotonic() >= drain_deadline:
                    return None
        raise InterruptedError("本地成员已停止")

    parts = []

    with drivers._process_tree(proc, suspended=bool(drivers.SUSPENDED)) as tree:
        callback("process_started", {"pid": proc.pid, "tree": tree})
        threading.Thread(target=reader, daemon=True).start()
        try:
            if adapter in ("json", "text", "pi", "opencode"):
                if adapter == "json":
                    send(packet)
                else:
                    proc.stdin.write(prompt)
            proc.stdin.close()
            callback("request_sent", "")
            while (raw := line()) is not None:
                if turn is None:
                    parts.append(raw)
                elif raw.strip():
                    cli_event(adapter, json.loads(raw), turn)
            while proc.poll() is None:
                if cancel.wait(0.1):
                    raise InterruptedError("本地成员已停止")
            if turn is not None and turn.error:
                raise ValueError(turn.error)
            if proc.returncode:
                raise ValueError("自定义 CLI 返回非零退出码")
            if turn is not None:
                if adapter == "qwen" and not turn.completed:
                    raise ValueError("Qwen 缺少完整的结束事件")
                return turn.text, turn.session or native
            raw = "".join(parts).strip()
            if adapter in ("aider", "text"):
                return raw, native
            result = json.loads(raw)
            if result.get("error"):
                raise ValueError("自定义 CLI 报告错误")
            if result.get("model"):
                callback("model", result["model"])
            if result.get("usage"):
                callback("usage", result["usage"])
            return result.get("text") or result.get("response", ""), result.get("session_id", native)
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            # Closing the job terminates descendants; the reader owns the stdout pipe until exit.
