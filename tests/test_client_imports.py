"""Import local clients through HTTP, then check the chosen model at the process boundary."""

import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.agents import dsh, local_agents
from backend.agents.installations import BUNDLED_WORKBUDDY
from tests.test_framework import FrameworkFixture


PEER = """
import json, sys

def emit(**payload):
    print(json.dumps(payload), flush=True)

kind, *args = sys.argv[1:]
if kind in ("kimi", "workbuddy"):
    selected = "first"
    for line in sys.stdin:
        request = json.loads(line)
        method, params = request["method"], request["params"]
        result = {}
        if method == "initialize":
            result = dict(protocolVersion=1, agentCapabilities={}, authMethods=[])
        elif method == "session/new":
            result = dict(sessionId="fixture", configOptions=[dict(
                id="deployment", type="select", category="model", currentValue=selected,
                options=[dict(group="team", name="Team", options=[dict(value="team/chat", name="Chat")])])])
        elif method == "session/set_config_option":
            assert params["configId"] == "deployment"
            selected = params["value"]
            result = dict(configOptions=[dict(id="deployment", currentValue=selected)])
        elif method == "session/prompt":
            update = dict(sessionUpdate="agent_message_chunk", content=dict(type="text", text=kind+" "+selected))
            emit(method="session/update", params=dict(sessionId="fixture", update=update))
            result = dict(stopReason="end_turn")
        emit(jsonrpc="2.0", id=request["id"], result=result)
elif kind == "dsh":
    assert args[:3] == ["--profile", "headless", "--patch"]
    with open(args[3], encoding="utf-8") as f:
        assert json.load(f)[-1]["insert"][0]["name"].endswith("dsh_plugin.mjs")
    request = json.loads(sys.stdin.readline())
    if request.get("catalog"):
        emit(workbench="dsh", type="catalog", models=[dict(id="team/chat", name="Chat", provider="Team", efforts=["high"])])
    else:
        sid = "session-12345678-1234-1234-1234-123456789abc"
        emit(workbench="dsh", type="session", id=sid, model=request["model"])
        emit(workbench="dsh", type="sent")
        if request["session_id"]:
            assert request["session_id"] == sid, "expected same session"
            assert request["prompt"].startswith("继续本次任务。"), repr(request["prompt"][:50])
            emit(workbench="dsh", type="done", text=kind+" "+request["model"])
        else:
            emit(workbench="dsh", type="done", text="[[LIST_MESSAGES 1]]")
elif kind == "pi" and "rpc" in args:
    request = json.loads(sys.stdin.readline())
    emit(id=request["id"], success=True, data=dict(models=[dict(provider="team", id="chat")]))
elif kind == "pi" and args[0] == "auth":
    emit(status="ready", authType="api_key")
elif kind == "opencode" and args[0] == "models":
    print("team/chat")
else:
    text = kind + " " + args[args.index("--model")+1]
    if kind == "pi":
        sys.stdin.read()
        emit(type="message_end", message=dict(role="assistant", content=[dict(type="text", text=text)]))
    elif kind == "qwen":
        emit(type="result", subtype="success", session_id="fixture", result=text)
    elif kind == "opencode":
        emit(type="text", sessionID="fixture", part=dict(text=text))
    elif kind == "aider":
        print(text)
"""


