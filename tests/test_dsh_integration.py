"""Simulated DSH profiles plus opt-in installed CLI checks against a loopback SSE fixture."""

import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from backend.agents import dsh, local_agents


@unittest.skipUnless(shutil.which("node"), "Node required for simulated DSH host")
class DesktopCatalogTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"DSH_HOME": str(root)}))
        self.profile = root / "profiles/desktop/cordis.patch.yml"
        self.profile.parent.mkdir(parents=True)
        # JSON is a YAML subset. The native host normally supplies the YAML parser.
        parser = root / "node_modules/yaml/index.js"
        parser.parent.mkdir(parents=True)
        parser.write_text("exports.parse = JSON.parse", "utf8")
        cli = root / "host.mjs"
        cli.write_text(f"import {{apply}} from '{Path(dsh.__file__).with_name('dsh_plugin.mjs').as_uri()}';\n" + """
const routes = new Map([['deepseek-account', []], ['deepseek-official', []],
                        ['cli', [{id:'working', name:'Working'}]]]);
const registry = {register(id, config) {
  if (routes.has(id) || id === 'bad') throw Error('private-provider-detail');
  routes.set(id, config.models);
}};
const llm = {
  listProviders: () => Array.from(routes.keys(), id => ({id})),
  listModels: async id => {
    if (id === 'deepseek-official') throw Error('private-provider-detail');
    return routes.get(id);
  },
  resolveModelInfo: async () => ({reasoning: {efforts: [{id:'high'}]}}),
};
let notify;
const agents = {create({agentOptions: {provider, model}, sessionId}) {
  if (!routes.get(provider)?.some(m => m.id === model) || routes.has('other')) throw Error('wrong route');
  const session = {seq:1, id:sessionId};
  return {agent:{session, whenIdle() {}, followup() {
    notify(session, {seq:1, type:'assistant/message', data:{message:{content:[{type:'text',text:'ok'}]}}});
    notify(session, {seq:2, type:'turn/end', data:{reason:{kind:'completed'}}});
  }}};
}};
apply({llm, agents, agentDefaultModel:{currentSelection: () => ({})}, sessions:{flush() {}},
       on: (_, fn) => notify = fn,
       get: key => ({piAiProviders: registry, appExit: code => process.exitCode = code})[key]});
""", "utf8")
        self.command = [shutil.which("node"), str(cli)]

    def test_desktop_routes_and_default_with_incomplete_live_catalog(self):
        entries = [
            dict(id="llm-pi-ai", config=dict(providers={
                "cli": dict(models=[dict(id="ignored")]),
                "bad": dict(models=[dict(id="ignored")]),
                "custom": dict(apiKeyEnv="private-reference", models=[dict(id="org/model", name="Demo")]),
            })),
            dict(id="agent-default-model", config=dict(provider="deepseek-account", model="saved")),
            dict(id="llm-deepseek", config=dict(models=[dict(id="declared")])),
            dict(id="unrelated", config=dict(providers={"other": dict(models=[dict(id="ignored")])})),
        ]
        self.profile.write_text(json.dumps(entries), "utf8")
        catalog = dsh.catalog(self.command, threading.Event())
        self.assertEqual(set(catalog["models"]), {"cli/working", "custom/org/model",
                                                   "deepseek-account/saved", "deepseek-official/declared"})
        self.assertEqual(catalog["models"]["custom/org/model"], {"high": "high"})
        self.assertEqual(catalog["model_labels"]["custom/org/model"], "Demo")
        self.assertIn("待验证", catalog["model_labels"]["deepseek-account/saved"])
        self.assertNotIn("private-", str(catalog))
        self.assertEqual(json.loads(self.profile.read_text("utf8")), entries)

    def test_absent_or_broken_desktop_profile_keeps_native_routes(self):
        for content in (None, "private-parse-error", '[{"id":"llm-pi-ai","disabled":true}]'):
            if content is not None:
                self.profile.write_text(content, "utf8")
            catalog = dsh.catalog(self.command, threading.Event())
            self.assertEqual(list(catalog["models"]), ["cli/working"])
            self.assertNotIn("private-", str(catalog))

    @unittest.skipUnless(os.name == "posix", "POSIX CLI wrappers")
    def test_dshu_wrapper_uses_its_own_desktop_profile(self):
        import shlex
        home = self.profile.parents[2]
        self.profile.write_text('[{"id":"agent-default-model","config":{"provider":"deepseek-account","model":"regular"}}]', "utf8")
        for name, folder in (("dshu", ".dsh-uncensored"), ("dsh-uncensored", "custom root")):
            wrapper = home / name
            wrapper.write_text(f'#!/bin/sh\nexec {shlex.join(self.command)} "$@"\n', "utf8")
            wrapper.chmod(0o755)
            profile = home / folder / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            profile.write_text(self.profile.read_text("utf8").replace("regular", "fork"), "utf8")
            with patch.dict(os.environ, HOME=str(home), DSH_UNCENSORED_HOME=str(home / folder) if name != "dshu" else ""):
                catalog = dsh.catalog([str(wrapper)], threading.Event())
                self.assertIn("deepseek-account/fork", catalog["models"])
                self.assertNotIn("deepseek-account/regular", catalog["models"])
                self.assertEqual(os.environ["DSH_HOME"], str(home))

    def test_dispatch_registers_selected_route_in_new_process_only(self):
        project = self.profile.parents[2]
        for package, method in (("dsh-agent", "installModelSelection"), ("dsh-llm", "createUserMessage")):
            stub = project / "node_modules/@deepseek-ai" / package / "index.js"
            stub.parent.mkdir(parents=True)
            stub.write_text(f"exports.{method} = arg => arg", "utf8")
        providers = {"custom": dict(models=[dict(id="org/model")]), "other": dict(models=[dict(id="other")])}
        self.profile.write_text(json.dumps([dict(id="llm-pi-ai", config=dict(providers=providers))]), "utf8")
        events = []
        answer, _ = local_agents.call(dict(kind="custom_cli", adapter="dsh", command=self.command),
                                      "test", None, project, dict(model="custom/org/model"),
                                      lambda kind, value: events.append((kind, value)), threading.Event())
        self.assertEqual(answer, "ok")
        self.assertIn(("model", "custom/org/model"), events)


