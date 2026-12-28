"""Persistent stdio transports for native CLI dispatches."""

import json
import queue
import re
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext

from backend.agents import drivers, skill_reader, workflow_tools
from backend import media


class NativeDisconnect(RuntimeError):
    """The client closed its response stream before the expected receipt."""


class JsonLines:
    """One native process and its pipes, owned by the current dispatch's exit stack."""

    def __init__(self, stack, name, command, cwd, env, notify, cancel):
        self.name, self.cancel, self.notify = name, cancel, notify
        self.receipts = {}
        self.workflow = False
        self.check_cancel()
        self.proc = stack.enter_context(drivers._start_cli(command, cwd, env))
        self.pumps = []
        stack.callback(self.join_pumps)
        tree = stack.enter_context(drivers._process_tree(self.proc, suspended=bool(drivers.SUSPENDED)))
        notify("process_started", {"pid": self.proc.pid, "tree": tree})
        self.incoming = queue.Queue()
        self.outgoing = queue.Queue()
        self.stderr = ""
        self.write_error = None
        stack.callback(self.close)
        for target in (self.read_stdout, self.read_stderr, self.write_stdin):
            pump = threading.Thread(target=target, daemon=True)
            pump.start()
            self.pumps.append(pump)

    def check_cancel(self):
        if self.cancel.is_set():
            raise InterruptedError("运行已取消，当前轮结果未提交")

    def choose(self, detail, choices):
        """Pass the native client's question through and return the user's selection."""
        self.check_cancel()
        index = self.notify("native_approval", dict(detail=f"{self.name} · {detail}", options=choices,
                                                     connected=lambda: self.proc.poll() is None))
        self.check_cancel()
        if type(index) is not int or not 0 <= index < len(choices):
            raise RuntimeError(f"{self.name} 原生确认未作答：{detail}")
        return index

    def observe(self, call_id, name, status, paths=(), operation=None):
        if not self.workflow or not isinstance(call_id, str) or not call_id:
            return
        previous = self.receipts.get(call_id, {})
        if previous.get("status") in ("completed", "denied", "failed"):
            return
        row = dict(call_id=call_id, name=name or previous.get("name") or "tool",
                   paths=list(filter(None, paths)) or previous.get("paths", []),
                   operation=operation or previous.get("operation", "unknown"), status=status)
        if row != previous:
            self.receipts[call_id] = row
            self.notify("workflow_tool", row)

    def read_stdout(self):
        try:
            for line in self.proc.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.incoming.put(message)
        finally:
            self.incoming.put(None)

    def read_stderr(self):
        for line in self.proc.stderr:
            detail = drivers._diagnostic(line)
            if drivers._error_rank(detail) >= drivers._error_rank(self.stderr):
                self.stderr = detail

    def write_stdin(self):
        stream = self.proc.stdin
        try:
            for message, flushed, sent in iter(self.outgoing.get, None):
                try:
                    self.check_cancel()
                    stream.write(json.dumps(message, ensure_ascii=False) + "\n")
                    stream.flush()
                    if sent:
                        sent("request_sent", "")
                except Exception as exc:
                    self.write_error = exc
                    return
                finally:
                    flushed.set()
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def join_pumps(self):
        for pump in self.pumps:
            pump.join()

    def close(self):
        self.outgoing.put(None)
        if not self.cancel.is_set():
            try:
                self.proc.wait(timeout=2)  # Give the native history writer a graceful EOF.
            except subprocess.TimeoutExpired:
                pass  # The enclosing process tree verifies exit before the run can advance.

    def disconnected(self):
        return NativeDisconnect(f"{self.name} 连接已结束：" + (self.stderr or "缺少完整的原生响应"))

    def send(self, message, sent=None):
        self.check_cancel()
        flushed = threading.Event()
        self.outgoing.put((message, flushed, sent))
        while not flushed.wait(0.1):
            self.check_cancel()
            if self.write_error:
                break
            if self.proc.poll() is not None:
                raise self.disconnected()
        if self.write_error:
            if isinstance(self.write_error, ConnectionError):
                raise self.disconnected() from self.write_error
            raise self.write_error

    @contextmanager
    def steering(self, notify, transmit):
        with getattr(notify, "steering", nullcontext)() as inbox:
            def poll():
                if text := inbox.take():
                    transmit(text)
            self.poll_input = poll if inbox else None
            try:
                yield inbox
            finally:
                self.poll_input = None

    def receive(self):
        exit_seen = None
        while True:
            self.check_cancel()
            if (deadline := getattr(self, "auth_deadline", None)) and time.monotonic() >= deadline:
                raise TimeoutError("WorkBuddy 授权恢复超时，请稍后重试")
            if (poll := getattr(self, "poll_input", None)) and self.incoming.empty():
                poll()
            try:
                message = self.incoming.get(timeout=0.1)
            except queue.Empty:
                if self.proc.poll() is None:
                    continue
                # An inherited pipe may outlive the launcher. Drain terminal events already in flight.
                if exit_seen is None:
                    exit_seen = time.monotonic()
                if time.monotonic() - exit_seen >= 1:
                    raise self.disconnected()
                continue
            if message is None:
                raise self.disconnected()
            return message