class ClientImportTests(FrameworkFixture, unittest.TestCase):
    def test_dsh_rejects_incomplete_foreign_or_failed_turns(self):
        sid = "session-12345678-1234-1234-1234-123456789abc"
        source = dict(kind="custom_cli", adapter="dsh", command=["dsh"])
        for message in (dict(type="session", id="different"), dict(type="done", text="orphan"),
                        dict(type="error", message="api_key=not-for-display")):
            with self.subTest(message=message), patch.object(dsh, "_client") as factory:
                peer = factory.return_value.__enter__.return_value
                peer.receive.side_effect = [dict(workbench="dsh", **message)]
                with self.assertRaises(RuntimeError) as exc:
                    local_agents.call(source, "test", sid, self.root, {}, lambda *_: None, threading.Event())
                self.assertNotIn("not-for-display", str(exc.exception))
        with patch.object(dsh, "_client") as factory, self.assertRaises(ValueError):
            local_agents.call(source, "test", "../outside", self.root, {}, lambda *_: None, threading.Event())
        factory.assert_not_called()

    def test_discover_register_select_and_dispatch_each_local_adapter(self):
        self.use_http()
        root = self.root.resolve() / "client installations"
        folder = root / "bin"
        folder.mkdir(parents=True)
        executables = ("pi", "opencode", "qwen", "aider", "kimi", "node", "dsh")
        for name in executables:
            entry = folder / (name + ".cmd" if os.name == "nt" else name)
            entry.touch()
            entry.chmod(0o755)
        bundle = root / BUNDLED_WORKBUDDY
        bundle.parent.mkdir(parents=True)
        bundle.touch()
        self.enterContext(patch.dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"]))

        # Resolve the exact discovered command to an isolated peer. Never pass a prompt through cmd.exe.
        spawn = subprocess.Popen

        def launch(command, *args, **kwargs):
            executable = Path(command[0])
            if executable.stem.lower() in executables:
                self.assertEqual(executable.parent, folder)
                kind = executable.stem
                if kind == "node":
                    self.assertEqual(Path(command[1]), bundle)
                    kind = "workbuddy"
                command = [sys.executable, "-I", "-B", "-X", "utf8", "-c", PEER, kind, *command[1:]]
            return spawn(command, *args, **kwargs)

        self.enterContext(patch.object(subprocess, "Popen", new=launch))
        scan = dict(directory=str(root))
        items = self.api("POST", "/api/agents/discover", scan)["profiles"]
        cases = [("pi", "Pi"), ("opencode", "OpenCode"), ("qwen", "Qwen Code"), ("dsh", "DeepSeek Harness"),
                 ("aider", "Aider"), ("kimi", "Kimi Code"), ("workbuddy", "WorkBuddy")]
        imported_ids = {}
        for seat, title in cases:
            with self.subTest(client=title):
                item = next(row for row in items if row["name"] in (seat, title))
                imported = self.api("POST", "/api/agents/import", dict(scan, candidate_id=item["candidate_id"],
                                                                     verify=item["kind"] == "acp"))
                aid = imported["id"]
                imported_ids[item["candidate_id"]] = aid
                registered = self.api("GET", "/api/agents")["agents"]
                clients = self.api("GET", "/api/accounts")["clients"]
                self.assertEqual([a["client_name"] for a in registered if a["id"] == aid], [title])
                self.assertEqual([c["client_name"] for c in clients if c.get("agent_id") == aid], [title])
                self.api("POST", "/participants", dict(id=seat, agent_id=aid))
                url = "/api/agents/" + aid + "/models"
                if seat in ("qwen", "aider"):
                    self.assertEqual(self.api("GET", url)["source"], "manual")
                else:
                    catalog = self.api("POST", url + "/refresh", {})
                    if seat == "dsh":
                        self.assertEqual(catalog["auth_methods"], [])
                        self.assertEqual(catalog["login_status"], "external")
                        self.assertEqual(catalog["model_options"][0]["efforts"], ["auto", "high"])
                        self.assertEqual(catalog["model_options"][0]["provider"], "Team")
                    self.assertIn("team/chat", [model["id"] for model in catalog["model_options"]])
                    self.assertEqual(self.api("GET", url)["model_options"], catalog["model_options"])
                self.api("PATCH", "/participants/" + seat, dict(overrides={"model": "team/chat"}))
                self.send("@" + seat + " say which model")
                self.wait(lambda snap: any(event["text"] == seat + " team/chat" for event in snap["events"]))
        rescanned = self.api("POST", "/api/agents/discover", scan)["profiles"]
        self.assertEqual({row["candidate_id"]: row.get("agent_id") for row in rescanned}, imported_ids)
