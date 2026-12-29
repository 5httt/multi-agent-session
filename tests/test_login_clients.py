"""Exercise the real HTTP and terminal boundaries with disposable, offline clients."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from tests.test_framework import FrameworkFixture


CLIENT = r"""
import json, os, sys, time
from pathlib import Path

mode, receipt, *args = sys.argv[1:]
done = Path(receipt)

def wait_for_browser():
    end = time.monotonic() + 12
    while not done.exists():
        assert time.monotonic() < end
        time.sleep(.02)

def read_key():
    if os.name == 'nt':
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ('\x00', '\xe0'):
            return {'P':'down', 'H':'up'}[msvcrt.getwch()]
        if ch == '\x1b':
            ch += msvcrt.getwch() + msvcrt.getwch()
    else:
        ch = sys.stdin.read(1)
        if ch == '\x1b':
            ch += sys.stdin.read(2)
    return {'\x1b[B':'down', '\x1b[A':'up', '\n':'enter', '\r':'enter'}[ch]

if mode == 'early-exit' and args == ['auth', 'login']:
    for fd in (0, 1, 2):
        os.close(fd)
    time.sleep(.25)
    os._exit(29)
elif mode in ('opencode', 'early-exit') and args[0] == 'models':
    assert done.exists()
    print('sample/model')
elif args in (['auth', 'login'], ['acp', '--login']):
    assert sys.stdin.isatty() and sys.stdout.isatty()
    if mode == 'opencode':
        assert args == ['auth', 'login']
        if os.name != 'nt':
            import tty
            tty.setraw(sys.stdin.fileno())
        print('Select a provider\r\n\x1b[32m❯ Alpha\x1b[0m\r\n  ○ Beta\r', flush=True)
        assert [read_key() for _ in range(3)] == ['down', 'up', 'enter']
    if mode == 'manual':
        print('https://accounts.example.test/login')
        assert input('Paste authorization code: ') == '4/test-only'
        done.touch()
    else:
        print('Visit https://accounts.example.test/device\r\nDevice code: SAMPLE-42', file=sys.stderr, flush=True)
        wait_for_browser()
else:
    for line in sys.stdin:
        req = json.loads(line)
        if req['method'] == 'initialize':
            method = dict(id='fixture', name='Fixture', type='terminal', args=['--login'])
            if mode in ('notify', 'reply'):
                method['type'] = 'agent'
            caps = {} if Path(__file__).name == 'codebuddy' else {'auth':{'status':{}}}
            result = dict(protocolVersion=1, agentCapabilities=caps, authMethods=[method])
        elif req['method'] == 'authenticate':
            url = 'https://accounts.example.test/confirm?state=fixture-only'
            if mode == 'notify':
                print(json.dumps(dict(method='_codebuddy.ai/authUrl', params=dict(authUrl=url))), flush=True)
                wait_for_browser()
                result = {}
            else:
                result = dict(authUrl=url, authenticated=False)
        elif req['method'] == 'auth/status':
            result = dict(state='authenticated' if done.exists() else 'unauthenticated')
        elif req['method'] == '_codebuddy.ai/getUserInfo':
            result = dict(isLoggedIn=done.exists())
        else:
            result = dict(sessionId='fake')
        print(json.dumps(dict(id=req['id'],result=result)), flush=True)
