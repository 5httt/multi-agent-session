import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend.agents import local_agents, pi_provider
from backend.workbench import ApiError


# A simulated CLI reads its own models.json. No user Pi installation or keychain is invoked.
FAKE_PI = r"""
import json, os, sys
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

args = sys.argv
prompt = sys.stdin.read()
provider = args[args.index("--provider") + 1]
model = args[args.index("--model") + 1]
agent = Path(os.environ["PI_CODING_AGENT_DIR"])
config = json.loads((agent / "models.json").read_text("utf8"))["providers"][provider]
assert len(config["models"]) == 1 and config["models"][0]["id"] == model
assert "PI_MOCK_UPSTREAM" not in os.environ
assert "--api-key" not in args
key = config["apiKey"]
headers = {"Authorization": "Bearer " + key}
url = config["baseUrl"]
body = dict(model=model, messages=[{"role":"user","content":prompt}], stream=True)
if config["api"] == "anthropic-messages":
    url += "/v1/messages"
    headers = {"x-api-key": key}
elif config["api"] == "google-generative-ai":
    url += "/models/" + model + ":streamGenerateContent?alt=sse"
    headers = {"x-goog-api-key": key}
    body = dict(contents=body["messages"])
elif config["api"] == "openai-responses":
    url += "/responses"
else:
    url += "/chat/completions"
def query(data, auth):
    with urlopen(Request(url, data=json.dumps(data).encode(), headers=auth), timeout=5) as r:
        return r.read().decode().strip()
try:
    query(body, {})
    raise AssertionError("unauthorized call succeeded")
except HTTPError as e:
    assert e.code == 403
reply = query(body, headers)
message = dict(agent=str(agent), session=os.environ["PI_CODING_AGENT_SESSION_DIR"],
               reply=reply, native=args[args.index("--session-id")+1], model=model, url=url)
print(json.dumps(dict(type="message_end",message=dict(
    role="assistant",stopReason="stop",content=[dict(type="text",text=json.dumps(message))]))))
"""


