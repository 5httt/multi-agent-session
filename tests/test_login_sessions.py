"""Exercise the real login HTTP and terminal boundaries using disposable clients."""
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from tests.test_framework import FrameworkFixture


class LoginTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()
        self.enterContext(patch("backend.agents.runner_catalog.login_status", return_value="needs_login"))
        self.enterContext(patch("backend.agents.runner_catalog.gemini_access", return_value=("ready", None)))
        self.scripts = {}
        self.enterContext(patch("backend.agents.drivers._launcher", side_effect=lambda a: self.scripts[a]))

    def client(self, actor, script):
        path = self.root / (actor + ".py")
        path.write_text("import sys, os, time, json\nfrom pathlib import Path\n" + script, encoding="utf8")
        self.scripts[actor] = [sys.executable, "-u", str(path)]

    def http(self, path, data=None):
        return self.api("GET" if data is None else "POST", "/api/" + path, data)

    def until(self, path, check):
        for _ in range(120):
            result = self.http(path)
            if check(result):
                return result
            time.sleep(.05)
        self.fail(f"{path} did not transition (status {result.get('status')})")

    def start(self, account, body=None):
        response = self.http(f"accounts/{account}/login", body or {})
        return "login-attempts/" + response["login_input"]["attempt_id"]

    def test_device_mode_and_manual_code_are_separate_and_one_shot(self):
        self.client("gpt", """
assert sys.argv[1:] == ['login', '--device-auth']
print('1. Open https://example.test/codex/device')
print('2. Enter this one-time code in your browser:')
print('    ABCD-EFGH')
time.sleep(30)
""")
        self.client("claude", """
assert sys.argv[1:] == ['auth', 'login']
print('https://example.test/manual?state=private-fixture')
print('Paste code here if prompted:', end='', flush=True)
assert input() == 'valid-sample'
Path(__file__).with_suffix('.ok').touch()
print('authorized valid-sample')
""")
        with self.assertRaises(HTTPError) as err:
            self.start("gpt", {"method_id": "not-advertised"})
        self.assertEqual(err.exception.code, 400)
        err.exception.close()
        device = self.start("gpt", {"method_id": "device"})
        manual = self.start("claude")
        self.assertNotEqual(manual, device)
        info = self.until(device, lambda d: d["status"] == "device")
        self.assertEqual(info["device_code"], "ABCD-EFGH")
        self.assertEqual(info["login_url"], "https://example.test/codex/device")
        self.until(manual, lambda d: d["status"] == "waiting")
        self.assertEqual(self.start("claude"), manual)
        summary = str(self.http("accounts"))
        for value in ("ABCD-EFGH", "private-fixture"):
            self.assertNotIn(value, summary)
        for target, data in [(device, {"code": "wrong"}), (manual, {"key": "up"}), (manual, {"key": "shell"}),
                             (manual, {"code": "bad\ncommand"}), (manual, {"code": "bad", "cancel": True})]:
            with self.assertRaises(HTTPError) as err:
                self.http(target, data)
            self.assertIn(err.exception.code, (400, 409))
            err.exception.close()
        self.assertEqual(self.http(manual, {"code": "valid-sample"})["status"], "submitted")
        self.until(manual, lambda d: d["status"] == "idle")
        self.assertTrue((self.root / "claude.ok").exists())
        self.assertNotIn("valid-sample", str(self.http("accounts")))
        self.assertEqual(self.http(device, {"cancel": True})["status"], "cancelling")
        self.until(device, lambda d: d["status"] == "idle")

    def test_acp_json_and_split_manual_prompt_can_share_a_login(self):
        self.client("gemini", """
assert sys.argv[1:] == ['--acp']
assert not sys.stdin.isatty() and os.environ['NO_BROWSER'] == 'true'
for method in ['initialize', 'authenticate']:
    request = json.loads(input())
    assert request['method'] == method
    if method == 'authenticate':
        print('Authorize: https://accounts.google.com/o/oauth2/auth?state=example')
        print('Enter the auth', end='', flush=True)
        time.sleep(.1)
        print('orization code: ', end='', flush=True)
        assert input() == '4/manual-sample'
        Path(__file__).with_suffix('.ok').touch()
    print(json.dumps({'id':request['id'],'result':{}}), flush=True)
""")
        attempt = self.start("gemini-cli")
        info = self.until(attempt, lambda d: d["status"] == "waiting")
        self.assertIn("accounts.google.com", info["login_url"])
        self.http(attempt, {"code": "4/manual-sample"})
        self.until(attempt, lambda d: d["status"] == "idle")
        self.assertTrue((self.root / "gemini.ok").exists())

    def test_manual_retry_and_a_link_without_a_trailing_newline(self):
        self.client("claude", """
print("Your verification code expires shortly.")
print("https://example.test/auth?state=single", end="", flush=True)
assert input() == "sample-1"
print("Paste the author", end="", flush=True)
time.sleep(.15)
assert input("ization code: ") == "sample-2"
Path(__file__).with_suffix('.ok').touch()
""")
        path = self.start("claude")
        info = self.until(path, lambda d: d["status"] == "browser")
        self.assertEqual(info["login_url"], "https://example.test/auth?state=single")
        self.assertIsNone(info["device_code"])
        self.http(path, {"code": "sample-1"})
        self.until(path, lambda d: d["status"] == "waiting")
        self.http(path, {"code": "sample-2"})
        self.until(path, lambda d: d["status"] == "idle")
        self.assertTrue((self.root / "claude.ok").exists())

    def test_named_profile_has_its_own_input_and_environment(self):
        self.client("claude", """
assert os.environ.get('ANTHROPIC_API_KEY') is None
print("Paste authorization code:", end="", flush=True)
directory = Path(os.environ["CLAUDE_CONFIG_DIR"])
assert input() == directory.name
(directory/'received').touch()
""")
        ids = [self.http("accounts", {"runner": "claude", "label": f"Named {i}"})["id"] for i in range(2)]
        from backend.agents import agent_sources
        ready = agent_sources.subprocess.CompletedProcess([], 0, '{"status":"logged_in","models":{"fixture":{}}}')
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-for-named-profile"}), \
             patch.object(agent_sources.subprocess, "run", return_value=ready):
            attempts = [self.start(aid) for aid in ids]
            self.assertNotEqual(*attempts)
            for aid, attempt in reversed(list(zip(ids, attempts))):
                self.until(attempt, lambda d: d["status"] == "waiting")
                self.http(attempt, {"code": aid})
                self.until(attempt, lambda d: d["status"] == "idle")
                self.assertTrue((self.root / "accounts" / aid / "received").exists())
            self.until("accounts", lambda d: all(a['status'] == 'logged_in' for a in d["accounts"] if a["id"] in ids))