"""


class LoginClientTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        env = {key: os.environ[key] for key in ("SystemRoot", "TEMP", "TMP", "TMPDIR") if key in os.environ}
        env.update(HOME=home, USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, XDG_CONFIG_HOME=home, PYTHONUTF8="1")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        super().setUp()
        self.use_http()

    def register(self, name, mode, *, adapter=None):
        script = self.root / ("codebuddy-lite-wb.mjs" if name.startswith("WorkBuddy") else name.split("-")[0])
        script.write_text(CLIENT, encoding="utf8")
        receipt = self.root / (name + ".done")
        command = [sys.executable, str(script), mode, str(receipt)]
        source = dict(source_kind="custom_cli", adapter=adapter) if adapter else dict(source_kind="acp")
        if not adapter:
            command.append("acp")
        agent = self.api("POST", "/api/agents", dict(name=name, command=command, **source))
        return "/api/agents/" + agent["id"], receipt

    def until(self, path, condition):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            data = self.api("GET", path)
            if condition(data):
                return data
            time.sleep(.04)
        self.fail(f"Unexpected login state at {path}: {data}")

    def start_terminal(self, url, method="fixture"):
        pending = self.api("POST", url + "/login", {"method_id": method})
        self.assertTrue(pending["login_pending"])
        self.assertIn("login_input", pending)
        attempt = pending["login_input"]["attempt_id"]
        for page in ("/login", "/models"):
            self.assertEqual(self.api("GET", url + page)["login_input"]["attempt_id"], attempt)
        clients = self.api("GET", "/api/accounts")["clients"]
        client = next(c for c in clients if c.get("agent_id") == url.split("/")[-1])
        self.assertEqual(client["login_input"]["attempt_id"], attempt)
        return "/api/login-attempts/" + attempt

    def test_opencode_menu_and_kimi_device_code(self):
        for name in ("opencode", "kimi"):
            with self.subTest(client=name):
                url, done = self.register(name, name, adapter="opencode" if name == "opencode" else None)
                try:
                    path = self.start_terminal(url, "native" if name == "opencode" else "fixture")
                    if name == "opencode":
                        menu = self.until(path, lambda v: v["status"] == "terminal" and v["menu"])["menu"]
                        self.assertIn("Alpha", " ".join(menu))
                        for key in ("down", "up", "enter"):
                            self.api("POST", path, {"key": key})
                    device = self.until(path, lambda v: v["status"] == "device")
                    self.assertEqual(device["device_code"], "SAMPLE-42")
                    self.assertEqual(device["login_url"], "https://accounts.example.test/device")
                    self.assertNotIn("SAMPLE-42", json.dumps(self.api("GET", "/api/accounts")))
                finally:
                    done.touch()
                state = self.until(url + "/login", lambda v: not v["login_pending"])
                self.assertEqual(state["login"], "logged_in")
                self.assertEqual(self.api("GET", path)["status"], "idle")

    def test_new_acp_terminal_without_a_client_specific_adapter(self):
        url, done = self.register("future-client", "manual")
        path = self.start_terminal(url)
        prompt = self.until(path, lambda v: v["status"] == "waiting")
        self.assertEqual(prompt["login_url"], "https://accounts.example.test/login")
        self.api("POST", path, {"code": "4/test-only"})
        result = self.until(url + "/login", lambda v: not v["login_pending"])
        self.assertEqual(result["login"], "logged_in")
        self.assertTrue(done.exists())
        self.assertNotIn("4/test-only", json.dumps(self.api("GET", url)))

    def test_terminal_eof_before_failed_exit_is_not_success(self):
        url, _ = self.register("early-exit", "early-exit", adapter="opencode")
        self.api("POST", url + "/login", {"method_id": "native"})
        result = self.until(url + "/login", lambda v: not v["login_pending"])
        self.assertNotEqual(result["login"], "logged_in")
        self.assertTrue(result.get("detail"))

    def test_workbuddy_and_codebuddy_browser_notifications_and_direct_replies(self):
        for name in ("WorkBuddy", "codebuddy"):
            for mode in ("notify", "reply"):
                with self.subTest(client=name, mode=mode):
                    url, done = self.register(name + "-" + mode, mode)
                    try:
                        self.api("POST", url + "/login", {"method_id": "fixture"})
                        pending = self.until(url + "/login", lambda v: v.get("login_url") or not v["login_pending"])
                        self.assertTrue(pending["login_pending"])
                        self.assertEqual(pending["login_url"], "https://accounts.example.test/confirm?state=fixture-only")
                        self.assertNotIn("fixture-only", json.dumps(self.api("GET", url)))
                    finally:
                        done.touch()
                    # Without ACP auth/status, simulate the user checking the client after returning.
                    if mode == "reply" and name == "codebuddy":
                        self.api("POST", url + "/check", {})
                    result = self.until(url + "/login", lambda v: not v["login_pending"])
                    self.assertFalse(result.get("login_url"))
                    self.assertEqual(result["login"], "logged_in")

    def test_native_configuration_only_clients_do_not_start_login(self):
        for name in ("pi", "dsh", "dshu", "qwen", "aider", "json", "text"):
            with self.subTest(client=name):
                agent = self.api("POST", "/api/agents", dict(name=name, source_kind="custom_cli",
                                 adapter="dsh" if name == "dshu" else name, command=[str(self.root / name)]))
                url = "/api/agents/" + agent["id"]
                catalog = self.api("GET", url + "/models")
                self.assertEqual(catalog["auth_methods"], [])
                self.assertEqual(bool(catalog.get("can_refresh_models")), name in ("pi", "dsh", "dshu"))
                if name == "dshu":
                    self.assertIn("uncensored", catalog["client_name"].lower())
                self.assertNotIn("login_input", catalog)
                with patch("backend.agents.installations.authenticate") as launch, self.assertRaises(HTTPError) as error:
                    self.api("POST", url + "/login", {})
                self.assertEqual(error.exception.code, 409)
                error.exception.close()
                launch.assert_not_called()
