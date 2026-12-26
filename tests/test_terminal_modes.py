"""Registered CLI clients use the same per-project and per-seat permissions as built-ins."""

import json
import sys
import threading
import unittest
from urllib.error import HTTPError

from backend.agents import local_agents
from tests.test_framework import FrameworkFixture


class TerminalModes(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()

    def add(self, adapter, command=None):
        agent = self.api("POST", "/api/agents", dict(name="Test " + adapter, source_kind="custom_cli",
                         command=command or [sys.executable, "-I", "-B", "-c", "pass"], adapter=adapter))
        self.api("POST", "/participants", dict(id=adapter, agent_id=agent["id"]))
        return "/participants/" + adapter + "/native-permissions", agent["id"]

    def test_terminal_clients_have_distinct_controls_and_no_free_form_flags(self):
        for adapter, mode in (("pi", "read-only"), ("opencode", "edit"), ("qwen", "plan"), ("aider", "ask")):
            with self.subTest(adapter=adapter):
                url, aid = self.add(adapter)
                info = self.api("GET", url)
                self.assertEqual(info["client"], adapter)
                self.assertIn(mode, info["modes"])
                self.assertEqual(info["effective"], {})
                patch = dict(client=adapter, scope="seat", agent_id=aid, mode=mode)
                self.assertEqual(self.api("PATCH", url, patch)["effective"], {"mode":mode})
                for changes in (dict(mode=["bad"]), dict(mode="--help"), dict(command="custom"), dict(approval="never")):
                    with self.assertRaises(HTTPError) as err:
                        self.api("PATCH", url, dict(patch, **changes))
                    self.assertEqual(err.exception.code, 400)
                with self.assertRaises(HTTPError) as err:
                    self.api("PATCH", url, dict(patch, client="codex"))
                self.assertEqual(err.exception.code, 409)
                self.assertEqual(self.api("PATCH", url, dict(patch, mode=None))["effective"], {})
        url, _ = self.add("text")
        self.assertIsNone(self.api("GET", url)["client"])

    def test_pi_project_defaults_and_seat_overrides_reach_dispatch(self):
        log = self.root / "pi-args.json"
        peer = """import json,sys
from pathlib import Path
request = json.loads(sys.stdin.buffer.readline())
assert request["type"] == "prompt"
Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]), encoding="utf8")
print(json.dumps(dict(id=request["id"],type="response",success=True)))
print(json.dumps(dict(type="message_end",message=dict(role="assistant",content=[dict(type="text",text="ok")]))))
print(json.dumps(dict(type="agent_end")))
"""
        url, aid = self.add("pi", [sys.executable, "-I", "-B", "-c", peer, str(log)])
        self.api("POST", "/participants", dict(id="peer", agent_id=aid))
        other = "/participants/peer/native-permissions"
        self.api("PATCH", url, dict(scope="project", client="pi", mode="read-only", trust="ignore", skills="off"))
        seat = dict(scope="seat", client="pi", mode="edit", skills="default")
        self.api("PATCH", other, seat)
        self.assertEqual(self.api("GET", url)["effective"]["mode"], "read-only")
        self.assertEqual(self.api("GET", other)["effective"], dict(mode="edit", trust="ignore", skills="default"))
        with self.assertRaises(HTTPError):
            self.api("PATCH", other, dict(seat, trust="--approve"))
        self.send("@peer 测试")
        snap = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] not in ("queued", "running"))
        self.assertEqual(snap["runs"][-1]["status"], "completed", snap["runs"][-1]["error"])
        args = json.loads(log.read_text("utf8"))
        self.assertIn("--no-approve", args)
        self.assertNotIn("--no-skills", args)
        self.assertEqual(args[args.index("--tools")+1], "read,grep,find,ls,edit,write")
        self.api("PATCH", other, dict(seat, mode=None, skills=None))
        self.assertEqual(self.api("GET", other)["effective"], self.api("GET", url)["effective"])

    def test_native_options_translate_to_real_command_arguments(self):
        script = """import sys,json
adapter,*args=sys.argv[1:]
with open('flags','w',encoding='utf8') as f: json.dump(args,f)
if adapter == 'pi':
    sys.stdin.read()
    print(json.dumps(dict(type='message_end',message=dict(role='assistant',content=[dict(type='text',text='ok')]))))
elif adapter == 'qwen':
    print(json.dumps(dict(type='result',subtype='success',session_id='s',result='ok')))
else:
    print('ok')
"""
        def flags(adapter, **opts):
            src = dict(kind="custom_cli", command=[sys.executable, "-I", "-B", "-c", script, adapter], adapter=adapter)
            local_agents.call(src, "test", None, self.root, {"native_permissions":opts}, lambda *_:None, threading.Event())
            return json.loads((self.root / "flags").read_text("utf8"))

        self.assertNotIn("--tools", flags("pi"))
        self.assertNotIn("--approve", flags("pi"))
        args = flags("pi", mode="read-only", trust="ignore", skills="off", context_files="off")
        self.assertEqual(args[args.index("--tools")+1], "read,grep,find,ls")
        self.assertTrue(set(["--no-mcp", "--no-extensions", "--no-approve", "--no-skills", "--no-context-files"]) <= set(args))
        self.assertIn("--no-tools", flags("pi", mode="no-tools"))
        self.assertIn("--approve", flags("pi", trust="trust"))
        args = flags("qwen", mode="plan")
        self.assertEqual(args[args.index("--approval-mode")+1], "plan")
        args = flags("aider", mode="ask", lint="off", shell_suggestions="off")
        self.assertIn("--no-auto-lint", args)
        self.assertIn("--no-suggest-shell-commands", args)
        self.assertEqual(args[args.index("--chat-mode")+1], "ask")