class RpcError(RuntimeError):
    def __init__(self, client, method, error):
        super().__init__(f"{client} {method} 失败：" + drivers._diagnostic(error))
        self.code = error.get("code") if isinstance(error, dict) else None


class RpcProcess(JsonLines):
    def __init__(self, *args, jsonrpc=False):
        super().__init__(*args)
        self.sequence = 0
        self.header = {"jsonrpc": "2.0"} if jsonrpc else {}

    def receive(self):
        while True:
            message = super().receive()
            if "method" not in message or "id" not in message:
                self.notification(message)
                return message
            reply = self.request(message)
            self.send({**self.header, "id": message["id"], **reply})

    def notification(self, message):
        pass

    def request(self, message):
        if self.header and message["method"] == "session/request_permission":
            return {"result": {"outcome": {"outcome": "cancelled"}}}
        return {"error": {"code": -32601, "message": "Unsupported client request"}}

    def call(self, method, params, *, event=None, sent=None):
        self.sequence += 1
        self.send({**self.header, "id": self.sequence, "method": method, "params": params}, sent)
        while True:
            message = self.receive()
            if message.get("id") == self.sequence:
                if "error" in message:
                    raise RpcError(self.name, method, message["error"])
                return message["result"]
            if event and "method" in message:
                event(message)