def text_blocks(messages):
    """0.1 uses plain strings, 0.3 groups consecutive turns into content blocks."""
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            yield message["role"], content
        else:
            for block in content:
                if block["type"] == "text":
                    yield message["role"], block["text"]


@contextmanager
def mock_dsh(calls, hold=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers, body))
            if hold and len(calls) == 1:
                hold.wait(3)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            read = len(calls) == 1 and ("user", "read-fixture") in text_blocks(body["messages"])
            arguments = json.dumps({"file_path": "fixture.txt"})
            if self.path.endswith("/messages"):
                return self.messages_stream(body, read, arguments)
            if read:
                fn = dict(name="read", arguments=arguments)
                tool = dict(index=0, id="call_fixture", type="function", function=fn)
                delta, finish = dict(role="assistant", tool_calls=[tool]), "tool_calls"
            else:
                delta, finish = dict(role="assistant", content=f"reply-{len(calls)}"), "stop"
            for part, reason in ((delta, None), ({}, finish)):
                chunk = dict(id="fixture", object="chat.completion.chunk", model=body["model"], created=1,
                             choices=[dict(index=0, delta=part, finish_reason=reason)])
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

        def messages_stream(self, body, read, arguments):
            def emit(kind, **data):
                payload = json.dumps(dict(type=kind, **data))
                self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())

            emit("message_start", message=dict(id="fixture", role="assistant", model=body["model"],
                                               content=[], usage=dict(input_tokens=1, output_tokens=0)))
            if read:
                block = dict(type="tool_use", id="call_fixture", name="read", input={})
                delta = dict(type="input_json_delta", partial_json=arguments)
            else:
                block = dict(type="text", text="")
                delta = dict(type="text_delta", text=f"reply-{len(calls)}")
            emit("content_block_start", index=0, content_block=block)
            emit("content_block_delta", index=0, delta=delta)
            emit("content_block_stop", index=0)
            emit("message_delta", delta=dict(stop_reason="tool_use" if read else "end_turn"), usage=dict(output_tokens=1))
            emit("message_stop")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


