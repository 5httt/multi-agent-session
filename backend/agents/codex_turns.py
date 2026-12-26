"""Codex app-server protocol for a native workbench dispatch."""

import json
import re
from itertools import chain

from backend.agents import drivers, skill_reader, workflow_tools
from backend import media
from backend.agents.native_turns import RpcError, RpcProcess, describe, session_id


class CodexThread(RpcProcess):
    def __init__(self, stack, command, env, role, native, cwd, notify, cancel, settings):
        super().__init__(stack, "Codex", command, cwd, env, notify, cancel)
        self.role, self.cwd = role, cwd
        self.workflow = bool(settings.get("workflow_step"))
        self.native, self.turn_id = native, None
        self.items = {}
        self.call("initialize", {"clientInfo": {"name": "room-workbench", "version": "1"},
                                 "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized", "params": {}})
        params = {"cwd": str(cwd)}
        permissions = settings.get("native_permissions") or {}
        if permissions.get("mode"):
            params["sandbox"] = permissions["mode"]
        if permissions.get("approval"):
            params["approvalPolicy"] = permissions["approval"]
        if permissions.get("reviewer"):
            params["approvalsReviewer"] = permissions["reviewer"]
        if reader := settings.get("skill_server"):
            servers = params.setdefault("config", {}).setdefault("mcp_servers", {})
            servers[skill_reader.SERVER] = dict(reader, enabled=True,
                                                enabled_tools=[skill_reader.TOOL])
        if workflow := settings.get("workflow_server"):
            servers = params.setdefault("config", {}).setdefault("mcp_servers", {})
            servers[workflow_tools.SERVER] = dict(workflow, enabled=True,
                                                  enabled_tools=[workflow_tools.LIST, workflow_tools.SELECT])
        if settings.get("model"):
            params["model"] = settings["model"]
        if native:
            params["threadId"] = native
        info = self.resume(params) if native else self.call("thread/start", params)
        self.native = session_id(self.name, info["thread"]["id"], native)
        notify("session", self.native)
        if info.get("model"):
            notify("model", info["model"])
        self.effort = settings.get("native_effort")
        self.service_tier = None
        speed = None if settings.get("borrow_url") else permissions.get("service_tier")
        if speed == "standard":
            self.service_tier = "default"
        elif speed == "fast":
            model = info.get("model") or settings.get("model")
            self.service_tier = self.fast_tier(model, info.get("modelProvider"))
            if not self.service_tier:
                self.service_tier = "default"
                notify("progress", "Codex 未确认当前模型支持 Fast，本轮使用标准速度。")
        self.token_total = None

    def fast_tier(self, model, provider):
        """Use this account's resolved model, never infer Fast support from its name."""
        if not model:
            return None
        params = {"includeHidden": True}
        if provider:
            params["modelProvider"] = provider
        seen = set()
        while True:
            try:
                page = self.call("model/list", params)
            except RpcError:
                return None
            for entry in page.get("data") or ():
                if model not in (entry.get("model"), entry.get("id")):
                    continue
                for tier in entry.get("serviceTiers") or ():
                    if tier.get("id") in ("priority", "fast"):
                        return tier["id"]
                if "fast" in (entry.get("additionalSpeedTiers") or ()):
                    return "priority"
                return None
            cursor = page.get("nextCursor")
            if not cursor or cursor in seen:
                return None
            seen.add(cursor)
            params["cursor"] = cursor

    def resume(self, params):
        # Only retry an explicit refusal to open this thread, before turn/start.
        busy = f"thread {self.native} already has an active writer"
        for delay in (1, 2, 3):
            try:
                return self.call("thread/resume", params)
            except RpcError as exc:
                if not str(exc).endswith(busy):
                    raise
                if delay == 1:
                    self.notify("progress", "Codex 会话被占用，正在等待释放。本轮请求尚未发送。")
                self.cancel.wait(delay)
                self.check_cancel()
        return self.call("thread/resume", params)

    def notification(self, message):
        params = message.get("params") or {}
        if not self.native or params.get("threadId") != self.native or params.get("turnId") != self.turn_id:
            return
        item = params.get("item") or {}
        kind, cid = item.get("type"), item.get("id")
        if not cid or not isinstance(kind, str) or re.sub(r"([A-Z])", r"_\1", kind).lower() not in drivers.CODEX_TOOLS:
            return
        paths = [change.get("path") for change in item.get("changes", []) if isinstance(change, dict)]
        if kind in ("imageGeneration", "imageView"):
            paths.append(item.get("savedPath") or item.get("path"))
        if message.get("method") == "item/started":
            self.items[cid] = item
            self.observe(cid, item.get("tool") or kind, "started", paths)
        elif message.get("method") == "item/completed":
            self.items.pop(cid, None)
            state = drivers.workflow_tool_status(drivers.codex_tool_status(item))
            if state in ("completed", "failed", "denied"):
                self.observe(cid, item.get("tool") or kind, state, paths)

    def request(self, message):
        method, params = message["method"], message.get("params") or {}
        if method not in ("item/fileChange/requestApproval", "item/commandExecution/requestApproval",
                          "item/permissions/requestApproval"):
            return super().request(message)
        if not self.native or params.get("threadId") != self.native or not self.turn_id or params.get("turnId") != self.turn_id:
            return {"error": {"code": -32602, "message": "Approval does not belong to the active turn"}}
        if method == "item/permissions/requestApproval":
            requested = params.get("permissions") or {}
            detail = describe("申请权限 " + json.dumps(requested, ensure_ascii=False), params)
            selection = self.choose(detail, ["仅本轮允许", "本会话允许", "拒绝"])
            return {"result": {"permissions": {} if selection == 2 else requested,
                               "scope": "session" if selection == 1 else "turn"}}
        item = self.items.get(params.get("itemId"), {})
        paths = []
        for change in item.get("changes", []):
            paths.append(change.get("path"))
            if isinstance(change.get("kind"), dict):
                paths.append(change["kind"].get("movePath") or change["kind"].get("move_path"))
        for key in ("grantRoot", "cwd", "networkApprovalContext", "additionalPermissions"):
            if params.get(key):
                paths.append(f"{key}={params[key]}")
        choices = params.get("availableDecisions")
        if choices is None:
            choices = ["accept", "acceptForSession", "decline", "cancel"]
        if not choices:
            return {"error": {"code": -32602, "message": "Empty native approval choices"}}
        labels = {"accept": "允许本次", "acceptForSession": "本会话允许", "decline": "拒绝本次", "cancel": "取消"}
        selection = self.choose(describe(method.split("/")[1], {**item, **params}, paths),
                                [labels.get(c, c) if isinstance(c, str) else json.dumps(c, ensure_ascii=False) for c in choices])
        return {"result": {"decision": choices[selection]}}

    def turn(self, prompt, native, notify, images=()):
        if native and native != self.native:
            raise RuntimeError("派发中的 Codex 会话 ID 已改变")
        params = {"threadId": self.native, "input": [{"type": "text", "text": prompt}, *media.blocks(images, "codex")]}
        self.turn_id = None
        self.items.clear()
        if self.effort:
            params["effort"] = self.effort
        # serviceTier would persist on the thread after the user clears the override.
        if self.service_tier:
            params["serviceTierForTurn"] = self.service_tier
        early = []
        turn_id = self.call("turn/start", params, event=early.append, sent=notify)["turn"]["id"]
        self.turn_id = turn_id
        with self.steering(notify, self.steer) as inbox:
            return self.read_turn(notify, early, inbox)

    def steer(self, text):
        self.sequence += 1
        self.send({"method": "turn/steer", "id": self.sequence,
                   "params": {"threadId": self.native, "expectedTurnId": self.turn_id,
                              "input": [{"type": "text", "text": text}]}})

    def read_turn(self, notify, early, inbox):
        turn_id = self.turn_id
        for message in early:
            self.notification(message)
        turn = drivers.Turn("gpt", self.role, self.cwd, notify)
        before = self.token_total
        usage = {}
        public_chunks, command_output = {}, {}
        for message in chain(early, iter(self.receive, None)):
            if inbox and inbox.inflight and message.get("id") == self.sequence and "method" not in message:
                result = message.get("result")
                if "error" in message:
                    inbox.settle("rejected")
                elif isinstance(result, dict) and result.get("turnId") == turn_id:
                    inbox.settle("accepted")
                else:
                    inbox.settle("uncertain")
                continue
            method, data = message.get("method"), message.get("params") or {}
            if data.get("threadId") != self.native:
                continue
            if method == "turn/completed":
                result = data["turn"]
                if result["id"] != turn_id:
                    continue
                if usage:
                    notify("usage", usage)
                if result["status"] != "completed":
                    detail = drivers._diagnostic(result.get("error")) or turn.error or result["status"]
                    raise RuntimeError("Codex 本轮未完成：" + detail)
                if not turn.text.strip():
                    raise RuntimeError("Codex 本轮缺少公开回复")
                return turn.text.strip(), self.native
            if data.get("turnId") != turn_id:
                continue
            if method in ("item/started", "item/completed"):
                item = data["item"]
                kind = re.sub(r"([A-Z])", r"_\1", item["type"]).lower()
                cid = item.get("id")
                if kind == "agent_message" and method == "item/completed" and cid in public_chunks:
                    seen = public_chunks.pop(cid)
                    text = item.get("text") or seen
                    if text.startswith(seen) and text[len(seen):]:
                        notify("delta", text[len(seen):])
                    turn.public(text, terminal=True)
                else:
                    output = item.get("aggregatedOutput") or command_output.pop(cid, "")
                    turn.receive({"type": method.replace("/", "."), "item": dict(item, type=kind, aggregated_output=output)})
            elif method == "item/agentMessage/delta" and isinstance(data.get("delta"), str) and data.get("itemId"):
                cid, chunk = data["itemId"], data["delta"]
                if chunk:
                    notify("delta", ("\n\n" if cid not in public_chunks and turn.text else "") + chunk)
                    public_chunks[cid] = public_chunks.get(cid, "") + chunk
            elif method == "item/commandExecution/outputDelta" and isinstance(data.get("delta"), str) and data.get("itemId"):
                cid = data["itemId"]
                current = command_output.get(cid, "")
                if len(current) < 8192:
                    command_output[cid] = current + data["delta"][:8192 - len(current)]
            elif method == "thread/tokenUsage/updated":
                counts = data["tokenUsage"]
                self.token_total = counts["total"]
                if before is None:
                    before = {k: v - counts["last"][k] for k, v in self.token_total.items() if k in counts["last"]}
                for key, field in (("input_tokens", "inputTokens"), ("cached_input_tokens", "cachedInputTokens"),
                                   ("output_tokens", "outputTokens")):
                    usage[key] = max(0, self.token_total[field] - before.get(field, 0))
            elif method == "error":
                turn.failure(data["error"], terminal=not data.get("willRetry"))