def session_id(name, actual, expected):
    if not isinstance(actual, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", actual) or expected and actual != expected:
        raise RuntimeError(f"{name} 返回了异常的原生会话 ID")
    return actual


def describe(name, inputs, paths=()):
    details = [str(path) for path in paths if path]
    if isinstance(inputs, dict):
        details.extend(str(inputs[k]) for k in ("file_path", "path", "dir_path", "command", "url", "reason") if inputs.get(k))
    return " · ".join(dict.fromkeys([str(name), *details]))


class StreamTurns(JsonLines):
    """Claude and Antigravity delimit each answer with a result, leaving stdin open."""

    def __init__(self, actor, stack, command, env, role, native, cwd, notify, cancel, settings):
        self.account = actor == "gemini"
        super().__init__(stack, "Antigravity" if self.account else "Claude", command, cwd, env, notify, cancel)
        self.actor, self.role, self.cwd = actor, role, cwd
        self.expected, self.native = native, None
        self.workflow = bool(settings.get("workflow_step"))

    def turn(self, prompt, native, notify, images=()):
        if native:
            session_id(self.name, self.native or self.expected, native)
        if self.account:
            if images:
                raise ValueError("本次 Antigravity 文本通道不能接收图片，请新一次派发使用账号 ACP")
            request = {"event": "user", "message": {"content": prompt}}
        else:
            content = [{"type": "text", "text": prompt}, *media.blocks(images, "anthropic")] if images else prompt
            request = {"type": "user", "message": {"role": "user", "content": content},
                       "parent_tool_use_id": None, "session_id": self.native or self.expected or ""}
            if getattr(notify, "steering", None):
                request["uuid"] = str(uuid.uuid4())
        self.send(request, notify)
        with ExitStack() as stack:
            return self.read_turn(notify, request.get("uuid"), stack)

    def read_turn(self, notify, request_id, stack):
        turn = drivers.Turn(self.actor, self.role, self.cwd, notify, self.account)
        inbox = inserted = original = None
        queued = started = False

        def steer(text):
            nonlocal inserted, queued, started
            inserted, queued, started = str(uuid.uuid4()), False, False
            self.send({"type": "user", "uuid": inserted, "session_id": self.native or self.expected or "",
                       "parent_tool_use_id": None, "message": {"role": "user", "content": text}})

        while True:
            try:
                message = self.receive()
            except NativeDisconnect:
                if original:
                    return original
                raise
            if self.account:
                payload = message.get("result") or message.get("step_update") or {}
                actual = payload.get("conversation_id") or message.get("conversation_id")
            else:
                actual = message.get("session_id")
            if actual:
                session_id(self.name, actual, self.native or self.expected)
                if self.native is None:
                    self.native = actual
                    notify("session", self.native)
            if request_id and message.get("type") == "command_lifecycle":
                command, state = message.get("command_uuid"), message.get("state")
                if command == request_id and state == "started" and not inbox:
                    # Older Claude clients without command IDs stay on the ordinary seat queue.
                    inbox = stack.enter_context(self.steering(notify, steer))
                elif inserted and command == inserted and inbox.inflight:
                    if state == "queued":
                        queued = True
                    elif state == "started":
                        started = True
                    elif state in ("failed", "cancelled"):
                        inbox.settle("uncertain")
                        if original:
                            return original
                continue
            if not self.account and message.get("type") == "control_request":
                request = message.get("request", {})
                if request.get("subtype") == "can_use_tool":
                    inputs = request.get("input") or {}
                    name = request.get("tool_name") or "tool"
                    index = self.choose(describe(name, inputs), ["允许本次", "拒绝本次"])
                    if index:
                        self.observe(request.get("tool_use_id"), name, "denied")
                    answer = ({"behavior": "deny", "message": "用户拒绝本次请求"} if index
                              else {"behavior": "allow", "updatedInput": inputs})
                    self.send({"type": "control_response", "response": {"subtype": "success",
                               "request_id": message["request_id"], "response": answer}})
                else:
                    self.send({"type": "control_response", "response": {"subtype": "error",
                               "request_id": message["request_id"], "error": "Unsupported client request"}})
                continue
            if original:
                # Claude normally queues another message on the same stdin. Its
                # second result is a conversation reply, never a workflow vote.
                if message.get("type") == "result":
                    reply = message.get("result")
                    if (started and message.get("subtype") == "success" and not message.get("is_error")
                            and isinstance(reply, str) and reply.strip()):
                        inbox.settle("accepted", reply)
                    else:
                        inbox.settle("uncertain")
                    return original
                continue
            if self.workflow and not self.account:
                for block in (message.get("message") or {}).get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        inputs = block.get("input") or {}
                        self.observe(block.get("id"), block.get("name"), "started", [inputs.get("file_path") or inputs.get("path")])
                    elif block.get("type") == "tool_result":
                        self.observe(block.get("tool_use_id"), None, "failed" if block.get("is_error") else "completed")
            turn.receive(message)
            if message.get("event" if self.account else "type") == "result":
                if not turn.completed or not turn.text.strip() or not self.native:
                    raise RuntimeError(f"{self.name} 本轮未完成：" + (turn.error or "缺少公开回复或会话 ID"))
                original = turn.text.strip(), self.native
                if not inbox or not inbox.inflight:
                    return original
                self.poll_input = None
                if started or not queued:
                    inbox.settle("accepted" if started else "uncertain")
                    return original


_SKILL_TOOL = f"mcp__{skill_reader.SERVER}__{skill_reader.TOOL}"


def _acp_tool_name(tool):
    meta = tool.get("_meta") or {}
    name = tool.get("name") or meta.get("toolName") or tool.get("toolName")
    if not isinstance(name, str) or not name:
        return None
    if name == skill_reader.TOOL and meta.get("serverName"):
        return f"mcp__{meta['serverName']}__{name}"
    if name == f"mcp_{skill_reader.SERVER}_{skill_reader.TOOL}":
        return _SKILL_TOOL
    return name


def _acp_paths(details):
    locations = [loc["path"] for loc in details.get("locations") or []
                 if isinstance(loc, dict) and isinstance(loc.get("path"), str)]
    return list(dict.fromkeys([*locations, *drivers.input_paths(details.get("rawInput"))]))


def acp_config_call(client, method, params, *, previous_options=()):
    """A session can announce its controls before returning the RPC result."""
    updates = {}

    def receive(message):
        data = message.get("params")
        if message.get("method") != "session/update" or not isinstance(data, dict):
            return
        sid, update = data.get("sessionId"), data.get("update")
        if (isinstance(sid, str) and isinstance(update, dict) and update.get("sessionUpdate") == "config_option_update"
                and isinstance(update.get("configOptions"), list)):
            updates[sid] = update["configOptions"]

    result = client.call(method, params, event=receive) or {}
    if not isinstance(result, dict):
        raise ValueError(f"ACP {method} 缺少有效会话配置")
    session = params.get("sessionId") or result.get("sessionId")
    controls = result.get("configOptions")
    if method == "session/set_config_option" and isinstance(controls, list):
        # Only a bare acknowledgement is a delta. A full result can withdraw controls.
        ack = dict(id=params["configId"], currentValue=params["value"])
        if controls != [ack]:
            return result
        # Prefer this session's latest snapshot, even if it removed earlier options.
        snapshot = updates.get(session, previous_options)
        for index, option in enumerate(snapshot):
            if isinstance(option, dict) and option.get("id") == ack["id"]:
                merged = list(snapshot)
                merged[index] = {**ack, **option} if session in updates else {**option, **ack}
                return dict(result, configOptions=merged)
    if isinstance(session, str) and session in updates:
        # Some clients return only the selected control in the response. Keep
        # other controls announced by this session, with the response taking precedence.
        if not isinstance(controls, list):
            controls = []
        present = {c["id"] for c in controls if isinstance(c, dict) and isinstance(c.get("id"), str)}
        extra = [c for c in updates[session] if isinstance(c, dict) and isinstance(c.get("id"), str)
                 and c["id"] not in present]
        return dict(result, configOptions=controls + extra)
    return result


def _acp_items(values, key):
    """Keep protocol IDs separate from human-readable group and option names."""
    if not isinstance(values, list):
        return
    for entry in values:
        grouped = isinstance(entry, dict) and isinstance(entry.get("options"), list)
        group = (entry.get("name") or entry.get("group")) if grouped else None
        for item in entry["options"] if grouped else [entry]:
            if isinstance(item, str):
                item = {key: item}
            if not isinstance(item, dict):
                continue
            value = item.get(key, item.get("id") if key == "modelId" else None)
            if isinstance(value, str) and value.strip():
                name = item.get("name")
                yield value, name if isinstance(name, str) and name else value, group, item


def _acp_controls(info, category):
    # A client can offer several selectors for different providers and also a legacy model list.
    controls = info.get("configOptions")
    for option in controls if isinstance(controls, list) else ():
        if (not isinstance(option, dict) or option.get("type") != "select"
                or not isinstance(option.get("id"), str) or not option["id"]):
            continue
        if (option.get("category") or option["id"]) == category:
            yield option["id"], option.get("currentValue"), _acp_items(option.get("options"), "value")
    if category in ("mode", "model"):
        legacy = info.get(category + "s")
        current = None
        if isinstance(legacy, dict):
            current = legacy.get("current" + category.title() + "Id")
            legacy = legacy.get("available" + category.title() + "s")
        if isinstance(legacy, list) or isinstance(current, str):
            yield None, current, _acp_items(legacy, "id" if category == "mode" else "modelId")


def acp_selection(info, category, requested=None):
    """Use the selector that advertised the requested ID, preferring configOptions on ties."""
    labels = {}
    selected = None
    for option, current, entries in _acp_controls(info, category):
        choices = {key: label for key, label, _, _ in entries}
        if requested is not None and (requested in choices or requested == current):
            return option, current, choices
        if selected is None and (choices or current):
            selected = option, current
        for key, label in choices.items():
            labels.setdefault(key, label)
        if category != "model" and selected:
            break
    option, current = selected or (None, None)
    return option, current, labels


def acp_model_catalog(info):
    _, _, efforts = acp_selection(info, "thought_level")
    models, labels, providers = {}, {}, {}
    for _, _, entries in _acp_controls(info, "model"):
        for key, label, group, item in entries:
            if labels.get(key, key) == key:
                labels[key] = label
            meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else {}
            provider = item.get("provider") or meta.get("provider") or meta.get("providerName") or group
            if isinstance(provider, dict):
                provider = provider.get("name") or provider.get("id")
            if isinstance(provider, str) and provider:
                providers.setdefault(key, provider)
            models.setdefault(key, efforts)
            if meta.get("supportsReasoning") is False:
                models[key] = {}
            elif isinstance(meta.get("effortOptions"), list):
                models[key] = {value: name for value, name, _, _ in _acp_items(meta["effortOptions"], "value")
                               if value in efforts}
    return dict(models=models, model_labels=labels, model_providers=providers)


def acp_models(info):
    return acp_model_catalog(info)["models"]


class AcpSession(RpcProcess):
    def __init__(self, stack, command, env, role, native, cwd, notify, cancel, settings, *, gemini=False):
        from backend.agents import installations
        name = settings.get("agent_name") or "ACP"
        if gemini:
            name = "Antigravity" if settings.get("connection_mode") == "account" else "Gemini"
        desktop = not gemini and installations.is_workbuddy(command)
        if desktop:
            env = installations.workbuddy_env(command, env)
        super().__init__(stack, name, command, cwd, env, notify, cancel, jsonrpc=True)
        self.role, self.cwd, self.settings = role, cwd, settings
        self.gemini = gemini
        self.native = native
        self.tool_calls = {}
        self.last_denial = None
        self.workflow = bool(settings.get("workflow_step"))
        info = self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        agent_info = info.get("agentInfo") or {}
        if not gemini and isinstance(agent_info, dict):
            self.name = drivers._diagnostic(agent_info.get("title") or agent_info.get("name"), limit=100) or name
        self.accepts_images = info.get("agentCapabilities", {}).get("promptCapabilities", {}).get("image") is True
        params = {"cwd": str(cwd), "mcpServers": []}
        if reader := settings.get("skill_server"):
            params["mcpServers"].append(dict(reader, name=skill_reader.SERVER, env=[]))
        if workflow := settings.get("workflow_server"):
            params["mcpServers"].append(dict(workflow, name=workflow_tools.SERVER, env=[]))
        method = "session/load" if native else "session/new"
        if native:
            params["sessionId"] = native
        if desktop:
            from backend.agents import workbuddy_auth
            status = workbuddy_auth.account_status(self, info, command)
            info = workbuddy_auth.open_session(self, info, command, status, method, params,
                                               selected=settings.get("workbuddy_method"))
            if native and info.get("sessionId", native) != native:
                raise RuntimeError("WorkBuddy 恢复的会话与请求不一致")
        else:
            info = acp_config_call(self, method, params)
        if not native:
            self.native = info.get("sessionId")
        if not isinstance(self.native, str) or not self.native:
            raise ValueError(f"{self.name} 缺少原生会话 ID")
        if gemini:
            session_id(self.name, self.native, native)
        notify("session", self.native)
        if not gemini:
            info = self.configure_mode(info, (settings.get("native_permissions") or {}).get("mode"), notify)
            model = settings.get("model")
            if desktop and model:
                # Old seats may contain the display text. Only send a confirmed native ID.
                choices = acp_selection(info, "model")[2]
                if model not in choices:
                    matches = [k for k in choices if k.casefold() == model.casefold()]
                    if not matches:
                        matches = [k for k, label in choices.items() if label.casefold() == model.casefold()]
                    if len(matches) != 1:
                        raise ValueError(f"WorkBuddy 无法唯一匹配模型 {model}，请刷新模型并按 ID 选择")
                    model = matches[0]
            info = self.select(info, "model", model)
            effort = settings.get("effort")
            if effort and effort != "auto":
                levels = acp_models(info).get(model or acp_selection(info, "model")[1])
                if levels is not None and effort not in levels:
                    raise ValueError(f"此 ACP 模型未提供所选推理档位：{effort}")
                self.select(info, "thought_level", effort)
            if current := model or acp_selection(info, "model")[1]:
                notify("model", current)

    def configure_mode(self, info, requested, notify):
        if "configOptions" in info or "modes" in info:
            notify("native_modes", acp_selection(info, "mode")[2])
        return self.select(info, "mode", requested)

    def select(self, info, category, requested):
        if not requested:
            return info
        option, current, choices = acp_selection(info, category, requested)
        if requested == current:
            return info
        label = {"mode": "权限模式", "model": "模型", "thought_level": "推理档位"}[category]
        if requested not in choices:
            raise ValueError(f"此 ACP 会话未提供所选{label}：{requested}")
        if option is None:
            result = acp_config_call(self, "session/set_" + category, {"sessionId": self.native, category + "Id": requested})
            return {**info, **result}
        result = acp_config_call(self, "session/set_config_option",
                                 dict(sessionId=self.native, configId=option, value=requested),
                                 previous_options=info["configOptions"])
        if not any(isinstance(o, dict) and o.get("id") == option and o.get("currentValue") == requested
                   for o in result.get("configOptions") or []):
            raise ValueError(f"ACP 客户端未确认所选{label}：{requested}")
        return {**info, **result}

    def tool_details(self, item):
        # ACP permission requests and tool notifications carry partial updates to the same call.
        call_id = item.get("toolCallId")
        details = self.tool_calls.setdefault(call_id, {}) if isinstance(call_id, str) and call_id else {}
        if name := _acp_tool_name(item):
            details["name"] = name
        for key in ("title", "kind", "locations"):
            if item.get(key) is not None:
                details[key] = item[key]
        if isinstance(item.get("rawInput"), dict):
            details.setdefault("rawInput", {}).update(item["rawInput"])
        return details

    def request(self, message):
        if message["method"] != "session/request_permission":
            return super().request(message)
        params = message.get("params") or {}
        if not self.native or params.get("sessionId") != self.native:
            return {"result": {"outcome": {"outcome": "cancelled"}}}
        tool = params.get("toolCall") or {}
        call_id = tool.get("toolCallId")
        details = self.tool_details(tool)
        name = details.get("name") or details.get("title") or details.get("kind") or "tool"
        paths = _acp_paths(details)
        options = [o for o in params.get("options") or [] if isinstance(o, dict) and o.get("optionId")]
        if not options:
            details["denied"] = True
            self.observe(call_id, name, "denied", paths, details.get("kind"))
            return {"result": {"outcome": {"outcome": "cancelled"}}}
        choice = options[self.choose(describe(name, details.get("rawInput"), paths),
                                     [o.get("name") or o.get("kind") or o["optionId"] for o in options])]
        if str(choice.get("kind", "")).startswith("reject"):
            self.last_denial = f"{name}（用户拒绝）"
            details["denied"] = True
            self.observe(call_id, name, "denied", paths, details.get("kind"))
        return {"result": {"outcome": {"outcome": "selected", "optionId": choice["optionId"]}}}

    def prompt(self, blocks, update, notify, turn):
        params = {"sessionId": self.native, "prompt": blocks}
        if not (getattr(notify, "steering", None) and self.gemini and self.settings.get("connection_mode") == "account"):
            return self.call("session/prompt", params, event=update, sent=notify)

        # Only Antigravity documents a second session/prompt as steering. It can
        # return two results in either order, on the same ACP session.
        self.sequence += 1
        primary = self.sequence
        request = {**self.header, "id": primary, "method": "session/prompt", "params": params}
        self.send(request, notify)
        result, extra = None, []
        transferred = finished = False

        def steer(text):
            body = dict(params, prompt=[{"type": "text", "text": text}])
            self.send(dict(request, id=f"contact-{inbox.inflight}", params=body))

        with self.steering(notify, steer) as inbox:
            while result is None or (inbox and inbox.inflight):
                try:
                    event = self.receive()
                except NativeDisconnect:
                    if result and not transferred:
                        return result
                    raise
                if event.get("id") == primary:
                    if "error" in event:
                        raise RpcError(self.name, "session/prompt", event["error"])
                    result = event["result"]
                    self.poll_input = None
                    # agy can immediately retire the initial request with just
                    # end_turn, then stream BOTH answers on the new request.
                    transferred = bool(inbox and inbox.inflight and result == {"stopReason": "end_turn"})
                    finished = finished or not transferred
                elif inbox and inbox.inflight and event.get("id") == f"contact-{inbox.inflight}":
                    if "error" in event:
                        inbox.settle("rejected")
                    else:
                        response = event.get("result") or {}
                        if transferred:
                            result = response
                        if response.get("stopReason") == "end_turn":
                            inbox.settle("accepted", "".join(extra))
                        else:
                            inbox.settle("uncertain")
                elif event.get("method") == "session/update":
                    data = event.get("params") or {}
                    if data.get("sessionId", self.native) != self.native:
                        continue
                    item = data.get("update") or {}
                    if result is None or not finished:
                        update(event)
                        if item.get("sessionUpdate") == "usage_update" and turn.text.strip():
                            # A model call with tools can end in commentary. Do
                            # not detach a later tool result or the final vote.
                            finished = self.role == "direct" or bool(re.search(
                                r"(?:^|\n)\s*\[\[[A-Z_]+(?:[: ][^\n]*)?\]\]\s*$", turn.text))
                    elif data.get("sessionId") == self.native and item.get("sessionUpdate") == "agent_message_chunk":
                        content = item.get("content") or {}
                        if content.get("type", "text") == "text":
                            extra.append(content["text"])
        return result

    def turn(self, prompt, native, notify, images=()):
        if native and native != self.native:
            raise RuntimeError(f"派发中的 {self.name} 会话 ID 已改变")

        def update(message):
            data = message.get("params") or {}
            if message.get("method") != "session/update" or data.get("sessionId", self.native) != self.native:
                return
            item = data["update"]
            kind = item["sessionUpdate"]
            if kind == "agent_message_chunk" and item["content"].get("type", "text") == "text":
                turn.append_text(item["content"]["text"])
            elif kind in ("tool_call", "tool_call_update"):
                tool_id = item.get("toolCallId")
                if not isinstance(tool_id, str) or not tool_id:
                    return
                if data.get("sessionId") != self.native and tool_id not in self.tool_calls:
                    return
                details = self.tool_details(item)
                operation = details.get("kind")
                name = details.get("name") or operation or details.get("title")
                paths = _acp_paths(details)
                raw = item.get("rawOutput")
                if isinstance(raw, dict):
                    if raw.get("isError") is True or raw.get("is_error") is True:
                        details["is_error"] = True
                    code = raw.get("exitCode", raw.get("exit_code"))
                    if code is not None and drivers.read_succeeded("completed", details.get("exit_code")):
                        details["exit_code"] = code
                code = details.get("exit_code")
                status = item.get("status") or details.get("status", "pending")
                if details.get("denied"):
                    status = "denied"
                elif drivers.read_succeeded(status) and (details.get("is_error") or not drivers.read_succeeded(status, code)):
                    status = "failed"
                details["status"] = status
                state = drivers.workflow_tool_status(status)
                if state and status != "pending":
                    self.observe(tool_id, name, state, paths, operation)
                turn.tool(name, status, paths, call_id=tool_id, inputs=details.get("rawInput"),
                          output=raw if raw is not None else item.get("content"), exit_code=code,
                          shell=operation == "execute", title=details.get("title"),
                          local_read=operation == "read" or drivers.file_read_tool(details.get("name")))
                if state in ("completed", "failed", "denied"):
                    details.pop("rawInput", None)

        if images and not self.accepts_images:
            raise ValueError(f"{self.name} 未声明可接收图片，请选择支持看图的席位")
        blocks = [{"type": "text", "text": prompt}, *media.blocks(images, "acp")]
        prior_denial = None
        while True:
            self.tool_calls = {}
            self.last_denial = None
            turn = drivers.Turn("acp", self.role, self.cwd, notify)
            result = self.prompt(blocks, update, notify, turn)
            models = (result.get("_meta", {}).get("quota") or {}).get("model_usage", [])
            used = [m["model"] for m in models if m.get("token_count", {}).get("output_tokens", 0) > 0]
            if len(used) == 1:
                notify("model", used[0])
                if self.gemini:
                    drivers._check_gemini_model(self.settings, used[0])
            if usage := result.get("usage"):
                notify("usage", {"input_tokens": usage.get("inputTokens", 0), "output_tokens": usage.get("outputTokens", 0),
                                 "cached_input_tokens": usage.get("cachedReadTokens", 0)})
            for key, detail in (result.get("_meta") or {}).items():
                if key.rsplit("/", 1)[-1] != "errorMessage" or not detail:
                    continue
                if isinstance(detail, str) and detail.lstrip().startswith("{"):
                    try:
                        detail = json.loads(detail)
                    except ValueError:
                        detail = None
                if reason := drivers._diagnostic(detail):
                    raise RuntimeError(f"{self.name} 请求失败：{reason}")
            if result.get("stopReason") != "end_turn":
                raise RuntimeError(f"{self.name} 本轮未完成：" + (drivers._diagnostic(result.get("stopReason")) or "缺少结束原因"))
            if turn.text.strip():
                return turn.text.strip(), self.native
            denial = self.last_denial or prior_denial
            if prior_denial or not denial or not self.workflow or self.role != "review":
                detail = f" 本步拒绝了工具 {denial}。" if denial else ""
                raise RuntimeError(f"{self.name} 本轮已结束，但没有公开回复。{detail}")
            prior_denial = denial
            notify("progress", "工具请求被拒且没有公开发言，正在原会话请成员补充回复。")
            reminder = "上一项工具请求未获准。请勿重复该操作，按本步骤原定格式提交公开回复。证据不足时请说明缺少什么，保留分歧。"
            if self.settings.get("skill_server"):
                reminder += "如果缺少本轮已分发的 Skill 资料，可先按原提示用 READ_SKILL 回读。"
            blocks = [{"type": "text", "text": reminder}]