@unittest.skipUnless(os.environ.get("WORKBENCH_TEST_DSH"), "optional isolated local DeepSeek Harness")
class InstalledDshTest(unittest.TestCase):
    def setUp(self):
        cli = Path(os.environ["WORKBENCH_TEST_DSH"]).resolve()
        node = shutil.which("node")
        if not cli.is_file() or not node:
            self.skipTest("local DSH or Node executable missing")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = root / "project"
        self.project.mkdir()
        self.calls = []
        self.release = threading.Event()
        self.release.set()
        target = self.enterContext(mock_dsh(self.calls, self.release))

        # Guard the Node socket boundary independently of the client's provider configuration.
        guard = root / "loopback.cjs"
        guard.write_text("""
const {Socket} = require('node:net');
const connect = Socket.prototype.connect;
const fixture = new URL(process.env.DEEPSEEK_BASE_URL);
Socket.prototype.connect = function(...args) {
  const params = Array.isArray(args[0]) ? args[0][0] : args[0];
  if ((params?.host ?? args[1]) !== '127.0.0.1' || String(params?.port ?? params) !== fixture.port) {
    require('node:fs').writeFileSync(require('node:path').join(__dirname, 'unexpected-network'), '');
    throw Error('Only connections to the test fixture are allowed');
  }
  return connect.apply(this, args);
};
""", "utf8")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT") if k in os.environ}
        paths = [Path(node).parent]
        if os.name == "nt":
            paths.append(Path(env["SystemRoot"]) / "System32")
        env.update({k: str(root) for k in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                          "XDG_CACHE_HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")})
        env.update(PATH=os.pathsep.join(map(str, paths)), NO_PROXY="127.0.0.1",
                   NODE_OPTIONS=f'--require="{guard.as_posix()}"', DSH_HOME=str(root / "dsh"),
                   DSH_TELEMETRY_DISABLED="1", DEEPSEEK_BASE_URL=target, DEEPSEEK_API_KEY="test-only")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(tempfile, "tempdir", str(root)))
        self.source = dict(kind="custom_cli", adapter="dsh", command=[str(cli)])
        self.cancel = threading.Event()
        timer = threading.Timer(40, self.cancel.set)
        self.addCleanup(timer.cancel)
        timer.start()

        self.addCleanup(lambda: self.assertFalse((root / "unexpected-network").exists()))
        catalog = dsh.catalog(self.source["command"], self.cancel)
        flash = ("deepseek-official/deepseek-flash", "deepseek-official/deepseek-v4-flash")
        self.model = next((model for model in flash if model in catalog["models"]), None)
        self.assertIsNotNone(self.model, catalog["models"])
        self.assertIn("deepseek", catalog["model_providers"][self.model].lower())
        self.assertFalse(self.calls, "listing models must not use the inference API")

    def test_resume_with_offline_deepseek_stream(self):
        sessions = self.project / ".agent" / "sessions" / "dsh"
        options = dict(model=self.model, session_dir=str(sessions))
        native = None
        for index, prompt in enumerate(("first-turn", "second-turn"), 1):
            events = []
            answer, sid = local_agents.call(self.source, prompt, native, self.project, options,
                                            lambda kind, value: events.append((kind, value)), self.cancel)
            self.assertEqual(answer.strip(), f"reply-{index}")
            self.assertTrue(sid)
            self.assertIn(("session", sid), events)
            self.assertIn(("model", self.model), events)
            self.assertEqual(events.count(("request_sent", "")), 1)
            if native:
                self.assertEqual(sid, native)
            native = sid

        self.assertTrue(any(sessions.rglob("session*.jsonl*")))
        self.assertFalse(any(Path(os.environ["DSH_HOME"]).rglob(f"*{native}*")))
        self.assertEqual(len(self.calls), 2)
        for path, headers, body in self.calls:
            if path.endswith("/v1/messages"):
                self.assertEqual(headers.get("x-api-key"), "test-only")
            else:
                self.assertTrue(path.endswith("/chat/completions"))
                self.assertEqual(headers.get("Authorization"), "Bearer test-only")
            self.assertTrue(body["stream"])
            self.assertEqual(body["model"], self.model.split("/", 1)[1])
        # DSH also injects a runtime-context snapshot in a separate user-role message.
        history = [(role, text) for role, text in text_blocks(self.calls[-1][2]["messages"])
                   if role == "assistant" or text in ("first-turn", "second-turn")]
        self.assertEqual(history, [("user", "first-turn"), ("assistant", "reply-1"), ("user", "second-turn")])

    def test_live_steer_is_sent_once_on_same_session(self):
        self.release.clear()
        self.addCleanup(self.release.set)
        release, calls = self.release, self.calls
        outcomes, events = [], []
        (self.project / "fixture.txt").write_text("fixture-content-839", "utf8")

        class Inbox:
            inflight = None

            def take(self):
                if calls and not self.inflight and not outcomes:
                    self.inflight = 27
                    return "inserted-progress"

            def settle(self, outcome):
                outcomes.append(outcome)
                self.inflight = None
                release.set()

        def notify(*args):
            events.append(args)

        notify.steering = lambda: nullcontext(Inbox())
        answer, sid = local_agents.call(self.source, "read-fixture", None, self.project, {"model":self.model},
                                        notify, self.cancel)
        self.assertEqual(outcomes, ["accepted"])
        self.assertEqual([e[1] for e in events if e[0] == "session"], [sid])
        self.assertEqual(len(calls), 2)
        self.assertEqual(answer.strip(), "reply-2")
        self.assertEqual(json.dumps(calls[1][2]["messages"]).count("inserted-progress"), 1)

    def test_native_read_reaches_workflow_and_review(self):
        (self.project / "fixture.txt").write_text("fixture-content-839", "utf8")
        events = []
        options = dict(model=self.model, workflow_step=True)
        with local_agents.dispatch(self.source, self.project, options, self.cancel, role="review") as send:
            answer, _ = send("read-fixture", None, lambda kind, value: events.append((kind, value)))
        self.assertEqual(answer.strip(), "reply-2")
        self.assertEqual(len(self.calls), 2)
        messages = self.calls[-1][2]["messages"]
        if self.calls[-1][0].endswith("/messages"):
            result, = [block for item in messages if item["role"] == "user"
                       for block in item["content"] if block["type"] == "tool_result"]
            self.assertEqual(result["tool_use_id"], "call_fixture")
            self.assertFalse(result.get("is_error"))
            self.assertIn("fixture-content-839", "".join(b["text"] for b in result["content"] if b["type"] == "text"))
        else:
            result, = [item for item in messages if item["role"] == "tool"]
            self.assertEqual(result["tool_call_id"], "call_fixture")
            self.assertIn("fixture-content-839", result["content"])
        self.assertIn(("read", "fixture.txt"), events)
        for event, statuses in (("tool", ["in_progress", "completed"]), ("workflow_tool", ["started", "completed"])):
            receipts = [item for kind, item in events if kind == event]
            self.assertEqual([item["status"] for item in receipts], statuses)
            for receipt in receipts:
                self.assertEqual(receipt["name"], "read")
                self.assertEqual(receipt["call_id"], "call_fixture")
                self.assertEqual(receipt["paths"], ["fixture.txt"])