@contextmanager
def mock_provider(calls, *, openai_stream=False, before_reply=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers, data))
            if before_reply:
                before_reply(len(calls))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if openai_stream:
                for delta, reason in [({"role":"assistant","content":f"reply-{len(calls)}"}, None), ({}, "stop")]:
                    chunk = dict(id="fixture", object="chat.completion.chunk", model=data["model"],
                                 created=1, choices=[dict(index=0, delta=delta, finish_reason=reason)])
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self.wfile.write(b"data: forwarded\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


class PiProviderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.calls = []
        url = self.enterContext(mock_provider(self.calls))
        self.provider = dict(id="abc", protocol="openai_compatible", base_url=url, enabled=True,
                             models={"vendor/alpha": {"high": "high"}}, secret_ref="env:PI_MOCK_UPSTREAM")
        self.src = dict(kind="custom_cli", command=[sys.executable, "-I", "-B", "-c", FAKE_PI], adapter="pi",
                        provider=self.provider, pi_data_root=str(self.root / "sessions"))
        self.enterContext(patch.dict(os.environ, PI_MOCK_UPSTREAM="test-key-for-upstream"))

    def run_turn(self, native=None, **params):
        opts = dict(model="vendor/alpha", effort="high")
        opts.update(params)
        out, sid = local_agents.call(self.src, "prompt", native, self.root, opts, lambda *_: None, threading.Event())
        self.assertNotIn("test-key-for-upstream", out)
        data = json.loads(out)
        self.assertEqual(data["reply"], "data: forwarded")
        self.assertEqual(data["native"], sid)
        self.assertFalse(Path(data["agent"]).exists())
        return data

    def test_bound_pi_forwards_to_selected_provider_and_keeps_session_across_dispatches(self):
        self.provider.update(base_url=self.provider["base_url"] + "/proxy/v1", extra_body={"top_p": 0.4})
        first = self.run_turn()
        second = self.run_turn(first["native"])
        self.assertEqual(first["session"], second["session"])
        self.assertTrue(Path(first["session"]).is_relative_to(self.root / "sessions"))
        self.assertEqual(first["native"], second["native"])
        self.assertEqual(len(self.calls), 2)
        for path, headers, body in self.calls:
            self.assertEqual(path, "/proxy/v1/chat/completions")
            self.assertEqual(headers["Authorization"], "Bearer test-key-for-upstream")
            self.assertEqual(body["model"], "vendor/alpha")
            self.assertEqual(body["top_p"], 0.4)
            self.assertEqual(body["messages"][0]["content"], "prompt")

    def test_project_session_dir_changes_only_pi_history(self):
        directory = self.root / ".agent" / "sessions" / "示例 pi"
        directory.mkdir(parents=True)
        first = self.run_turn(session_dir=str(directory))
        resumed = self.run_turn(first["native"], session_dir=str(directory))
        self.assertEqual([Path(turn["session"]) for turn in (first, resumed)], [directory] * 2)
        self.assertFalse((self.root / "sessions").exists())
        self.assertFalse((directory / "models.json").exists())

    def test_protocols_use_their_native_endpoint_and_auth_header(self):
        for protocol, params, path, header in (
            ("openai_compatible", {"api": "responses"}, "/v1/responses", "Authorization"),
            ("anthropic", {}, "/v1/messages", "x-api-key"),
            ("gemini_api", {}, "/v1beta/models/vendor%2Falpha:streamGenerateContent?alt=sse", "x-goog-api-key"),
            ("ollama", {}, "/v1/chat/completions", "Authorization"),
        ):
            with self.subTest(protocol=protocol):
                self.provider.update(protocol=protocol)
                self.run_turn(**params)
                got, headers, _ = self.calls[-1]
                self.assertEqual(got, path)
                self.assertIn("test-key-for-upstream", headers[header])

    def test_rejects_unavailable_provider_or_model_without_spawning(self):
        pi_provider.validate(self.provider, None, require_model=False)
        pi_provider.validate(dict(self.provider, models={}), "manual")
        for changes, model in (({}, None), ({}, "another/model"), ({"protocol":"webhook"}, "vendor/alpha"),
                               ({"enabled":False}, "vendor/alpha"), ({"extra_body":{"model":"x"}}, "vendor/alpha")):
            with self.subTest(changes=changes, model=model), self.assertRaises(ApiError):
                src = dict(self.src, provider=dict(self.provider, **changes))
                with local_agents.dispatch(src, self.root, dict(model=model), threading.Event()):
                    self.fail("invalid binding accepted")
        self.assertEqual(self.calls, [])

    def test_temporary_endpoint_is_scoped_to_one_model_and_closes_even_after_errors(self):
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with pi_provider.connect(self.src, self.root, {"model": "vendor/alpha"}) as env:
                directory = Path(env["PI_CODING_AGENT_DIR"])
                text = (directory / "models.json").read_text("utf8")
                self.assertNotIn("test-key-for-upstream", text)
                self.assertNotIn(self.provider["base_url"], text)
                cfg = json.loads(text)["providers"]["workbench"]
                uri = cfg["baseUrl"] + "/chat/completions"
                headers = {"Authorization": "Bearer " + cfg["apiKey"]}
                for url, name in [(uri,"other"), (uri + "/unrelated","vendor/alpha")]:
                    request = Request(url, data=json.dumps(dict(model=name)).encode(), headers=headers)
                    with self.assertRaises(HTTPError) as exc:
                        urlopen(request, timeout=2)
                    self.assertEqual(exc.exception.code, 400)
                    exc.exception.close()
                raise RuntimeError("interrupted")
        self.assertFalse(directory.exists())
        self.assertEqual(self.calls, [])

    def test_unbound_pi_continues_using_its_own_config(self):
        script = """import sys,json,os
assert '--provider' not in sys.argv and sys.argv[sys.argv.index('--model')+1]=='test/selected'
assert os.environ['PI_CODING_AGENT_DIR']=='native-fixture'
assert os.path.realpath(os.environ['PI_CODING_AGENT_SESSION_DIR'])==os.path.join(os.path.realpath(os.getcwd()), '.agent', 'sessions', 'pi')
print(json.dumps(dict(type='message_end',message=dict(role='assistant',content=[dict(type='text',text='local')]))))
"""
        src = dict(kind="custom_cli", command=[sys.executable, "-I", "-B", "-c", script], adapter="pi")
        opts = dict(model="test/selected", session_dir=str(self.root / ".agent" / "sessions" / "pi"))
        with patch.dict(os.environ, PI_CODING_AGENT_DIR="native-fixture", PI_CODING_AGENT_SESSION_DIR="old"):
            reply, _ = local_agents.call(src, "prompt", None, self.root, opts,
                                         lambda *_: None, threading.Event())
            self.assertEqual(os.environ["PI_CODING_AGENT_SESSION_DIR"], "old")
        self.assertEqual(reply, "local")
        self.assertFalse(self.calls)


@unittest.skipUnless(os.environ.get("WORKBENCH_TEST_PI"), "optional isolated local Pi client")
class InstalledPiTest(unittest.TestCase):
    def setUp(self):
        cli = Path(os.environ["WORKBENCH_TEST_PI"])
        node = shutil.which("node")
        if not cli.is_file() or not node:
            self.skipTest("local Pi or Node executable missing")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = root / "project"
        project.mkdir()
        # Enforce loopback at the Node socket boundary too, independent of Pi's offline option.
        guard = root / "loopback.cjs"
        guard.write_text("""
const {Socket} = require('node:net');
const fs = require('node:fs');
const connect = Socket.prototype.connect;
Socket.prototype.connect = function(...args) {
  const params = Array.isArray(args[0]) ? args[0][0] : args[0];
  if ((params?.host ?? args[1]) !== '127.0.0.1') {
    fs.writeFileSync('unexpected-network', '');
    throw Error('Only loopback connections are allowed by this test');
  }
  return connect.apply(this, args);
};
""", "utf8")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT") if k in os.environ}
        paths = [Path(node).parent]
        if os.name == "nt":
            paths.append(Path(env["SystemRoot"]) / "System32")
        env.update({k: str(root) for k in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                                          "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "PI_CODING_AGENT_DIR")})
        env.update(PATH=os.pathsep.join(map(str, paths)), PI_OFFLINE="1", NO_PROXY="127.0.0.1",
                   NODE_OPTIONS=f'--require="{guard.as_posix()}"')
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(tempfile, "tempdir", str(root)))
        calls = []
        self.before_reply = lambda count: None
        target = self.enterContext(mock_provider(calls, openai_stream=True, before_reply=lambda n: self.before_reply(n)))
        api = dict(id="fixture", protocol="openai_compatible", base_url=target, models={"fixture/model": {}})
        command = [str(cli), "--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-tools",
                   "--no-prompt-templates", "--no-themes"]
        src = dict(kind="custom_cli", command=command, adapter="pi", provider=api, pi_data_root=str(root / "sessions"))
        cancel = threading.Event()
        timer = threading.Timer(40, cancel.set)
        self.addCleanup(timer.cancel)
        timer.start()
        self.src, self.project, self.cancel, self.calls = src, project, cancel, calls

    def test_installed_pi_exposes_only_the_tools_selected_in_the_workbench(self):
        src = dict(self.src, command=[part for part in self.src["command"] if part not in ("--no-tools", "--no-extensions")])
        for mode, expected in (("no-tools", set()), ("read-only", {"read", "grep", "find", "ls"}),
                               ("edit", {"read", "grep", "find", "ls", "write", "edit"}),
                               ("edit-shell", {"read", "grep", "find", "ls", "write", "edit", "bash", "powershell"})):
            with self.subTest(mode=mode):
                opts = dict(model="fixture/model", native_permissions=dict(mode=mode, trust="ignore"))
                local_agents.call(src, "test", None, self.project, opts, lambda *_:None, self.cancel)
                tools = self.calls[-1][2].get("tools") or []
                self.assertEqual({tool["function"]["name"] for tool in tools}, expected)
        self.assertFalse((self.project / "unexpected-network").exists())

    def test_two_calls_with_an_offline_pi_and_mock_openai_stream(self):
        src, project, cancel, calls = self.src, self.project, self.cancel, self.calls
        sessions = project / ".agent" / "sessions" / "pi"
        options = dict(model="fixture/model", session_dir=str(sessions))
        native = None
        for index in (1, 2):
            answer, sid = local_agents.call(src, f"turn-{index}", native, project, options,
                                            lambda *_: None, cancel)
            self.assertEqual(answer.strip(), f"reply-{index}")
            self.assertTrue(sid)
            if native:
                self.assertEqual(native, sid)
            native = sid
        self.assertTrue(any(sessions.rglob(f"*{native}*.jsonl")))
        self.assertFalse(Path(src["pi_data_root"]).exists())
        self.assertFalse((project / "unexpected-network").exists())
        self.assertEqual([call[0] for call in calls], ["/v1/chat/completions"] * 2)
        body = calls[-1][2]
        self.assertEqual(body["model"], "fixture/model")
        messages = []
        for message in body["messages"]:
            if message["role"] in ("user", "assistant"):
                content = message["content"]
                if isinstance(content, list):
                    content = "".join(part["text"] for part in content if part["type"] == "text")
                messages.append((message["role"], content))
        self.assertEqual(messages, [("user", "turn-1"), ("assistant", "reply-1"), ("user", "turn-2")])

    def test_offline_rpc_steer_is_seen_exactly_once_in_the_same_pi_session(self):
        first_call = threading.Event()
        accepted = threading.Event()
        def hold_first(count):
            if count == 1:
                first_call.set()
                accepted.wait(4)
        self.before_reply = hold_first
        delivery = []
        class Inbox:
            inflight = None
            def take(self):
                if first_call.is_set() and not self.inflight and not delivery:
                    self.inflight = 1
                    return "check-progress"
            def settle(self, result):
                self.inflight = None
                delivery.append(result)
                accepted.set()
        def notify(*args):
            pass
        notify.steering = lambda: nullcontext(Inbox())
        answer, sid = local_agents.call(self.src, "working", None, self.project, {"model":"fixture/model"},
                                        notify, self.cancel)
        self.assertEqual(delivery, ["accepted"])
        self.assertIn("reply-2", answer)
        self.assertEqual(len(self.calls), 2)
        reply, resumed = local_agents.call(self.src, "follow-up", sid, self.project, {"model":"fixture/model"},
                                           notify, self.cancel)
        self.assertEqual(sid, resumed)
        self.assertEqual(reply.strip(), "reply-3")
        history = json.dumps(self.calls[-1][2]["messages"])
        self.assertEqual(history.count("check-progress"), 1)
        self.assertIn("working", history)
        self.assertFalse((self.project / "unexpected-network").exists())
