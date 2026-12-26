"""Exercise completed CLI turns, inherited handles, and useful failure diagnostics."""
import io
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from backend.agents import antigravity, drivers, runner_catalog
from backend.room_context import split_reply


class DriverEventsTests(unittest.TestCase):
    def test_aider_only_switches_direct_turns_to_code_for_an_authorized_contact(self):
        from backend.agents.local_agents import dispatch
        script = "import sys; print(sys.argv[sys.argv.index('--chat-mode') + 1])"
        src = dict(kind="custom_cli", adapter="aider", command=[sys.executable, "-I", "-B", "-c", script])
        with tempfile.TemporaryDirectory() as tmp:
            for role, enabled, mode, expected in [
                ("direct", False, "code", "ask"), ("direct", True, "ask", "ask"),
                ("direct", True, "code", "code"), ("review", True, "code", "ask"),
            ]:
                options = dict(liaison_edit=enabled, native_permissions={"mode": mode})
                with dispatch(src, Path(tmp), options, threading.Event(), role=role) as send:
                    reply, _ = send("question", None, lambda *_: None)
                    self.assertEqual(reply.strip(), expected)

    def test_aider_history_stays_in_binding_folder_without_changing_parent_environment(self):
        from backend.agents.local_agents import call
        script = """import json, os
print(json.dumps([os.environ.get('AIDER_CHAT_HISTORY_FILE'), os.environ.get('AIDER_INPUT_HISTORY_FILE')]))
"""
        src = dict(kind="custom_cli", adapter="aider", command=[sys.executable, "-I", "-B", "-c", script])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AIDER_CHAT_HISTORY_FILE="old"):
            cwd = Path(tmp)
            folder = cwd / ".agent" / "sessions" / "设计 1"
            answer, _ = call(src, "question", None, cwd, {"session_dir": str(folder)}, lambda *_: None, threading.Event())
            self.assertEqual(json.loads(answer), [str(folder / "chat.history.md"), str(folder / "input.history")])
            self.assertEqual(os.environ["AIDER_CHAT_HISTORY_FILE"], "old")

    def test_opencode_and_qwen_pass_prompts_models_and_native_session_to_cli(self):
        from backend.agents.local_agents import call
        script = """
import json,sys,os
adapter,log,*args=sys.argv[1:]
if adapter == 'qwen':
    assert os.environ['QWEN_RUNTIME_DIR'] == log + '-sessions'
if adapter == 'opencode':
    assert 'first' not in args and '第二条 & more' not in args
    args += [sys.stdin.buffer.read().decode('utf8')]
with open(log,'a',encoding='utf8') as f: print(json.dumps(args),file=f)
if adapter=='opencode':
    e=dict(type='text',sessionID='sid',part=dict(text='ok'))
else:
    e=dict(type='result',subtype='success',session_id='sid',result='ok')
print(json.dumps(e))
"""
        for name in ("opencode","qwen"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                cwd = Path(tmp)
                log = cwd / "args"
                src = dict(kind="custom_cli", adapter=name, command=[sys.executable, "-c", script, name, str(log)])
                opts = dict(model="vendor/model",effort="high",session_dir=str(log) + '-sessions')
                for text, sid in [("first",None),("第二条 & more","sid")]:
                    self.assertEqual(call(src,text,sid,cwd,opts,lambda *_:None,threading.Event()), ("ok","sid"))
                first, second = map(json.loads, log.read_text("utf8").splitlines())
                if name=="opencode":
                    self.assertEqual(first,["run","--format","json","--model","vendor/model","--variant","high","first"])
                    self.assertEqual(second,first[:3]+["--session","sid"]+first[3:-1]+["第二条 & more"])
                else:
                    self.assertEqual(first,["--output-format","stream-json","--model","vendor/model","--prompt","first"])
                    self.assertEqual(second,first[:2]+["--resume","sid"]+first[2:-1]+["第二条 & more"])

    def test_pi_direct_turn_retains_provider_error_on_nonzero_exit(self):
        from backend.agents import local_agents
        script = ("import json,sys; print(json.dumps(dict(type='message_end',message=dict("
                  "role='assistant',stopReason='error',errorMessage='402 Insufficient Balance',content=[]))));sys.exit(1)")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "402 Insufficient Balance"):
            local_agents.call(dict(kind="custom_cli", adapter="pi", command=[sys.executable,"-c",script]),
                              "hello", None, Path(tmp), {}, lambda *_:None, threading.Event())

    def test_gemini_profile_checks_oauth_eligibility_before_listing_models(self):
        from backend.agents.agent_sources import profile_status

        for login, access, expected in (("logged_in", "blocked", "blocked"), ("logged_in", "ready", "logged_in"),
                                        ("configured", None, "logged_in"), ("needs_login", None, "needs_login")):
            with self.subTest(login=login, access=access), patch.object(runner_catalog, "login_status", return_value=login), \
                    patch.object(runner_catalog, "gemini_access", return_value=(access, "tier detail")) as check, \
                    patch.object(runner_catalog, "scan_models", return_value=("cli", {"model": {}})) as scan:
                result = profile_status("gemini", "cli")
                self.assertEqual(result["status"], expected)
                self.assertEqual(bool(result["models"]), expected == "logged_in")
                self.assertEqual(scan.called, expected == "logged_in")
                self.assertEqual(check.called, access is not None)
                if expected == "blocked":
                    self.assertEqual(result["detail"], "tier detail")

    def test_acp_reports_native_failure_detail_for_registered_agent(self):
        from contextlib import ExitStack
        from backend.agents.native_turns import AcpSession

        script = """
import json,sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg['method'] == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {}}
    elif msg['method'] == 'session/new':
        result = {'sessionId': 's'}
    else:
        detail = json.dumps({'code': -32000, 'message': 'Authentication required', 'data': {'token': 'do-not-echo'}})
        result = {'stopReason': sys.argv[1], '_meta': {'codebuddy.ai/errorMessage': detail, 'baggage':'do-not-echo'}}
    print(json.dumps({'id':msg['id'], 'result':result}), flush=True)
"""
        for reason in ("refusal", "end_turn"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                client = AcpSession(stack, [sys.executable, "-u", "-c", script, reason], None, "review", None,
                                    Path(tmp), lambda *_: None, threading.Event(), {"agent_name": "WorkBuddy"})
                with self.assertRaisesRegex(RuntimeError, "WorkBuddy.*Authentication required") as exc:
                    client.turn("read", None, lambda *_: None)
                self.assertNotIn("do-not-echo", str(exc.exception))

    def test_review_stdio_clients_report_completed_reads_without_leaking_file_contents(self):
        from backend.agents import local_agents
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "api.py").touch()
            script = root / "client.py"
            script.write_text("import pathlib,sys;print(pathlib.Path(sys.argv[1]).read_text(encoding='utf8'))",
                              encoding="utf8")
            fixtures = {
                "opencode": [
                    dict(type="tool_use", part=dict(callID="r", tool="read", state=dict(
                        status="completed",input=dict(filePath="api.py"),output="HIDDEN_FILE"))),
                    dict(type="text", part=dict(text="approved"))],
                "pi": [
                    dict(type="tool_execution_start", toolCallId="r", toolName="read", args=dict(path="api.py")),
                    dict(type="tool_execution_end", toolCallId="r", toolName="read", isError=False,
                         result=dict(content=[dict(type="text",text="HIDDEN_FILE")])),
                    dict(type="message_end", message=dict(role="assistant",content=[dict(type="text", text="approved")]))],
                "qwen": [
                    dict(type="assistant",message=dict(content=[dict(type="tool_use",name="read_file",id="r",
                                                                    input=dict(absolute_path=str(root / "api.py")))])),
                    dict(type="user", message=dict(content=[dict(type="tool_result",tool_use_id="r",content="HIDDEN_FILE")])),
                    dict(type="result", subtype="success", result="approved")],
            }
            for adapter, packets in fixtures.items():
                with self.subTest(adapter=adapter):
                    trace = root / "events"
                    trace.write_text("\n".join(map(json.dumps, packets)), encoding="utf8")
                    source = dict(kind="custom_cli", adapter=adapter,
                                  command=[sys.executable, str(script), str(trace)])
                    events = []
                    with local_agents.dispatch(source, root, {}, threading.Event(), role="review") as send:
                        reply, _ = send("review", None, lambda k,v: events.append((k,v)))
                    self.assertEqual(reply, "approved")
                    self.assertEqual([v for k,v in events if k=="read"], ["api.py"])
                    self.assertNotIn("HIDDEN_FILE", repr(events))

    def test_acp_binds_permission_and_partial_updates_to_the_tool_result(self):
        from backend.agents.native_turns import AcpSession

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("confirmed", "denied", "failed", "pending", "cancelled", "foreign", "partial", "late_error"):
                (root / name).touch()
            seen = []
            peer = object.__new__(AcpSession)
            peer.native, peer.cwd, peer.role, peer.workflow = "s", root, "review", True
            peer.receipts, peer.name = {}, "ACP"
            peer.notify = lambda kind, data: seen.append((kind, data))
            choices = iter([0, 1, 0, 0])
            peer.choose = lambda detail, options: next(choices)

            def prompt(*args, event, **kwargs):
                def update(**item):
                    event(dict(method="session/update", params=dict(sessionId="s", update=item)))
                options = [dict(optionId="ok", kind="allow_once"), dict(optionId="no", kind="reject_once")]
                for name in ("confirmed", "denied", "failed", "pending", "cancelled"):
                    peer.request(dict(method="session/request_permission", params=dict(sessionId="s",
                        toolCall=dict(toolCallId=name, kind="read", name="read_file", rawInput={"path": str(root/name)}),
                        options=[] if name == "cancelled" else options)))
                    if name != "pending":
                        update(sessionUpdate="tool_call_update", toolCallId=name, status="completed",
                               rawOutput={"isError": name == "failed"})
                for scope in ({}, {"sessionId":"another"}):
                    wrong = dict(sessionUpdate="tool_call", toolCallId="foreign", kind="read", status="completed",
                                 rawInput={"path":str(root/"foreign")})
                    event(dict(method="session/update", params=dict(scope, update=wrong)))
                for call in ("partial", "late_error"):
                    update(sessionUpdate="tool_call", toolCallId=call, kind="read", status="in_progress",
                           rawInput={"absolutePath": str(root/call)})
                    update(sessionUpdate="tool_call_update", toolCallId=call, rawInput={"offset": 1},
                           rawOutput={"isError": call == "late_error"})
                    update(sessionUpdate="tool_call_update", toolCallId=call, status="success", rawOutput={"length": 5})
                update(sessionUpdate="tool_call", toolCallId="cmd", kind="execute", title="Run tests", status="in_progress")
                update(sessionUpdate="tool_call_update", toolCallId="cmd", rawInput={"command":"pytest"}, rawOutput={"exitCode":3})
                update(sessionUpdate="tool_call_update", toolCallId="cmd", status="completed", rawOutput={"stdout":""})
                update(sessionUpdate="agent_message_chunk", content={"type":"text", "text":"done"})
                return {"stopReason":"end_turn"}
            peer.call = prompt
            peer.turn("review", None, peer.notify)
            self.assertEqual([v for k,v in seen if k == "read"], ["confirmed", "partial"])
            finished = {v["call_id"]:v for k,v in seen if k == "workflow_tool"}
            self.assertEqual({k:v["status"] for k,v in finished.items()},
                             dict(confirmed="completed", denied="denied", cancelled="denied", failed="failed", cmd="failed",
                                  partial="completed", late_error="failed"))
            self.assertEqual(finished["partial"]["paths"], [str(root/"partial")])
            self.assertEqual(finished["confirmed"]["paths"], [str(root/"confirmed")])
            self.assertEqual(finished["cmd"]["operation"], "execute")
            receipts = [v for k,v in seen if k == "tool" and isinstance(v, dict)]
            self.assertEqual(receipts[-1]["command"], "pytest")

    def test_review_counts_completed_native_reads_across_clients(self):
        from backend.agents.native_turns import AcpSession
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for filename in ("已读.txt", "failed.txt", "edited.txt"):
                (root / filename).touch()
            variants = {
                "named tool with URI": lambda tool, path: dict(kind="other", name=tool, rawInput={"Path":path.as_uri()}),
                "file URI": lambda tool, path: dict(kind="other", name=tool, rawInput={"fileUri":path.as_uri()}),
                "tool metadata with raw path": lambda tool, path: dict(kind="other", _meta={"toolName":tool},
                                                                       rawInput={"filePath":str(path)}),
                "native kind with locations": lambda tool, path: dict(kind="edit" if tool == "write_file" else "read",
                                                                      locations=[{"path":str(path)}]),
            }
            for label, fields in variants.items():
                with self.subTest(variant=label):
                    events = []
                    peer = object.__new__(AcpSession)
                    peer.native, peer.cwd, peer.role, peer.workflow = "s", root, "review", False
                    def prompt(*args, event, **kw):
                        for call, filename, tool, result in (
                                ("a", "已读.txt", "read_file", "completed"), ("b", "failed.txt", "read", "failed"),
                                ("c", "edited.txt", "write_file", "completed")):
                            for update in (dict(sessionUpdate="tool_call", toolCallId=call,
                                                status="in_progress", **fields(tool, root / filename)),
                                           dict(sessionUpdate="tool_call_update", toolCallId=call, status=result)):
                                event(dict(method="session/update",params=dict(sessionId="s", update=update)))
                        event(dict(method="session/update",params=dict(sessionId="s",update=dict(
                            sessionUpdate="agent_message_chunk",content=dict(type="text",text="review")))))
                        return dict(stopReason="end_turn")
                    peer.call = prompt
                    peer.turn("go", None, lambda k,v: events.append((k,v)))
                    self.assertEqual([v for k,v in events if k == "read"], ["已读.txt"])

    def test_native_launch_inherits_permissions_even_with_saved_legacy_settings(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(drivers, "_launcher", return_value=["cli"]), \
                patch.object(antigravity, "launcher", return_value=["agy"]):
            old = dict(model="fixture", permission="discuss_only", tool_allowlist=[],
                       workflow_policy={"read":[],"write":[],"terminal":False})
            for actor, connection in (("gpt","cli"), ("claude","cli"), ("gemini","cli"), ("gemini","account")):
                for role in ("idea","review","backend"):
                    with self.subTest(actor=actor, connection=connection, role=role):
                        argv = drivers._args(actor, role, None, Path(folder), dict(old, connection_mode=connection), persistent=True)
                        flags = {"--admin-policy","--permission-mode","--tools","--allowedTools","--strict-mcp-config",
                                 "--sandbox","--mode","-a","--setting-sources","--disable-slash-commands","--dangerously-skip-permissions"}
                        self.assertFalse(flags.intersection(argv), argv)
                        self.assertNotIn("features.shell_tool=false", argv)
                        if "--settings" in argv:
                            config = json.loads(argv[argv.index("--settings") + 1])
                            self.assertNotIn("permissions", config)
                            self.assertFalse({"toolPermission", "agentMode", "enableTerminalSandbox", "allowNonWorkspaceAccess"} & config.keys())

    def test_selected_mode_uses_the_actual_cli_dialect(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(drivers, "_launcher", side_effect=lambda _: ["cli"]), \
                patch.object(antigravity, "launcher", return_value=["agy"]):
            for actor, connection, value, flag in (("claude", "cli", "acceptEdits", "--permission-mode"),
                                                  ("gemini", "cli", "auto_edit", "--approval-mode"),
                                                  ("gemini", "account", "accept-edits", "--mode")):
                for persistent in (True, False):
                    argv = drivers._args(actor, "idea", None, Path(tmp), dict(model="fixture", connection_mode=connection,
                                         native_permissions={"mode": value}), persistent=persistent)
                    self.assertEqual(argv[argv.index(flag) + 1], value)
                    self.assertEqual(set(argv) & {"--permission-mode", "--approval-mode", "--mode"}, {flag})
            cfg = dict(native_permissions={"mode":"workspace-write", "approval":"on-request", "reviewer":"auto_review"})
            argv = drivers._args("gpt", "idea", None, Path(tmp), cfg, persistent=False)
            self.assertIn('approvals_reviewer="auto_review"', argv)

    def test_antigravity_permission_presets_reach_acp_and_print(self):
        specs = {
            "request-review": ("request-review", "accept-edits", False, False),
            "default": ("proceed-in-sandbox", "accept-edits", True, False),
            "auto": ("proceed-in-sandbox", "auto", True, False),
            "turbo": ("always-proceed", "accept-edits", False, True),
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(antigravity, "launcher", return_value=["agy"]), \
                patch.object(antigravity, "ensure_project", return_value="fixture-project"):
            for preset, expected in specs.items():
                for persistent in (False, True):
                    with self.subTest(preset=preset, persistent=persistent):
                        settings = dict(model="fixture", connection_mode="account", native_permissions={"mode": "preset:" + preset})
                        argv, _ = drivers._native_command("gemini", "review", None, Path(tmp), tmp, settings, persistent=persistent)
                        options = json.loads(argv[argv.index("--settings") + 1])
                        keys = ("toolPermission", "agentMode", "enableTerminalSandbox", "allowNonWorkspaceAccess")
                        self.assertEqual(tuple(options.get(key) for key in keys), expected)
                        self.assertEqual((options["modelProvider"], options["useG1Credits"]), ("", False))
                        self.assertNotIn("permissions", options)
                        self.assertNotIn("--mode", argv)
                        flags = argv[argv.index("acp") + 1:] if persistent else argv
                        self.assertEqual("--sandbox" in flags, expected[2])
                        self.assertEqual("--dangerously-skip-permissions" in flags, preset == "turbo")

    def test_native_discussion_sessions_register_only_the_skill_reader_and_can_use_it(self):
        program = r"""
import json, subprocess, sys
from pathlib import Path
kind, sid, path = sys.argv[1:4]
def emit(**m): print(json.dumps(m), flush=True)
def browse(server, target):
    request = dict(jsonrpc="2.0", id=1, method="tools/call",
                   params=dict(name="browse_skill", arguments=dict(path=str(target))))
    result = subprocess.run([server["command"], *server["args"]], input=json.dumps(request)+"\n",
                            capture_output=True, text=True, timeout=5, check=True)
    return json.loads(result.stdout)["result"]
def read(server):
    body = browse(server, path)
    assert not body["isError"], body
    return json.loads(body["content"][0]["text"])["text"]
for raw in sys.stdin:
    m = json.loads(raw)
    method, p = m.get("method"), m.get("params", {})
    if method == "initialize": emit(id=m["id"], result={})
    elif method in ("thread/resume", "session/load"):
        if kind == "gpt":
            assert "sandbox" not in p and "approvalPolicy" not in p
            server = p["config"]["mcp_servers"]["workbenchskills"]
            assert server["enabled_tools"] == ["browse_skill"]
            emit(id=m["id"], result={"thread":{"id":sid}})
        else:
            server, = p["mcpServers"]
            assert server["name"] == "workbenchskills"
            if kind == "account":
                assert "acp" in sys.argv and "--agent" not in sys.argv
                assert "permissions" not in json.loads(sys.argv[sys.argv.index("--settings")+1])
            else:
                assert "--admin-policy" not in sys.argv
            emit(id=m["id"], result={})
    elif m.get("type") == "user":
        assert "--tools" not in sys.argv and "--allowedTools" not in sys.argv
        server = json.loads(sys.argv[sys.argv.index("--mcp-config")+1])["mcpServers"]["workbenchskills"]
        emit(type="result",subtype="success",session_id=sid,result=read(server))
    elif method == "session/prompt":
        folder = Path(path).parent
        listing = browse(server, folder)
        assert not listing["isError"] and json.loads(listing["content"][0]["text"])["entries"] == ["reference.txt"]
        assert browse(server, folder.parent)["isError"]
        emit(method="session/update",params={"sessionId":sid,"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":read(server)}}})
        emit(id=m["id"],result={"stopReason":"end_turn"})
    elif method == "turn/start":
        emit(id=m["id"],result={"turn":{"id":"t"}})
        emit(method="item/completed", params={"threadId":sid,"turnId":"t","item":{"type":"agentMessage","text":read(server)}})
        emit(method="turn/completed", params={"threadId":sid,"turn":{"id":"t","status":"completed"}})
"""
        sid = "00000000-1234-4000-a000-000000000012"
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp).resolve()
            folder = cwd / "assigned"
            folder.mkdir()
            file = folder / "reference.txt"
            file.write_text("folder reference verified", "utf8")
            for kind in ("claude", "gpt", "gemini", "account"):
                command = [sys.executable, "-u", "-c", program, kind, sid, str(file)]
                settings = dict(permission="discuss_only", skill_read_dirs=[str(folder)])
                if kind == "account":
                    settings.update(connection_mode="account", model="fixture")
                actor = "gemini" if kind == "account" else kind
                with (self.subTest(kind=kind), patch.object(drivers, "_launcher", return_value=command.copy()),
                      patch.object(antigravity, "launcher", return_value=command.copy()),
                      patch.object(antigravity, "ensure_project", return_value="fixture"),
                      patch.object(drivers, "gemini_auth_method", return_value="fixture")):
                    cancel = threading.Event()
                    timer = threading.Timer(10, cancel.set)
                    timer.start()
                    try:
                        reply, _ = drivers.run_agent(actor, "idea", "choose a reference", sid, cwd,
                                                     lambda *_: None, cancel, settings=settings)
                    finally:
                        timer.cancel()
                    self.assertEqual(reply, "folder reference verified")

    def test_file_receipt_distinguishes_done_from_a_path_and_ignores_external_targets(self):
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            events = []
            turn = drivers.Turn("gemini", "frontend", cwd, lambda *event: events.append(event), account=True)
            for params in ({}, {"TargetFile": str(cwd / "src" / "scene.ts")}, {"Path": str(cwd.parent / "elsewhere")}):
                turn.receive({"event": "step_update", "step_update": {"step_type":"tool", "tool_name":"write_file",
                              "state":"DONE", "tool_info":{"parameters":params}}})
            self.assertEqual(len(events), 3)
            self.assertEqual(events[1], ("tool", {"name":"write_file", "status":"DONE", "paths":["src/scene.ts"]}))
            self.assertEqual(events[0], events[2])

    def test_native_image_messages_carry_original_bytes_and_require_negotiated_vision(self):
        from contextlib import ExitStack
        from backend.agents.native_turns import AcpSession, StreamTurns
        from backend.agents.codex_turns import CodexThread
        from tests.test_workbench_media import PNG

        program = """
import json, sys
kind, vision, sid, encoded = sys.argv[1:]
for raw in sys.stdin:
    m = json.loads(raw)
    method, p = m.get('method'), m.get('params', {})
    def emit(**kw): print(json.dumps(kw), flush=True)
    if method == 'initialize':
        emit(id=m['id'],result={'agentInfo':{'name':'Custom ACP'},'agentCapabilities':{'promptCapabilities':{'image':vision == 'yes'}}})
    elif method == 'session/load':
        assert p['sessionId'] == sid
        emit(id=m['id'],result={})
    elif method == 'thread/resume':
        emit(id=m['id'],result={'thread':{'id':sid}})
    elif method == 'session/prompt':
        assert vision == 'yes'
        assert p['prompt'][1] == {'type':'image','mimeType':'image/png','data':encoded}
        emit(method='session/update',params={'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'ok'}}})
        emit(id=m['id'],result={'stopReason':'end_turn'})
    elif method == 'turn/start':
        assert p['input'][1] == {'type':'image','url':'data:image/png;base64,'+encoded}
        emit(id=m['id'],result={'turn':{'id':'t'}})
        emit(method='item/completed',params={'threadId':sid,'turnId':'t','item':{'type':'agentMessage','text':'ok'}})
        emit(method='turn/completed',params={'threadId':sid,'turn':{'id':'t','status':'completed'}})
    elif m.get('type') == 'user':
        assert m['message']['content'][1] == {'type':'image','source':{'type':'base64','media_type':'image/png','data':encoded}}
        emit(type='result',subtype='success',result='ok',session_id=sid)
"""
        sid = "00000000-1234-4000-a000-000000000012"
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            path = cwd / "original"
            encoded = base64.b64encode(PNG).decode()
            path.write_bytes(PNG)
            for kind, vision in (("gpt","yes"), ("claude","yes"), ("acp","yes"), ("acp","no")):
                with self.subTest(kind=kind, vision=vision), ExitStack() as stack:
                    cancel, events = threading.Event(), []
                    guard = threading.Timer(5, cancel.set)
                    guard.start()
                    stack.callback(guard.cancel)
                    notify = lambda name, value: events.append(name)
                    args = (stack, [sys.executable,"-u","-c",program,kind,vision,sid,encoded], None,
                            "direct", sid, cwd, notify, cancel, {})
                    client = (CodexThread(*args) if kind == "gpt" else StreamTurns("claude", *args)
                              if kind == "claude" else AcpSession(*args))
                    images = [dict(path=path, mime="image/png")]
                    if vision == "no":
                        with self.assertRaisesRegex(ValueError, "Custom ACP.*未声明可接收图片"):
                            client.turn("inspect", sid, notify, images=images)
                        self.assertNotIn("request_sent", events)
                    else:
                        self.assertEqual(client.turn("inspect", sid, notify, images=images), ("ok", sid))
                        self.assertEqual(events.count("request_sent"), 1)

    def test_native_review_only_counts_successful_project_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder).resolve()
            (cwd / "source.txt").write_text("sample", "utf8")
            for account in (False, True):
                with self.subTest(account=account):
                    events = []
                    turn = drivers.Turn("gemini", "review", cwd, lambda *e: events.append(e), account=account)
                    for path, ok in (("source.txt", False), ("../missing", True), ("source.txt", True)):
                        if account:
                            step = dict(step_type="tool", tool_name="read_file", tool_info={"parameters": {"Path": path}})
                            turn.receive(dict(event="step_update", step_update=dict(step, state="ACTIVE")))
                            turn.receive(dict(event="step_update", step_update=dict(step, state="DONE" if ok else "ERROR")))
                        else:
                            turn.receive(dict(type="tool_use", tool_name="read_file", tool_id="r", parameters={"file_path": path}))
                            turn.receive(dict(type="tool_result", tool_id="r", status="success" if ok else "error"))
                    self.assertEqual([e for e in events if e[0] == "read"], [("read", "source.txt")])

    def test_codex_review_recognizes_wrapped_powershell_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "sub").mkdir()
            (root / "sub" / "a b.md").write_text("sample", "utf8")
            events = []
            turn = drivers.Turn("gpt", "review", root, lambda *e: events.append(e))
            shell = r'"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -Command '
            read = "Get-Content -LiteralPath 'a b.md' -Encoding UTF8 | Select-String 'sample'"
            item = dict(type="command_execution", cwd=str(root / "sub"), exitCode=0,
                        status="completed", aggregated_output="sample")
            for event, script, extra in [
                ("item.started", read, {}),
                ("item.completed", read, {"exitCode": 1}),
                ("item.completed", read, {"status": "failed"}),
                ("item.completed", "Write-Output " + read, {}),
                ("item.completed", "Get-Content -LiteralPath '../absent.md'", {}),
                ("item.completed", read, {"cwd": str(root)}),
                ("item.completed", read, {}),
            ]:
                turn.receive(dict(type=event, item={**item, "command": shell + '"' + script + '"', **extra}))
            self.assertEqual([e for e in events if e[0] == "read"], [("read", "sub/a b.md")])

    def test_codex_scans_and_dispatches_with_the_same_desktop_runtime(self):
        with tempfile.TemporaryDirectory() as folder:
            native = Path(folder) / ("codex.exe" if os.name == "nt" else "codex")
            native.touch()
            native.chmod(0o755)
            shim = Path(folder) / "npm" / "codex.cmd"
            package = shim.parent / "node_modules" / "@openai" / "codex"
            package.mkdir(parents=True)
            (package / "package.json").write_text('{"bin":"codex.js"}', "utf8")
            entry = package / "codex.js"
            entry.touch()
            on_path = {"codex": str(shim), "node": sys.executable}
            def command(argv, *args):
                if args == ("debug", "models"):
                    model = "gpt-6.2-fixture" if argv == [str(native)] else "older-fixture"
                    body = json.dumps({"models": [{"slug": model, "supported_reasoning_levels": [{"effort": "high"}]}]})
                else:
                    body = "codex-cli 1.0.0"
                return subprocess.CompletedProcess([], 0, body, "")
            with patch.dict(os.environ, {"CODEX_APP_RUNTIME_CLI_PATH": str(native)}), \
                 patch.object(drivers, "ROOT", Path(folder)), patch.object(drivers.cli_paths, "which", side_effect=on_path.get), \
                 patch.object(runner_catalog, "_command", side_effect=command):
                info = runner_catalog.inspect_runner("gpt")
                self.assertEqual(info["models"], {"gpt-6.2-fixture": {"high": "high"}})
                args = drivers._args("gpt", "backend", None, Path(folder),
                                     {"model": "gpt-6.2-fixture", "native_effort": "high"})
                self.assertEqual(args[0], info["path"])
                self.assertEqual(args[args.index("--model") + 1], "gpt-6.2-fixture")
            # A service launched outside the desktop may only have the executables on PATH.
            with patch.dict(os.environ, {"CODEX_APP_RUNTIME_CLI_PATH": str(native) + ".missing"}), \
                 patch.object(drivers, "ROOT", Path(folder)), patch.object(drivers.cli_paths, "which", side_effect=on_path.get), \
                 patch.object(drivers, "_windows_store_codex", return_value=None) as store:
                self.assertEqual(drivers._launcher("gpt"), [sys.executable, str(entry.resolve())])
                if os.name == "nt":
                    store.return_value = str(native)
                    self.assertEqual(drivers._launcher("gpt"), [str(native)])
                    store.return_value = None
                    on_path["codex.exe"] = str(native)
                    self.assertEqual(drivers._launcher("gpt"), [str(native)])

    def test_quota_catalog_preserves_native_gemini_model_and_effort(self):
        versions = subprocess.CompletedProcess([], 0, "1.5.19\n", "")
        models = subprocess.CompletedProcess([], 0, "gemini-3.8-flash-high\tFlash (High)\ngemini-3.8-flash-medium\tFlash (Medium)\nclaude-opus-high\tOpus\n", "")
        current = subprocess.CompletedProcess([], 0, '{"status":"SUCCESS","command":{"name":"model","data":{"id":"gemini-3.8-flash-medium"}}}', "")
        with patch.object(antigravity, "launcher", return_value=["agy"]), \
             patch.object(antigravity, "_probe", side_effect=[versions, models, current]), \
             patch.object(antigravity, "quota", return_value=("logged_in", "ready", "有额度")):
            result = antigravity.inspect()
            self.assertEqual(result["models"], {"gemini-3.8-flash": {"high": "high", "medium": "medium"},
                                                "claude-opus": {"high": "high"}})
            self.assertEqual(result["default_model"], "gemini-3.8-flash-medium")

    def test_signed_out_runner_has_no_models_and_does_not_scan(self):
        with patch.object(drivers, "_launcher", return_value=["fixture"]), \
             patch.object(runner_catalog, "_command", return_value=subprocess.CompletedProcess([], 0, "1.0.0", "")), \
             patch.object(runner_catalog, "login_status", return_value="needs_login"), \
             patch.object(runner_catalog, "_models") as scan:
            self.assertEqual(runner_catalog.inspect_runner("claude")["models"], {})
            scan.assert_not_called()
        with patch.object(antigravity, "launcher", return_value=["agy"]), \
             patch.object(antigravity, "_probe", return_value=subprocess.CompletedProcess([], 0, "1.5.19", "")) as probe, \
             patch.object(antigravity, "quota", return_value=("needs_login", "unchecked", "")):
            self.assertEqual(antigravity.inspect()["models"], {})
            probe.assert_called_once_with("--version")

    def test_account_version_reopens_closed_windows_pipe_only_for_the_probe(self):
        pipe = OSError("The pipe is being closed")
        pipe.winerror = 232
        good = subprocess.CompletedProcess([], 0, "1.5.20\n", "")
        with patch.object(antigravity, "launcher", return_value=["agy"]), \
             patch.object(antigravity, "quota", return_value=("needs_login", "unchecked", "")) as quota:
            for failure in (pipe, subprocess.CompletedProcess([], 0x800700E8, "launch error", "")):
                with patch.object(antigravity, "_probe", side_effect=[failure, good]) as probe:
                    self.assertEqual(antigravity.inspect()["version"], "1.5.20")
                    self.assertEqual([c.args for c in probe.call_args_list], [("--version",), ("--version",)])
            with patch.object(antigravity, "_probe", return_value=subprocess.CompletedProcess([], 2, "error", "")) as probe:
                self.assertIsNone(antigravity.inspect()["version"])
                probe.assert_called_once_with("--version")
            self.assertEqual(quota.call_count, 3)

    def test_account_refresh_reads_version_once_until_executable_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / "agy.exe"
            executable.write_bytes(b"first")
            versions = [subprocess.CompletedProcess([], 0, v, "") for v in ("1.5.20", "1.5.21")]
            with patch.object(antigravity, "launcher", return_value=[str(executable)]), \
                 patch.object(antigravity, "_probe", side_effect=versions) as probe, \
                 patch.object(antigravity, "quota", return_value=("needs_login", "unchecked", "")):
                self.assertEqual(antigravity.inspect()["version"], "1.5.20")
                self.assertEqual(antigravity.inspect()["version"], "1.5.20")
                executable.write_bytes(b"replacement")
                self.assertEqual(antigravity.inspect()["version"], "1.5.21")
                self.assertEqual(probe.call_count, 2)

    def test_codex_catalog_uses_refreshed_ids_and_every_distinct_native_level(self):
        levels = ["low", "xhigh", "max", "ultra"]
        rows = [{"slug": "live-model", "supported_reasoning_levels": [{"effort": v} for v in levels]},
                {"slug": "hidden-model", "visibility": "hide"}]
        with patch.object(runner_catalog, "_command", return_value=subprocess.CompletedProcess([], 0, json.dumps({"models": rows}), "")) as command:
            source, models = runner_catalog._models("gpt", ["codex"])
        command.assert_called_once_with(["codex"], "debug", "models")
        self.assertEqual((source, models), ("codex", {"live-model": {v: v for v in levels}}))

    def test_account_turn_uses_only_google_quota_and_resumes_the_requested_native_id(self):
        native = "00000000-1234-4000-a000-000000000012"
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "agy.py"
            fixture.write_text(
                "import json, os, sys\n"
                "a = sys.argv[1:]\n"
                "settings = json.loads(a[a.index('--settings')+1])\n"
                "assert settings['modelProvider'] == '' and settings['useG1Credits'] is False\n"
                "assert 'permissions' not in settings and 'toolPermission' not in settings\n"
                "assert not any(k in os.environ for k in ('GEMINI_API_KEY','GOOGLE_API_KEY','AGY_ADC_AUTH'))\n"
                "assert a[a.index('--model')+1].startswith('gemini-') and '--disable-slash-commands' not in a\n"
                "assert '--print' not in a and '旧消息' not in str(a) and '--mode' not in a\n"
                "assert a[a.index('--project')+1] == 'native-project-a'\n"
                "sid=a[a.index('--conversation')+1]\n"
                "assert json.loads(sys.stdin.read()) == {'event':'user','message':{'content':'旧消息\\n新问题'}}\n"
                "print(json.dumps({'event':'init','conversation_id':sid}))\n"
                "print(json.dumps({'event':'result','result':{'status':'SUCCESS','conversation_id':sid,'response':'已回读'}}))\n",
                encoding="utf8")
            with patch.object(antigravity, "launcher", return_value=[sys.executable, "-X", "utf8", str(fixture)]), \
                 patch.object(antigravity, "_project_for_folder", return_value="native-project-a") as workspace, \
                 patch.dict(os.environ, {k: "unused" for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH")}), \
                 patch.object(drivers, "_launcher", side_effect=AssertionError("switched to another provider")):
                for role in ("intake", "scope_review"):
                    workspace.reset_mock()
                    output = drivers.run_agent("gemini", role, "旧消息\n新问题", native, Path(folder),
                                               lambda *_: None, threading.Event(), settings={"connection_mode": "account", "model": "gemini-fixture"})
                    self.assertEqual(output, ("已回读", native))
                    workspace.assert_called_once_with(Path(folder), None)

    def test_account_dispatch_delivers_receipts_in_one_process(self):
        program = """
import json, os, sys
assert 'acp' in sys.argv
def emit(**m): print(json.dumps(m), flush=True)
for line in sys.stdin:
    m=json.loads(line)
    if m.get('method')=='initialize': emit(id=m['id'],result={})
    elif m.get('method')=='session/load':
        sid=m['params']['sessionId']
        emit(id=m['id'],result={})
    elif m.get('method')=='session/prompt':
        text=m['params']['prompt'][0]['text']
        emit(method='session/update',params=dict(sessionId=sid,update=dict(sessionUpdate='agent_message_chunk',
             content=dict(type='text',text=str(os.getpid())+' '+text))))
        emit(id=m['id'],result=dict(stopReason='end_turn'))
"""
        native = "00000000-1234-4000-a000-000000000012"
        options = {"connection_mode": "account", "model": "fixture", "native_project_id": "project"}
        cancel = threading.Event()
        guard = threading.Timer(8, cancel.set)
        guard.start()
        self.addCleanup(guard.cancel)
        with tempfile.TemporaryDirectory() as folder, patch.object(antigravity, "launcher",
                return_value=[sys.executable, "-u", "-c", program]), patch.object(antigravity, "_project_for_folder",
                return_value="project"), drivers.dispatch_runner(drivers.run_agent, "gemini") as dispatch:
            events = []
            args = native, Path(folder), lambda kind, _: events.append(kind), cancel
            replies = [dispatch("gemini", "backend", text, *args, settings=options)
                       for text in ("read file", "file receipt", "message receipt")]
            self.assertEqual([r[0].split(" ", 1)[1] for r in replies], ["read file", "file receipt", "message receipt"])
            self.assertEqual({r[1] for r in replies}, {native})
            self.assertEqual(len({r[0].split(" ", 1)[0] for r in replies}), 1)
            self.assertEqual(events.count("request_sent"), 3)

    def test_claude_rejects_another_chats_message_before_streaming_it(self):
        native = "00000000-1234-4000-a000-000000000012"
        program = """
import json, sys
sid = sys.argv[sys.argv.index('--resume') + 1]
def emit(**data):
    print(json.dumps(data), flush=True)
for line in sys.stdin:
    text = json.loads(line)['message']['content']
    if text == 'first':
        emit(type='result', session_id=sid, subtype='success', result='first reply')
    else:
        emit(type='assistant', session_id='ffffffff-0000-4000-a000-000000000000',
             message={'content':[{'type':'text','text':'a different chat'}]})
"""
        cancel = threading.Event()
        guard = threading.Timer(5, cancel.set)
        guard.start()
        self.addCleanup(guard.cancel)
        events = []
        with tempfile.TemporaryDirectory() as folder, patch.object(drivers, "_launcher",
                return_value=[sys.executable, "-u", "-c", program]) as launch:
            with self.assertRaisesRegex(RuntimeError, "会话 ID"), drivers.dispatch_runner(drivers.run_agent, "claude") as send:
                args = native, Path(folder), lambda *event: events.append(event), cancel
                self.assertEqual(send("claude", "direct", "first", *args), ("first reply", native))
                send("claude", "direct", "receipt", *args)
            launch.assert_called_once()
            self.assertNotIn(("delta", "a different chat"), events)
            self.assertEqual([value for kind, value in events if kind == "session"], [native])

    def test_account_registers_each_folder_once_even_if_names_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            registry = home / ".gemini/config/projects"
            registry.mkdir(parents=True)
            first, second = (home / parent / "同名 项目" for parent in ("a", "b"))
            for folder in (first, second):
                folder.mkdir(parents=True)

            def register(*args, cwd):
                self.assertEqual(args, ("--new-project", "--print", "/help", "--output-format", "json"))
                native = "native-" + cwd.parent.name
                (registry / (native + ".json")).write_text(json.dumps({
                    "id": native, "name": cwd.name, "projectResources": {"resources": [{"folderUri": cwd.as_uri()}]}
                }), "utf8")
                return subprocess.CompletedProcess([], 0, "", "")

            with patch.object(Path, "home", return_value=home), patch.object(antigravity, "_probe", side_effect=register) as call:
                self.assertEqual([antigravity.ensure_project(p) for p in (first, second, first)], ["native-a", "native-b", "native-a"])
                self.assertEqual(call.call_count, 2)

    def test_antigravity_exposes_each_listed_family_and_its_own_efforts(self):
        listing = "Available models:\nID\tName\ngemini-fixture-high\tGemini (High)\nclaude-fixture-low\tClaude (Low)\nclaude-fixture-high\tClaude (High)\nother/fixture\tOther\n"
        selected = json.dumps({"status": "SUCCESS", "command": {"data": {"id": "claude-fixture-low"}}})
        with patch.object(antigravity, "_probe", side_effect=[
            subprocess.CompletedProcess([], 0, text, "") for text in (listing, selected)
        ]):
            self.assertEqual(antigravity.model_catalog(), (
                {"gemini-fixture": {"high": "high"}, "claude-fixture": {"low": "low", "high": "high"}, "other/fixture": {}},
                "claude-fixture-low"))
        requested = {"model": "claude-fixture", "native_effort": "low", "connection_mode": "account"}
        drivers._check_gemini_model(requested, "claude-fixture-low")
        with self.assertRaises(RuntimeError):
            drivers._check_gemini_model(requested, "claude-fixture-high")

    def test_one_exhausted_antigravity_group_does_not_block_other_groups(self):
        groups = [{"name": name, "buckets": [{"window": "5h", "remaining_fraction": left}]}
                  for name, left in (("Gemini Models", 0), ("Claude Models", 0.75))]
        response = json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}})
        with patch.object(antigravity, "_probe", return_value=subprocess.CompletedProcess([], 0, response, "")):
            status, access, detail = antigravity.quota()
        self.assertEqual((status, access), ("logged_in", "ready"))
        self.assertIn("Claude Models", detail)
        self.assertIn("75%", detail)

    def test_native_quota_distinguishes_sign_in_empty_quota_and_network_failure(self):
        command = {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0}]}]}}
        result = subprocess.CompletedProcess([], 0, json.dumps({"status": "SUCCESS", "command": command}), "")
        with patch.object(antigravity, "_probe", return_value=result) as probe:
            self.assertEqual(antigravity.quota(), ("logged_in", "blocked", "五小时额度剩余 0%"))
            probe.assert_called_once_with("--print", "/usage", "--output-format", "json")
            probe.return_value = subprocess.CompletedProcess([], 1, "Authentication required", "")
            self.assertEqual(antigravity.quota()[0], "needs_login")
            probe.return_value = subprocess.CompletedProcess([], 1, "", "network unreachable")
            self.assertEqual(antigravity.quota()[0], "unknown")

    def test_gemini_key_validation_reads_model_catalog_before_touching_native_storage(self):
        key = "private-validation-fixture"
        def models(request, timeout):
            self.assertEqual(request.full_url, "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1")
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.unredirected_hdrs.get("X-goog-api-key"), key)
            self.assertNotIn(key, request.headers.values())
            return io.BytesIO(b'{"models":[{"name":"models/fixture"}]}')
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), patch.object(drivers, "_launcher", return_value=["fixture"]), \
             patch("backend.agents.runner_catalog._gemini_core") as storage, patch("backend.agents.runner_catalog.urlopen", side_effect=models) as http:
            storage.return_value = subprocess.CompletedProcess([], 0)
            for invalid in (None, True, "", "  ", "a\nb", "x" * 513):
                with self.assertRaises(ValueError):
                    runner_catalog.configure_gemini_api_key(invalid)
            http.assert_not_called()
            for error, expected in ((HTTPError("url", 403, key, {}, None), ValueError), (URLError(key), RuntimeError)):
                http.side_effect = error
                with self.assertRaises(expected) as failure:
                    runner_catalog.configure_gemini_api_key(key)
                self.assertNotIn(key, str(failure.exception))
            storage.assert_not_called()
            http.side_effect = models
            runner_catalog.configure_gemini_api_key(key)
            self.assertEqual(storage.call_args.kwargs["input_text"], key)
            self.assertNotIn(key, str(storage.call_args.args))

    def test_gemini_api_key_method_in_native_commented_settings(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"GEMINI_CLI_HOME": folder}):
            home = Path(folder) / ".gemini"
            home.mkdir()
            (home / "settings.json").write_text(
                '{ // retained by the native CLI\n "test":"https://example.test/a,}",'
                ' /* prefs */ "security":{"auth":{"selectedType":"gemini-api-key"},},}'
            )
            self.assertEqual(drivers.gemini_auth_method(), "gemini-api-key")
            self.assertEqual(drivers.gemini_settings()["test"], "https://example.test/a,}")

    def test_gemini_sign_in_uses_each_clients_native_auth_flow(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "agent.py"
            receipt = Path(folder) / "requests"
            fixture.write_text(
                "import json, os, sys\n"
                "if sys.argv[2:] == ['acp', '--login']:\n"
                "    assert not os.getenv('GEMINI_API_KEY')\n"
                "    if os.name == 'nt':\n"
                "        import ctypes\n"
                "        k=ctypes.windll.kernel32\n"
                "        assert k.GetConsoleMode(k.GetStdHandle(-10), ctypes.byref(ctypes.c_uint()))\n"
                "    open(sys.argv[1], 'w').write('interactive')\n"
                "    sys.exit(0)\n"
                "assert sys.argv[2:] == ['--acp']\n"
                "with open(sys.argv[1], 'w') as record:\n"
                "    for line in sys.stdin:\n"
                "        req = json.loads(line)\n"
                "        record.write(line)\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{}}), flush=True)\n",
                encoding="utf8",
            )
            argv = [sys.executable, str(fixture), str(receipt)]
            with patch.object(drivers, "_launcher", return_value=argv), patch.object(antigravity, "launcher", return_value=argv):
                runner_catalog.run_login("gemini")
                requests = [json.loads(line) for line in receipt.read_text().splitlines()]
                self.assertEqual([r["method"] for r in requests], ["initialize", "authenticate"])
                self.assertEqual(requests[-1]["params"], {"methodId": "oauth-personal"})
                with patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}):
                    runner_catalog.run_login("gemini", account=True)
                self.assertEqual(receipt.read_text(), "interactive")

    def test_claude_and_codex_start_their_native_login_commands(self):
        with patch.object(drivers, "_launcher", side_effect=lambda actor: [drivers.NAMES[actor]]), \
             patch("backend.agents.runner_catalog.subprocess.run") as run:
            for actor, expected in (("claude", ["claude", "auth", "login"]), ("gpt", ["codex", "login"])):
                runner_catalog.run_login(actor)
                self.assertEqual(run.call_args.args[0], expected)
                self.assertGreater(run.call_args.kwargs.get("timeout", 0), 0)
                if os.name == "nt":
                    self.assertTrue(run.call_args.kwargs["creationflags"] & subprocess.CREATE_NEW_CONSOLE)

    def test_login_probes_do_not_accept_empty_or_expired_google_credentials(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"GEMINI_CLI_HOME": folder, "USERPROFILE": folder, "HOME": folder}, clear=True
        ):
            home = Path(folder) / ".gemini"
            home.mkdir()
            (home / "settings.json").write_text('{"security":{"auth":{"selectedType":"oauth-personal"}}}')
            for creds in ({}, {"access_token": "fixture", "expiry_date": 1}, {"refresh_token": "fixture"}):
                (home / "oauth_creds.json").write_text(json.dumps(creds))
                expected = "logged_in" if "refresh_token" in creds else "needs_login"
                self.assertEqual(runner_catalog.login_status("gemini", ["fixture"]), expected)
            (home / "settings.json").write_text('{"security":{"auth":{"selectedType":"vertex-ai"}}}')
            os.environ["GOOGLE_CLOUD_PROJECT"] = "project-id-only"
            self.assertEqual(runner_catalog.login_status("gemini", ["fixture"]), "needs_login")

    def test_google_callback_without_selected_method_reaches_headless_cli(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"GEMINI_CLI_HOME": ""}, clear=False):
            for key in ("GOOGLE_GENAI_USE_GCA", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GEMINI_BASE_URL",
                        "GEMINI_API_KEY", "CLOUD_SHELL", "GEMINI_CLI_USE_COMPUTE_ADC", "GEMINI_FORCE_ENCRYPTED_FILE_STORAGE"):
                os.environ.pop(key, None)
            os.environ["GEMINI_CLI_HOME"] = folder
            work = Path(folder)
            home = work / ".gemini"
            home.mkdir()
            settings = home / "settings.json"
            settings.write_text("{}")
            (home / "oauth_creds.json").write_text('{"refresh_token":"fixture"}')
            executable = work / "cli.py"
            executable.write_text(
                "import os, sys\nsys.stdin.read()\n"
                "assert os.environ.get('GOOGLE_GENAI_USE_GCA') == 'true', 'missing native auth method'\n"
                "print('{\"type\":\"init\",\"session_id\":\"fixture\"}')\n"
                "print('{\"type\":\"message\",\"role\":\"assistant\",\"content\":\"ok\"}')\n"
                "print('{\"type\":\"result\",\"status\":\"success\"}')\n"
            )
            with patch.object(drivers, "_launcher", return_value=[sys.executable, str(executable)]):
                self.assertEqual(runner_catalog.login_status("gemini"), "logged_in")
                reply, _ = drivers.run_agent("gemini", "intake", "fixture", None, work, lambda *_: None, threading.Event())
                self.assertEqual(reply, "ok")
                self.assertEqual(settings.read_text(), "{}")
                self.assertNotIn("GOOGLE_GENAI_USE_GCA", os.environ)
                os.environ["GEMINI_API_KEY"] = "fixture"
                self.assertEqual(runner_catalog.login_status("gemini"), "configured")
                settings.write_text('{"security":{"auth":{"selectedType":"vertex-ai"}}}')
                with patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": str(work / "missing"), "GOOGLE_API_KEY": ""}):
                    self.assertEqual(runner_catalog.login_status("gemini"), "needs_login")

    @unittest.skipUnless(shutil.which("node"), "Gemini CLI requires Node")
    def test_gemini_eligibility_checks_the_existing_account_and_preserves_alternative_tiers(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            (work / "package.json").write_text('{"type":"module"}')
            entry = work / "gemini.js"
            entry.write_text('import "./dist-fixture.js"')
            (work / "dist-fixture.js").write_text("""
                export const AuthType = {LOGIN_WITH_GOOGLE: 'oauth-personal'};
                export function getOauthClient(method, config) {
                    if (method !== 'oauth-personal' || !config.isBrowserLaunchSuppressed() || config.isInteractive()) throw Error();
                    return {};
                }
                export class CodeAssistServer {
                    loadCodeAssist() { return JSON.parse(process.env.WB_TEST_ACCESS); }
                }
            """)
            unavailable = {"ineligibleTiers": [{"reasonCode": "UNSUPPORTED_CLIENT"}]}
            active = dict(unavailable, currentTier={"id": "standard"}, cloudaicompanionProject="fixture")
            for reply, project, expected in ((unavailable, "", "blocked"), (unavailable, "test", "unknown"),
                                              (active, "", "ready"), ({}, "", "unknown")):
                env = dict(WB_TEST_ACCESS=json.dumps(reply), GOOGLE_CLOUD_PROJECT=project, GOOGLE_CLOUD_PROJECT_ID="")
                with self.subTest(expected=expected), patch.dict(os.environ, env), \
                     patch.object(drivers, "_launcher", return_value=[shutil.which("node"), str(entry)]):
                    self.assertEqual(runner_catalog.gemini_access()[0], expected)

    def collect(self, program, actor, notify=lambda *_: None):
        with tempfile.TemporaryDirectory() as folder:
            turn = drivers.Turn(actor, "review", Path(folder), notify)
            proc = subprocess.Popen(
                [sys.executable, "-u", "-c", program], cwd=folder,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", start_new_session=os.name != "nt",
            )
            with drivers._process_tree(proc):
                drivers._collect(proc, "start", turn, threading.Event())
            return turn

    def test_live_cli_can_finish_after_the_old_fifteen_minute_deadline(self):
        program = """
import sys, time
sys.stdin.read()
print('{"type":"thread.started","thread_id":"native"}', flush=True)
time.sleep(0.35)
print('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}')
print('{"type":"turn.completed"}')
"""
        offset = 0
        def advance(kind, _value):
            nonlocal offset
            if kind == "session":
                offset = 901
        with patch.object(drivers, "time") as clock:
            clock.monotonic.side_effect = lambda: time.monotonic() + offset
            self.assertEqual(self.collect(program, "gpt", advance).text, "done")

    @unittest.skipUnless(os.getenv("WORKBENCH_TEST_CODEX"), "optional isolated Codex app-server")
    def test_installed_codex_reopens_an_occupied_thread_after_other_client_exits(self):
        from contextlib import ExitStack
        from http.server import ThreadingHTTPServer
        from backend.agents.codex_turns import CodexThread
        from tests.verify_room import LocalModel, isolated_environment

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cwd = root / "workspace"
        cwd.mkdir()
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), LocalModel))
        server.markers, server.seen = ("previous-answer", "next-question"), []
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        env = isolated_environment(root, f"http://127.0.0.1:{server.server_port}")
        cmd = [os.environ["WORKBENCH_TEST_CODEX"], "app-server", "--listen", "stdio://"]
        cancel = threading.Event()
        timeout = threading.Timer(25, cancel.set)
        timeout.start()
        self.addCleanup(timeout.cancel)
        notices = []
        with ExitStack() as owner, ExitStack() as worker:
            def notify(kind, value):
                if kind == "progress" and "占用" in value:
                    notices.append(value)
                    owner.close()
            first = CodexThread(owner, cmd, env, "review", None, cwd, notify, cancel, {})
            _, sid = first.turn("initial-question", None, notify)
            second = CodexThread(worker, cmd, env, "review", sid, cwd, notify, cancel, {})
            self.assertEqual(second.turn("next-question", sid, notify), ("acknowledged", sid))
        self.assertEqual(len(notices), 1)
        self.assertEqual(server.seen, [("Codex", (False, False)), ("Codex", (True, True))])

    def test_codex_only_reopens_the_busy_thread_before_sending_a_turn(self):
        from backend.agents.native_turns import RpcError

        program = """
import json, sys
mode, original = sys.argv[1:3]
attempts = 0
for line in sys.stdin:
    msg = json.loads(line)
    method, sid = msg['method'], msg['params'].get('threadId')
    if method == 'initialized':
        continue
    error, result = None, {}
    if method == 'thread/resume':
        assert sid == original
        attempts += 1
        assert attempts <= 4
        if mode == 'other':
            sid = '00000000-1234-4000-a000-000000000012'
        if mode == 'denied':
            error = 'permission denied'
        elif mode != 'started' and not (mode == 'released' and attempts == 3):
            error = f'thread {sid} already has an active writer'
        result = {'thread': {'id': sid}}
    elif method == 'turn/start':
        assert sid == original
        error = f'thread {sid} already has an active writer'
        if mode == 'released':
            error, result = None, {'turn': {'id': 't'}}
    else:
        assert method == 'initialize'
    response = {'error': {'message': error}} if error else {'result': result}
    print(json.dumps(dict(id=msg['id'], **response)), flush=True)
    if method == 'turn/start' and not error:
        print(json.dumps(dict(method='item/completed', params=dict(threadId=sid,turnId='t',
              item=dict(type='agentMessage',text='done')))), flush=True)
        print(json.dumps(dict(method='turn/completed', params=dict(threadId=sid,
              turn=dict(id='t',status='completed')))), flush=True)
"""
        native = "12345678-1234-1234-1234-123456789abc"
        for mode, waits in (("released", [1, 2]), ("held", [1, 2, 3]), ("cancel", [1]),
                            ("other", []), ("denied", []), ("started", [])):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder, patch.object(
                    drivers, "_launcher", return_value=[sys.executable, "-u", "-c", program, mode, native]) as launch:
                cancel, events, delays = threading.Event(), [], []
                def wait(seconds):
                    delays.append(seconds)
                    if mode == "cancel":
                        cancel.set()
                    return cancel.is_set()
                with patch.object(cancel, "wait", wait), drivers.dispatch_runner(drivers.run_agent, "gpt") as dispatch:
                    args = "gpt", "review", "task", native, Path(folder), lambda k, v: events.append((k, v)), cancel
                    if mode == "released":
                        self.assertEqual(dispatch(*args), ("done", native))
                    elif mode == "cancel":
                        with self.assertRaises(InterruptedError):
                            dispatch(*args)
                    else:
                        detail = "permission denied" if mode == "denied" else "already has an active writer"
                        with self.assertRaisesRegex(RpcError, detail):
                            dispatch(*args)
                launch.assert_called_once()
                self.assertEqual(delays, waits)
                self.assertEqual(events.count(("request_sent", "")), int(mode in ("released", "started")))
                notices = [v for k, v in events if k == "progress" and "占用" in v]
                self.assertEqual(len(notices), int(bool(waits)))
                if waits:
                    self.assertIn("尚未发送", notices[0])

    def test_codex_dispatch_matches_turn_and_exits_after_failure_or_stop(self):
        program = """
import json, sys
def emit(**value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg.get("method"), msg.get("params", {})
    if method == "initialize":
        emit(id=msg["id"], result={})
    elif method == "thread/resume":
        assert "sandbox" not in params and "approvalPolicy" not in params
        sid = params["threadId"]
        emit(id=msg["id"], result={"thread": {"id": sid}})
    elif method == "turn/start":
        turn = str(msg["id"])
        text = params["input"][0]["text"]
        if text == "first":
            emit(method="turn/completed", params={"threadId": sid, "turn": {"id": "old", "status": "failed"}})
            emit(method="item/completed", params={"threadId": sid, "turnId": turn,
                 "item": {"type": "agentMessage", "text": "first reply"}})
            emit(method="turn/completed", params={"threadId": sid, "turn": {"id": turn, "status": "completed"}})
        emit(id=msg["id"], result={"turn": {"id": turn}})
        if text == "fail":
            emit(method="turn/completed", params={"threadId": sid,
                 "turn": {"id": turn, "status": "failed", "error": {"message": "fixture failed"}}})
"""
        native = "12345678-1234-1234-1234-123456789abc"
        with tempfile.TemporaryDirectory() as folder, patch.object(drivers, "_launcher",
                side_effect=lambda *_: [sys.executable, "-u", "-c", program]) as launch:
            for action, exception in (("fail", RuntimeError), ("stop", InterruptedError)):
                with self.subTest(action=action):
                    cancel = threading.Event()
                    events = []
                    def notify(kind, value):
                        events.append(kind)
                        if action == "stop" and events.count("request_sent") == 2:
                            cancel.set()
                    guard = threading.Timer(5, cancel.set)
                    guard.start()
                    try:
                        with self.assertRaisesRegex(exception, "fixture failed|已取消"):
                            with drivers.dispatch_runner(drivers.run_agent, "gpt") as dispatch:
                                args = native, Path(folder), notify, cancel
                                self.assertEqual(dispatch("gpt", "review", "first", *args), ("first reply", native))
                                dispatch("gpt", "review", action, *args)
                    finally:
                        guard.cancel()
                    self.assertEqual(events.count("request_sent"), 2)
                    self.assertEqual(events.count("process_started"), 1)
                    launch.assert_called_once()
                    launch.reset_mock()

    def test_gemini_acp_ignores_loaded_history_and_stops_a_pending_receipt(self):
        program = """
import json, sys
def emit(**data):
    print(json.dumps(dict(jsonrpc='2.0', **data)), flush=True)
def chunk(text):
    emit(method='session/update', params={'sessionId':sid, 'update':{'sessionUpdate':'agent_message_chunk',
         'content':{'type':'text','text':text}}})
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get('method')
    if method == 'initialize':
        emit(id=msg['id'], result={'protocolVersion':1})
    elif method == 'session/load':
        sid = msg['params']['sessionId']
        chunk('old reply')
        emit(id=msg['id'], result={})
    elif method == 'session/prompt' and msg['params']['prompt'][0]['text'] == 'first':
        pending = msg['id']
        emit(id=44, method='session/request_permission', params={'sessionId':sid})
    elif msg['id'] == 44:
        assert msg['result']['outcome'] == {'outcome':'cancelled'}
        chunk('new reply')
        emit(id=pending, result={'stopReason':'end_turn'})
"""
        native = "00000000-1234-4000-a000-000000000012"
        cancel = threading.Event()
        events = []

        def notify(kind, value):
            events.append((kind, value))
            if events.count(("request_sent", "")) == 2:
                cancel.set()

        guard = threading.Timer(5, cancel.set)
        guard.start()
        self.addCleanup(guard.cancel)
        with tempfile.TemporaryDirectory() as folder, patch.object(drivers, "_launcher",
                return_value=[sys.executable, "-u", "-c", program]) as launch:
            with self.assertRaises(InterruptedError), drivers.dispatch_runner(drivers.run_agent, "gemini") as send:
                args = native, Path(folder), notify, cancel
                self.assertEqual(send("gemini", "direct", "first", *args), ("new reply", native))
                send("gemini", "direct", "receipt", *args)
            launch.assert_called_once()
            self.assertEqual([value for kind, value in events if kind == "delta"], ["new reply"])
            self.assertEqual(events.count(("request_sent", "")), 2)

    def test_terminal_event_survives_inherited_pipes(self):
        program = """
import sys, subprocess
sys.stdin.read()
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(6)"],
                 cwd=sys.base_prefix, stdin=subprocess.DEVNULL,
                 stdout=sys.stdout, stderr=sys.stderr)
print('{"type":"thread.started","thread_id":"native"}')
print('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}')
print('{"type":"turn.completed"}')
"""
        self.assertEqual(self.collect(program, "gpt").text, "done")

    def test_process_tree_releases_descendants_before_the_next_writer(self):
        import socket

        with tempfile.TemporaryDirectory() as folder:
            ready = Path(folder) / "child-port"
            child = ("import socket,time,pathlib; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); "
                     f"pathlib.Path({str(ready)!r}).write_text(str(s.getsockname()[1])); time.sleep(20)")
            parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(20)"
            proc = subprocess.Popen([sys.executable, "-c", parent], start_new_session=os.name != "nt",
                                    creationflags=drivers.SUSPENDED)
            with drivers._process_tree(proc, suspended=bool(drivers.SUSPENDED)) as tree:
                deadline = time.monotonic() + 5
                while not ready.exists() or not ready.stat().st_size:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                address = ("127.0.0.1", int(ready.read_text()))
                with socket.create_connection(address, timeout=1):
                    pass
                self.assertFalse(drivers.tree_exited(tree))
            self.assertTrue(drivers.tree_exited(tree))
            with socket.socket() as probe:
                probe.settimeout(1)
                self.assertNotEqual(probe.connect_ex(address), 0)

    def test_exit_41_surfaces_auth_error_after_startup_warning(self):
        program = """
import sys
sys.stdin.read()
print("Early cleanup failed: stale lock", file=sys.stderr)
print("401 Unauthorized: sign in", file=sys.stderr)
sys.exit(41)
"""
        with self.assertRaisesRegex(RuntimeError, "401 Unauthorized"):
            self.collect(program, "gemini")

    def test_exit_drains_queued_events_with_slow_consumer(self):
        program = """
import sys, subprocess
sys.stdin.read()
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(6)"],
                 cwd=sys.base_prefix, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)
print('{"type":"thread.started","thread_id":"native"}')
for i in range(18):
    print('{"type":"item.completed","item":{"type":"file_change","status":"completed"}}')
print('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}')
print('{"type":"turn.completed"}')
"""
        received = []
        def slow(*event):
            received.append(event)
            time.sleep(0.085)
        self.assertEqual(self.collect(program, "gpt", slow).text, "done")
        self.assertIn(("request_sent", ""), received)
        self.assertEqual(next(event for event in received if event[0] != "request_sent"), ("session", "native"))
        self.assertEqual(sum(kind == "tool" for kind, _ in received), 18)

    def test_final_quota_error_survives_reconnect_diagnostic(self):
        turn = drivers.Turn("gpt", "backend", Path.cwd(), lambda *_: None)
        turn.receive({"type": "error", "message": "Retrying request"})
        turn.receive({"type": "turn.failed", "error": {"message": "429 quota exhausted"}})
        self.assertIn("429 quota exhausted", turn.error)

    def test_claude_keeps_public_blocks_and_deduplicates_final_result(self):
        turn = drivers.Turn("claude", "review", Path.cwd(), lambda *_: None)
        turn.receive({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "private"},
            {"type": "text", "text": "Checked the new endpoint."},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
        ]}})
        turn.receive({"type":"user","message":{"content":[
            {"type":"tool_result","tool_use_id":"t1","content":"tool payload"},
        ]}})
        turn.receive({"type":"assistant","message":{"content":[
            {"type":"text","text":"[[APPROVED]]"},
        ]}})
        turn.receive({"type":"result","subtype":"success","result":"[[APPROVED]]"})
        self.assertEqual(split_reply(turn.text), ("Checked the new endpoint.", "[[APPROVED]]"))

    def test_worker_receipts_keep_command_result_and_native_identity(self):
        for actor, start, end in [
            ("gpt", {"type":"item.started","item":{"id":"c1","type":"command_execution","command":"python -m pytest"}},
             {"type":"item.completed","item":{"id":"c1","type":"command_execution","status":"completed",
                  "exit_code":0,"aggregated_output":"3 passed\nAuthorization: Bearer sample-secret"}}),
            ("claude", {"type":"assistant","message":{"content":[{"type":"tool_use","id":"c1","name":"Bash",
                  "input":{"command":"python -m pytest"}}]}},
             {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"c1",
                  "content":[{"type":"text","text":"3 passed\nAuthorization: Bearer sample-secret"}]}]}}),
            ("gemini", {"type":"tool_use","tool_id":"c1","tool_name":"run_shell_command","parameters":{"command":"python -m pytest"}},
             {"type":"tool_result","tool_id":"c1","status":"success","output":"3 passed\nAuthorization: Bearer sample-secret"}),
        ]:
            with self.subTest(actor=actor):
                events = []
                turn = drivers.Turn(actor, "backend", Path.cwd(), lambda k,v: events.append(v) if k=="tool" else None)
                turn.receive(start)
                turn.receive(end)
                self.assertEqual([e["call_id"] for e in events], ["c1","c1"])
                self.assertEqual(events[0]["command"], "python -m pytest")
                self.assertIn("3 passed", events[1]["output"])
                self.assertNotIn("sample-secret", str(events))
                if actor == "gpt":
                    self.assertEqual(events[1]["exit_code"], 0)

    def test_worker_protocols_replay_sparse_native_updates_in_order(self):
        from backend.agents.codex_turns import CodexThread
        from backend.agents.native_turns import AcpSession
        events = []
        notify = lambda k,v: events.append((k,v))
        codex = object.__new__(CodexThread)
        codex.native, codex.items, codex.effort, codex.token_total = "thread", {}, None, None
        codex.service_tier = None
        codex.cwd, codex.role = Path.cwd(), "backend"
        codex.call = lambda *args, **kw: {"turn":{"id":"this-turn"}}
        def packet(method, **params):
            return dict(method=method, params=dict(threadId="thread", turnId="this-turn", **params))
        packets = iter([
            packet("item/agentMessage/delta", itemId="m", delta="checking"),
            packet("item/completed", item=dict(type="agentMessage",id="m",text="checking")),
            packet("item/started", item=dict(type="commandExecution",id="sh",command="python -V",cwd="project")),
            packet("item/commandExecution/outputDelta", itemId="sh",delta="Python 3.13"),
            packet("item/completed", item=dict(type="commandExecution",id="sh",status="completed",exitCode=0)),
            packet("item/reasoning/summaryTextDelta", itemId="hidden",delta="PRIVATE"),
            packet("turn/completed", turn=dict(id="this-turn",status="completed")),
        ])
        codex.receive = lambda: next(packets)
        self.assertEqual(codex.turn("go", None, notify)[0], "checking")
        self.assertEqual([v for k,v in events if k=="delta"], ["checking"])
        self.assertEqual([v for k,v in events if k=="tool"][-1]["output"], "Python 3.13")
        self.assertNotIn("PRIVATE", str(events))

        events.clear()
        acp = object.__new__(AcpSession)
        acp.native, acp.cwd, acp.role, acp.workflow = "thread", Path.cwd(), "frontend", False
        def prompt(*args, event, **kw):
            for update in [
                dict(sessionUpdate="tool_call",toolCallId="sh",kind="execute",name="run_command",title="Run tests",
                     rawInput=dict(command="npm test"),status="in_progress"),
                dict(sessionUpdate="tool_call_update",toolCallId="sh",status="completed",
                     rawOutput=dict(exitCode=0,stdout="2 passed")),
                dict(sessionUpdate="agent_message_chunk",content=dict(type="text",text="done")),
            ]:
                event(dict(method="session/update",params=dict(sessionId="thread",update=update)))
            return dict(stopReason="end_turn")
        acp.call = prompt
        self.assertEqual(acp.turn("go", None, notify)[0], "done")
        start, end = (v for k,v in events if k=="tool")
        self.assertEqual((start["call_id"],start["command"],start["title"]), ("sh","npm test","Run tests"))
        self.assertEqual((end["call_id"],end["exit_code"],end["output"]), ("sh",0,"2 passed"))

    def test_worker_receipts_limit_output_and_exclude_raw_file_payloads(self):
        events = []
        turn = drivers.Turn("claude","review",Path.cwd(),lambda k,v: events.append(v) if k=="tool" else None)
        for name, inputs in [("Bash", {"command":'python --password "private-value secondword" --token=secretvalue'}),
                             ("Edit", {"file_path":"notes.md","old_string":"PRIVATE_SOURCE","new_string":"PRIVATE_SOURCE"})]:
            turn.receive({"type":"assistant","message":{"content":[{"type":"tool_use","id":name,"name":name,"input":inputs}]}})
            turn.receive({"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":name,
                         "content":"x"*10000 if name=="Bash" else "PRIVATE_SOURCE"}]}})
        for token in ("private-value", "secondword", "secretvalue", "PRIVATE_SOURCE"):
            self.assertNotIn(token, str(events))
        self.assertIn("notes.md", str(events))
        self.assertLess(len(events[1]["output"]), 5000)

    def test_codex_keeps_multiple_public_blocks(self):
        turn = drivers.Turn("gpt", "backend", Path.cwd(), lambda *_: None)
        for text in ["Implemented the endpoint.", "Ran the unit tests.", "[[IMPLEMENTED]]"]:
            turn.receive({"type":"item.completed","item":{"type":"agent_message","text":text}})
        public, marker = split_reply(turn.text)
        self.assertEqual(public.split(), "Implemented the endpoint. Ran the unit tests.".split())
        self.assertEqual(marker, "[[IMPLEMENTED]]")

    def test_claude_result_echo_of_multiple_text_blocks_is_not_repeated(self):
        turn = drivers.Turn("claude", "review", Path.cwd(), lambda *_: None)
        turn.receive({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Summary"},
            {"type": "text", "text": "Approved."},
        ]}})
        turn.receive({"type": "result", "subtype": "success", "result": "Summary\nApproved."})
        self.assertEqual(turn.text.split(), ["Summary", "Approved."])

    def test_standalone_read_request_can_follow_commentary(self):
        for actor in ("claude", "gpt"):
            for command in ("[[READ_MESSAGE 12 1]]", "[[LIST_MESSAGES 1]]", "[[LIST_LIBRARY 1]]",
                            "[[READ_LIBRARY " + "a" * 32 + " 0 32]]", "[[DOWNLOAD_LIBRARY " + "b" * 32 + "]]"):
                with self.subTest(actor=actor, command=command):
                    turn = drivers.Turn(actor, "review", Path.cwd(), lambda *_: None)
                    for text in ("Looking up the decision.", command):
                        if actor == "gpt":
                            turn.receive({"type":"item.completed","item":{"type":"agent_message","text":text}})
                        else:
                            turn.receive({"type":"assistant","message":{"content":[{"type":"text","text":text}]}})
                    self.assertEqual(turn.text, command)
                    turn.public("Looking up the decision.\n" + command, terminal=True)
                    self.assertEqual(turn.text, command)

    def test_drivers_stream_public_thoughts_without_chain_of_thought(self):
        # Claude: streams assistant text blocks, ignores thinking blocks and bare markers
        claude_events = []
        turn = drivers.Turn("claude", "review", Path.cwd(), lambda k, v: claude_events.append((k, v)))
        turn.receive({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "secret cot"},
            {"type": "text", "text": "正在核对接口字段。"},
        ]}})
        turn.receive({"type": "assistant", "message": {"content": [{"type": "text", "text": "[[APPROVED]]"}]}})
        turn.receive({"type": "result", "subtype": "success", "result": "正在核对接口字段。\n\n[[APPROVED]]"})
        self.assertEqual([v for k, v in claude_events if k == "delta"], ["正在核对接口字段。"])

        # Codex: streams agent_message commentary, skips bare terminal marker
        codex_events = []
        turn = drivers.Turn("gpt", "backend", Path.cwd(), lambda k, v: codex_events.append((k, v)))
        turn.receive({"type": "item.completed", "item": {"type": "agent_message", "text": "先新增路由处理函数。"}})
        turn.receive({"type": "item.completed", "item": {"type": "agent_message", "text": "[[IMPLEMENTED]]"}})
        self.assertEqual([v for k, v in codex_events if k == "delta"], ["先新增路由处理函数。"])

        # Gemini CLI: streams assistant message chunks live
        gemini_events = []
        turn = drivers.Turn("gemini", "idea", Path.cwd(), lambda k, v: gemini_events.append((k, v)))
        turn.receive({"type": "message", "role": "assistant", "content": "建议先补状态机校验，"})
        turn.receive({"type": "message", "role": "assistant", "content": "再写前端按钮。"})
        self.assertEqual("".join(v for k, v in gemini_events if k == "delta"), "建议先补状态机校验，再写前端按钮。")

        # Antigravity: streams commentary step_update (deduplicating cumulative text), ignores thinking
        ag_events = []
        turn = drivers.Turn("gemini", "backend", Path.cwd(), lambda k, v: ag_events.append((k, v)), account=True)
        turn.receive({"event": "step_update", "step_update": {"step_type": "thinking", "text": "internal thought"}})
        turn.receive({"event": "step_update", "step_update": {"step_type": "commentary", "text": "先修改订单"}})
        turn.receive({"event": "step_update", "step_update": {"step_type": "commentary", "text": "先修改订单接口"}})
        self.assertEqual([v for k, v in ag_events if k == "delta"], ["先修改订单", "接口"])


if __name__ == "__main__":
    unittest.main()
