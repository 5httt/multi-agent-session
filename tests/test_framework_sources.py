"""Real loopback HTTP and subprocess probes. Credentials and workspaces are disposable."""

import base64
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unittest
import uuid
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from tests.test_framework import FrameworkFixture
from tests.test_room import workbench_browser
from backend import room_app
from backend.agents import agent_sources, local_agents, model_providers


def workbuddy_launcher(root):
    launcher = root / ("WorkBuddyAI.exe" if os.name == "nt" else "WorkBuddyAI")
    launcher.touch()
    launcher.chmod(0o755)


class SourceTests(FrameworkFixture, unittest.TestCase):
    def _login_channel(self, attempt):
        browser = workbench_browser(self.server)

        def channel(data=None):
            req = Request(self.host + "/api/login-attempts/" + attempt,
                          data=json.dumps(data).encode() if data else None, headers={"Content-Type": "application/json"})
            with browser.open(req, timeout=3) as response:
                self.assertEqual(response.headers.get("Cache-Control"), "no-store")
                return json.load(response)
        return channel

    def _until_login(self, read, condition):
        for _ in range(100):
            value = read()
            if condition(value):
                return value
            time.sleep(.03)
        self.fail("login state did not change in time")

    def test_antigravity_browser_code_reaches_only_the_originating_terminal(self):
        wb = self.service.workbench
        wb._save_connection("account", dict(wb.catalog["gemini"], login="needs_login", models={},
                                            model_source="antigravity", cli_status="unchecked", cli_detail=""))
        route = "/api/accounts/google-quota/login"
        page = "https://accounts.google.com/o/oauth2/v2/auth?state=mock-login-state"
        script = f"""
import sys
from pathlib import Path
if sys.argv[1:] == ['login', '--status']:
    sys.exit(0 if Path({str(self.root / 'accepted')!r}).exists() else 1)
assert sys.argv[1:] == ['login', '--no-browser']
assert sys.stdin.isatty()
print('{page}', file=sys.stderr)
print('Paste authorization code: ', file=sys.stderr, end='', flush=True)
assert input() == '4/mock-only+code'
Path({str(self.root / 'accepted')!r}).touch()
print('secret-echo-should-never-leave-process')
"""
        self.enterContext(patch("backend.agents.antigravity.launcher", return_value=[sys.executable, "-c", script]))
        quota = self.enterContext(patch("backend.agents.antigravity.quota", return_value=("needs_login", "unchecked", "")))
        self.enterContext(patch("backend.agents.antigravity.model_catalog", return_value=({"fake": {}}, "fake")))
        start = self.request("POST", "/api/agents/gemini/login", {})
        attempt = start["login_input"]["attempt_id"]
        channel = self._login_channel(attempt)
        self.assertEqual(self.request("POST", route, {})["login_input"]["attempt_id"], attempt)
        waiting = self._until_login(channel, lambda data: data["status"] == "waiting")
        self.assertEqual(waiting["login_url"], page)
        with self.assertRaises(HTTPError) as err:
            self.request("GET", "/api/login-attempts/" + attempt)
        self.assertEqual(err.exception.code, 403)
        err.exception.close()
        accounts = self.request("GET", "/api/accounts")["accounts"]
        self.assertNotIn("mock-login-state", str(accounts))
        self.assertEqual(next(a for a in accounts if a["id"] == "google-quota")["login_input"],
                         {"attempt_id": attempt, "status": "waiting", "label": "Antigravity"})
        for code in ["bad\ncommand", page, "x" * 4097]:
            with self.assertRaises(HTTPError) as err:
                channel(dict(code=code))
            self.assertEqual(err.exception.code, 400)
            self.assertNotIn(code, err.exception.read().decode())
            err.exception.close()
        quota.return_value = "unknown", "unknown", "还未取得额度"
        submit = dict(code="4/mock-only+code")
        self.assertEqual(channel(submit), {"status": "submitted"})
        with self.assertRaises(HTTPError) as err:
            channel(submit)
        self.assertEqual(err.exception.code, 409)
        err.exception.close()
        result = self._until_login(lambda: self.request("GET", "/api/agents/gemini/login"),
                                   lambda data: not data["login_pending"])
        self.assertTrue((self.root / "accepted").exists())
        self.assertEqual(result["login"], "logged_in")
        self.assertIsNone(result["login_error"])
        self.assertEqual(channel(), {"status": "idle"})
        self.assertNotIn("mock-only", str(self.request("GET", "/api/accounts")))

    def test_inactive_antigravity_account_legacy_prompt_cancel_and_retry(self):
        script = """
import sys
if sys.argv[1:] == ['login', '--no-browser']:
    sys.exit('unknown command "login"')
assert sys.argv[1:] == ['acp', '--login']
print('https://accounts.google.com.example.invalid/auth?state=ignore')
print('https://accounts.google.com@other.invalid/ignore')
print('Enter the \\x1b[32mauthorization code\\x1b[0m: ', end='', flush=True)
assert input() == 'mock-2'
"""
        self.enterContext(patch("backend.agents.antigravity.launcher", return_value=[sys.executable, "-c", script]))
        check = self.enterContext(patch.object(agent_sources.subprocess, "run",
            return_value=agent_sources.subprocess.CompletedProcess([], 0, '{"status":"logged_in","models":{"mock":{}}}')))
        sources = self.service.framework.sources
        route = "/api/accounts/google-quota/login"
        self.assertNotEqual("google-quota", self.service.workbench.default_account_id("gemini"))
        with self.service.tx() as db:
            db.execute("UPDATE auth_accounts SET status='logged_in',models=? WHERE id='google-quota'",
                       (json.dumps({"previous": {}}),))
        old = self.request("POST", route, {})["login_input"]["attempt_id"]
        channel = self._login_channel(old)
        worker = sources.logins["google-quota"]
        waiting = self._until_login(channel, lambda data: data["status"] == "waiting")
        self.assertIsNone(waiting["login_url"])
        self.assertEqual(channel(dict(cancel=True)), {"status": "cancelling"})
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(channel(), {"status": "idle"})
        check.assert_not_called()
        self.assertEqual(sources.one("auth_accounts", "google-quota")["models"], {"previous": {}})
        new = self.request("POST", route, {})["login_input"]["attempt_id"]
        worker = sources.logins["google-quota"]
        self.assertNotEqual(new, old)
        channel = self._login_channel(new)
        self._until_login(channel, lambda data: data["status"] == "waiting")
        with self.assertRaises(HTTPError) as err:
            self._login_channel(old)(dict(code="stale"))
        self.assertEqual(err.exception.code, 409)
        err.exception.close()
        self.assertEqual(channel(dict(code="mock-2")), {"status": "submitted"})
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(check.call_args.args[0][-1], "check")
        self.assertEqual(sources.one("auth_accounts", "google-quota")["models"], {"mock": {}})

    def test_antigravity_timeout_closes_input_without_replaying_login(self):
        with patch("backend.agents.antigravity.launcher", return_value=[sys.executable, "-c", "import time; time.sleep(10)"]), \
             patch("backend.agents.runner_catalog.LOGIN_TIMEOUT", .2):
            login = self.request("POST", "/api/accounts/google-quota/login", {})["login_input"]
            channel = self._login_channel(login["attempt_id"])
            self._until_login(channel, lambda d: d["status"] == "idle")
            with self.assertRaises(HTTPError) as err:
                channel({"code": "too-late"})
            self.assertEqual(err.exception.code, 409)
            err.exception.close()

    def test_accounts_are_addressable_by_their_client_in_the_registered_directory(self):
        isolated = self.request("POST", "/api/accounts", {"runner":"gpt","label":"Team"})
        for mode in ("gemini_cli", "account"):
            wb = self.service.workbench
            wb._save_connection(mode, dict(wb.catalog["gemini"], cli_status="ready", cli_detail=None))
            inventory = self.request("GET", "/api/accounts")
            directory = self.request("GET", "/api/agents")["agents"]
            by_id = {a["id"]: a for a in directory}
            self.assertEqual(by_id["gpt"]["client_name"], "Codex")
            self.assertEqual(by_id["gemini"]["client_name"], "Antigravity" if mode == "account" else "Gemini CLI")
            real = {a["id"]: a for a in inventory["accounts"] if a["id"] == a["login_account_id"]}
            self.assertIn(isolated["id"], real)
            for aid, account in real.items():
                self.assertTrue(account["agent_ids"], aid)
                for registered in account["agent_ids"]:
                    self.assertEqual(by_id[registered]["login_account_id"], aid)
                    self.assertEqual(by_id[registered]["client_name"], account["client_name"])
                    models = self.request("GET", f"/api/agents/{registered}/models")
                    self.assertEqual(models["login_account_id"], aid)
            self.assertEqual(directory, self.request("GET", "/api/agents")["agents"])

    def test_pi_uses_assigned_provider_or_native_catalog_without_login(self):
        a = self.request("POST", "/api/agents", dict(name="Pi", source_kind="custom_cli", adapter="pi",
                                                      command=["pi"]))
        url = "/api/agents/" + a["id"]
        native = self.request("GET", url + "/models")
        self.assertEqual(native["auth_methods"], [])
        with patch.object(agent_sources.installations, "authenticate") as login, self.assertRaises(HTTPError) as err:
            self.request("POST", url + "/login", {})
        self.assertEqual(err.exception.code, 409)
        err.exception.close()
        login.assert_not_called()
        p = self.request("POST", "/api/providers", dict(name="Chosen", protocol="openai_compatible", base_url=self.url))
        with self.service.tx() as db:
            db.execute("UPDATE providers SET models=? WHERE id=?", (json.dumps({"team-model":{}}),p["id"]))
        self.request("PATCH", url, {"provider_id":p["id"], "model":"team-model"})
        cat = self.request("GET", url + "/models")
        self.assertEqual((cat["source"], cat["provider_id"], cat["login_status"]), ("pi", p["id"], "configured"))
        self.assertEqual(cat["models"], {"team-model":{}})
        self.assertEqual(self.request("GET", url + "/capabilities")["permissions"], ["native"])
        self.api("POST", "/participants", dict(id="tester", agent_id=a["id"]))
        fw = self.service.framework
        with self.service.tx() as db:
            room = self.service.find(db, self.rid)
            opts, src = fw.effective(db, room, fw.participant(db, room, "tester"), {})
        self.assertEqual((src["kind"],src["adapter"],src["provider"]["id"]), ("custom_cli","pi",p["id"]))
        self.assertEqual(src["pi_data_root"], str(self.root.resolve()/"pi-sessions"))
        self.request("PATCH",url,{"provider_id":None,"model":None})
        with patch.object(agent_sources.installations,"cli_catalog",return_value={"models":{"deepseek/chat":{}},"login_status":"configured"}):
            cat = self.request("POST",url + "/models/refresh",{})
        self.assertEqual(cat["models"], {"deepseek/chat":{}})
        self.assertFalse(cat["auth_methods"])

    def test_desktop_return_rechecks_acp_and_clears_stale_pending_only_on_confirmed_auth(self):
        src = self.service.framework.sources
        a = self.request("POST","/api/agents",dict(name="WorkBuddy",source_kind="acp",command=["node","codebuddy-lite-wb.mjs"]))
        aid = a["id"]
        src.save_local_catalog(a, dict(auth_methods=[dict(id="portal",type="agent",name="Portal")],
                                       dispatch_status="needs_login",dispatch_error="old error"))
        url = "/api/agents/" + aid
        registered = threading.Event()
        def pending(agent, method, cancel, on_url):
            on_url("https://www.workbuddy.ai/login/started?platform=workbuddy-ai&state=temp")
            registered.set()
            cancel.wait(5)
            raise RuntimeError("cancelled")
        catalog = dict(models={"route":{}},model_labels={"route":"Primary"},model_providers={"route":"Team"},
                       login_status="available")
        with patch.object(agent_sources.installations,"authenticate",side_effect=pending), \
             patch.object(agent_sources.installations,"acp_catalog",side_effect=[
                 catalog, dict(catalog, login_status="logged_in", session_status="verified")]):
            try:
                self.request("POST",url + "/login",{})
                self.assertTrue(registered.wait(1))
                self.assertTrue(self.request("POST",url + "/check",{})["login_pending"])
                checked = self.request("POST",url + "/check",{})
                self.assertFalse(checked["login_pending"])
                self.assertEqual(checked["login"],"logged_in")
            finally:
                src.close_local_logins()
        result = self.request("GET",url + "/models")
        self.assertEqual(result["model_options"][0]["provider"],"Team")
        self.assertEqual(result["login_status"],"logged_in")
        self.assertIsNone(result.get("login_url"))
        self.assertFalse(result.get("login_error"))

    def test_workbuddy_public_login_check_keeps_no_personal_data_or_session_material(self):
        from backend.agents.installations import acp_catalog
        script = self.root / "codebuddy-lite-wb.mjs"
        script.write_text("""
import sys,json
for line in sys.stdin:
    req=json.loads(line)
    info={"protocolVersion":1,"agentCapabilities":{},"authMethods":[{"id":"login"}]}
    reply={"initialize":info, "session/new":{"sessionId":"fixture"},
           "_codebuddy.ai/getUserInfo":{"userInfo":{"userId":"private-user"}}}
    print(json.dumps(dict(id=req['id'],result=reply[req['method']])),flush=True)
""", encoding="utf8")
        info = acp_catalog("Buddy", [sys.executable, str(script)])
        self.assertEqual(info["login_status"], "logged_in")
        self.assertNotIn("private-user",json.dumps(info))

    def test_workbuddy_uses_native_desktop_catalog_for_probe_and_dispatch(self):
        from backend.agents import installations
        base = self.root / "WorkBuddyAI"
        script = base / "versions" / "5.12.4" / installations.BUNDLED_WORKBUDDY
        script.parent.mkdir(parents=True)
        workbuddy_launcher(base)
        script.write_text("""
import json, os, sys
active = 'fast-model'
ready = False
for line in sys.stdin:
    req = json.loads(line)
    method, p = req['method'], req['params']
    if method == 'initialize':
        result = dict(protocolVersion=1, agentCapabilities={'loadSession': True}, authMethods=[dict(id='external')])
    elif method == '_codebuddy.ai/getUserInfo':
        ready = True
        result = dict(userInfo={'userId':'do-not-copy'})
    elif method in ('session/new', 'session/load'):
        ids = ['fast-model']
        if ready and os.environ.get('ACC_PRODUCT_CONFIG_PATH'):
            ids = ['deepseek-v4.1-flash-sg','deepseek-v4.1-flash']
        result = dict(sessionId='wb',configOptions=[
            dict(category='model',id='model',type='select',currentValue=active,
                 options=[dict(value=k,name='Deepseek-V4.1-Flash') for k in ids]),
            dict(category='thought_level',id='level',type='select',currentValue='low',options=[dict(value='low')])])
    elif method == 'session/set_config_option':
        assert p['value'] in ids
        active = p['value']
        result = dict(configOptions=[dict(id='model',currentValue=active)])
    elif method == 'session/prompt':
        update = dict(sessionUpdate='agent_message_chunk',content=dict(type='text',text='selected '+active))
        print(json.dumps(dict(method='session/update',params=dict(sessionId='wb',update=update))),flush=True)
        result = {'stopReason':'end_turn'}
    else:
        result = {}
    print(json.dumps(dict(id=req['id'],result=result)),flush=True)
""", encoding="utf8")
        command = [sys.executable, str(script), *installations.WORKBUDDY_ARGS]
        config = self.root / ".workbuddy-ai" / "product-snapshots" / "acc-product-config-v3-test.json"
        config.parent.mkdir(parents=True)
        ids = ["deepseek-v4.1-flash", "deepseek-v4.1-flash-sg", "not-advertised"]
        config.write_text(json.dumps(dict(productName="WorkBuddy AI", dataFolderName=".workbuddy-ai",
            agents=[dict(name="cli", models=ids)], models=[dict(id=i) for i in ids])), "utf8")
        agent = self.request("POST", "/api/agents", dict(name="Buddy", source_kind="acp", command=command))
        url = "/api/agents/" + agent["id"] + "/models/refresh"
        with patch.object(Path, "home", return_value=self.root):
            self.assertEqual(installations.workbuddy_env(command, {}), {"ACC_PRODUCT_CONFIG_PATH": str(config.resolve())})
            catalog = self.request("POST", url, {})
            self.assertEqual(catalog["login_status"], "logged_in")
            self.assertEqual(set(catalog["models"]), set(ids[:2]))
            self.assertEqual(len({o["name"] for o in catalog["model_options"]}), 2)
            self.assertNotIn("do-not-copy", json.dumps(catalog))
            self.api("POST","/participants",dict(id="buddy",agent_id=agent["id"],overrides={"model":"Deepseek-V4.1-Flash"}))
            self.send("@buddy choose")
            self.wait(lambda snap: any(event["text"] == "selected " + ids[0] for event in snap["events"]))

    def test_workbuddy_invalid_snapshot_and_manual_environment_are_ignored(self):
        from backend.agents import installations
        base = self.root / "WorkBuddyAI"
        path = base / installations.BUNDLED_WORKBUDDY
        path.parent.mkdir(parents=True)
        path.touch()
        workbuddy_launcher(base)
        command = ["node", str(path), *installations.WORKBUDDY_ARGS]
        config = self.root / ".workbuddy-ai" / "product-snapshots" / "acc-product-config-v3-test.json"
        config.parent.mkdir(parents=True)
        with patch.object(Path, "home", return_value=self.root):
            for bad in ("{", "[]", '{"dataFolderName":".workbuddy","agents":[{}]}'):
                config.write_text(bad, "utf8")
                self.assertEqual(installations.workbuddy_env(command, {}), {})
            env = {"ACC_PRODUCT_CONFIG_PATH": "custom.json"}
            self.assertEqual(installations.workbuddy_env(command, env), env)
            self.assertEqual(installations.workbuddy_env(["kimi", "acp"], {}), {})

    def test_workbuddy_catalog_error_is_distinct_from_auth_required(self):
        from contextlib import nullcontext
        from unittest.mock import Mock
        from backend.agents import installations, native_turns
        cmd = ["node", "codebuddy-lite-wb.mjs"]
        client = Mock()
        client.call.return_value = {"userInfo":{"userId":"private"}}
        for code, session in ((-32603, None), (-32000, "rejected")):
            failure = native_turns.RpcError("WorkBuddy", "session/new", {"code":code,"message":"failure"})
            with patch.object(installations, "acp_probe", return_value=nullcontext((client, {"agentCapabilities":{}}))), \
                    patch.object(native_turns, "acp_config_call", side_effect=failure):
                result = installations.acp_catalog("WorkBuddy", cmd)
            self.assertEqual(result["login_status"], "logged_in")
            self.assertEqual(result.get("session_status"), session)
            self.assertTrue(result["catalog_error"])
            self.assertNotIn("models", result)
            self.assertNotIn("private", json.dumps(result))

    def test_catalog_alone_cannot_clear_rejection_or_finish_account_switch(self):
        src = self.service.framework.sources
        agent = self.request("POST","/api/agents",dict(name="WorkBuddy",source_kind="acp",command=["codebuddy"]))
        url = "/api/agents/" + agent["id"]
        src.save_local_catalog(agent, dict(login_status="logged_in", auth_methods=[dict(id="portal")]))
        src.save_local_catalog(agent, dict(dispatch_status="needs_login", dispatch_error="rejected"))
        catalog = src.save_local_catalog(agent, dict(login_status="available", models={"fast":{}}))
        self.assertEqual(catalog["login_status"], "needs_login")
        self.assertEqual(catalog["login_error"], "rejected")
        src.save_local_catalog(agent, dict(login_status="logged_in"))
        def pending(agent, method, cancel, on_url):
            cancel.wait(4)
        with patch.object(agent_sources.installations,"authenticate",side_effect=pending), \
             patch.object(agent_sources.installations,"acp_catalog",return_value={"login_status":"logged_in"}):
            try:
                self.request("POST",url + "/login",{})
                self.assertTrue(self.request("POST",url + "/check",{})["login_pending"])
                self.request("POST",url + "/login/cancel",{})
                self.assertFalse(self.request("GET",url + "/login")["login_pending"])
            finally:
                src.close_local_logins()

    def test_workbuddy_explicit_login_status_and_pi_incomplete_model_entries(self):
        from backend.agents import installations, runner_catalog
        from unittest.mock import Mock
        client = Mock()
        for reply, expected in (({"isLoggedIn": True}, "logged_in"),
                                ({"userInfo":{"isLoggedIn":False, "userId":"stale"}}, "needs_login"),
                                ({"userInfo":{}}, None)):
            client.call.return_value = reply
            self.assertEqual(installations.codebuddy_auth_status(client, ["codebuddy.cmd"]), expected)
        body = {"id":"catalog","success":True,"data":{"models":[
            None, {"id":"missing"}, {"provider":"p","id":""},
            {"provider":"p","id":"one","thinkingLevelMap":"unknown"}]}}
        with patch.object(runner_catalog,"_command",side_effect=[
                agent_sources.subprocess.CompletedProcess([],0,json.dumps(body),""),
                agent_sources.subprocess.CompletedProcess([],0,"null","")]):
            result = installations.cli_catalog("pi", ["pi"])
        self.assertEqual(result["models"], {"p/one":{"off":"off"}})
        self.assertEqual(result["login_status"], "available")

    def test_live_failure_overrides_local_catalog_until_a_successful_dispatch(self):
        script = self.root / "native-peer.py"
        gate = self.root / "outcome"
        script.write_text("""
import json,sys
from pathlib import Path
for line in sys.stdin:
    msg=json.loads(line)
    method=msg['method']
    if method=='initialize':
        result={'protocolVersion':1,'agentCapabilities':{},'authMethods':[]}
    elif method=='session/new': result={'sessionId':'s'}
    elif method=='session/prompt':
        outcome=Path(sys.argv[1]).read_text()
        if outcome=='ok':
            print(json.dumps(dict(method='session/update',params=dict(sessionId='s', update=dict(sessionUpdate='agent_message_chunk',content=dict(type='text',text='recovered'))))),flush=True)
            result={'stopReason':'end_turn'}
        else: result={'stopReason':'refusal','_meta':{'codebuddy.ai/errorMessage':json.dumps({'message':outcome})}}
    else: result={}
    print(json.dumps({'id':msg['id'],'result':result}),flush=True)
""", encoding="utf8")
        a = self.request("POST", "/api/agents", dict(name="Buddy", source_kind="acp", command=[sys.executable, str(script), str(gate)]))
        url = "/api/agents/" + a["id"]
        self.api("POST", "/participants", dict(id="buddy", agent_id=a["id"]))
        self.request("POST", url + "/models/refresh", {})
        outcomes = [("safety policy refusal", "available"), ("Authentication required", "needs_login"),
                    ("402 Insufficient Balance", "quota_exhausted"), ("ok", "available")]
        for i, (outcome, expected) in enumerate(outcomes, 1):
            gate.write_text(outcome)
            self.send("@buddy probe")
            self.wait(lambda s: len(s["runs"]) == i and s["runs"][-1]["status"] not in ("queued","running"))
            self.assertEqual(self.request("POST", url + "/models/refresh", {})["login_status"], expected)

    def test_switch_waits_for_pending_client_login(self):
        self.enterContext(patch("backend.agents.runner_catalog.run_login"))
        sources = self.service.framework.sources
        started, finish = threading.Event(), threading.Event()
        models = {"agy-model": {}}
        def login(*args, **kwargs):
            started.set()
            self.assertTrue(finish.wait(4))
            return agent_sources.subprocess.CompletedProcess([], 0, json.dumps({
                "status": "logged_in", "models": models, "detail": "ok"}), "")
        with patch.object(agent_sources.subprocess, "run", side_effect=login), patch(
            "backend.agents.antigravity.inspect", return_value=dict(
                self.service.workbench.catalog["gemini"], login="needs_login", model_source="antigravity",
                models={}, cli_status="unchecked", cli_detail="")):
            state = self.request("POST", "/api/accounts/google-quota/login", {})
            self.assertEqual(state["status"], "logging_in")
            self.assertTrue(started.wait(1))
            worker = sources.logins["google-quota"]
            try:
                with self.assertRaises(HTTPError) as err:
                    self.request("POST", "/api/agents/gemini/connection", {"mode": "account"})
                self.assertEqual(err.exception.code, 409)
                err.exception.close()
                accounts = self.request("GET", "/api/accounts")["accounts"]
                self.assertEqual(next(a for a in accounts if a["id"] == "google-quota")["status"], "logging_in")
            finally:
                finish.set()
                worker.join(3)
        self.assertEqual(sources.one("auth_accounts", "google-quota")["models"], models)
        with patch("backend.agents.antigravity.inspect", return_value=dict(
            self.service.workbench.catalog["gemini"], login="logged_in", model_source="antigravity",
            models=models, cli_status="ready", cli_detail="ok")
        ):
            self.request("POST", "/api/agents/gemini/connection", {"mode": "account"})
        self.assertEqual(sources.one("auth_accounts", "google-quota")["status"], "logged_in")

    def test_login_and_model_choices_follow_the_selected_client_and_profile(self):
        wb = self.service.workbench
        catalog = {"claude-via-agy": {"low": "low", "high": "high"}}
        wb._save_connection("account", dict(wb.catalog["gemini"], login="logged_in", model_source="antigravity",
                                            cli_status="ready", cli_detail="本次检查", models=catalog))
        inventory = self.request("GET", "/api/accounts")
        accounts = {a["id"]: a for a in inventory["accounts"]}
        self.assertEqual({c["client_id"]: c["account_ids"] for c in inventory["clients"]},
                         {"antigravity": ["google-quota"], "gemini": ["gemini-cli"], "gpt": ["gpt"], "claude": ["claude"]})
        for aid in ("gemini", "google-quota"):
            self.assertEqual((accounts[aid]["client_name"], accounts[aid]["login_account_id"], accounts[aid]["models"]),
                             ("Antigravity", "google-quota", catalog))
        cli = accounts["gemini-cli"]
        self.assertEqual((cli["client_name"], cli["login_account_id"]), ("Gemini CLI", "gemini-cli"))
        with self.service.tx() as db:
            db.execute("UPDATE auth_accounts SET status='logged_in',models=? WHERE id='gemini-cli'",
                       (json.dumps({"only-cli": {"low": 1024}}),))
        agent = self.request("POST", "/api/agents", {"name": "CLI seat", "runner": "gemini", "account_id": "gemini-cli"})
        listed = next(a for a in self.request("GET", "/api/agents")["agents"] if a["id"] == agent["id"])
        self.assertEqual(listed["source_config"]["account_id"], "gemini-cli")
        url = "/api/agents/" + agent["id"]
        with patch.object(self.service.framework.sources, "account_action", return_value=dict(cli, status="logged_in")) as login:
            self.request("POST", url + "/login", {})
            login.assert_called_once_with("gemini-cli", True)
            self.request("POST", url + "/check", {})
            login.assert_called_with("gemini-cli", False)
        options = self.request("GET", url + "/models")
        self.assertEqual((options["client_name"], options["model_options"]),
                         ("Gemini CLI", [{"id": "only-cli", "efforts": ["auto", "low"]}]))
        self.request("PATCH", self.base + "/participants/gemini", {
            "overrides": {"account_id": "gemini-cli", "model": "only-cli", "effort": "low"}})
        effective = self.request("GET", self.base + "/participants/gemini/models")
        self.assertEqual((effective["client_id"], effective["model_options"]), ("gemini", options["model_options"]))
        agy = self.request("GET", "/api/agents/gemini/models")
        self.assertEqual((agy["client_id"], agy["model_options"]),
                         ("antigravity", [{"id": "claude-via-agy", "efforts": ["auto", "low", "high"]}]))
        fw = self.service.framework
        with self.service.tx() as db:
            room = self.service.find(db, self.rid)
            member = fw.participant(db, room, "gemini")
            for aid, model, native_effort, mode in (("gemini-cli", "only-cli", 1024, "cli"),
                                                     ("google-quota", "claude-via-agy", "low", "account")):
                opts, src = fw.effective(db, room, member, {"account_id": aid, "model": model})
                cfg = fw.native_settings(dict(room_id=self.rid, role="idea", settings=opts, source=src),
                                         self.service.workspace(self.rid))
                self.assertEqual((cfg["connection_mode"], cfg["model"], cfg["native_effort"]), (mode, model, native_effort))
        self.assertEqual(wb.gemini_mode, "account")
        cli_info = dict(wb.catalog["gemini"], model_source="cli", models={"only-cli": {"low": 1024}})
        wb._save_connection("gemini_cli", cli_info)
        groups = {a["id"]: a for a in self.request("GET", "/api/accounts")["accounts"]}
        self.assertEqual(groups["google-quota"]["models"], catalog)
        self.assertEqual(groups["gemini"]["login_account_id"], "gemini-cli")

    def test_provider_bound_agent_and_seat_use_provider_catalog_without_native_login(self):
        provider = self.request("POST", "/api/providers", {"name": "Team API", "protocol": "openai_compatible",
                                                           "base_url": self.url})
        with self.service.tx() as db:
            db.execute("UPDATE providers SET models=? WHERE id=?", (json.dumps({"team-model": {"high": "high"}}), provider["id"]))
        source = {"provider_id": provider["id"], "model": "team-model"}
        agent = self.request("POST", "/api/agents", dict(name="Team", source_kind="cli", borrow_runner="gpt", **source))
        catalog = self.request("GET", f"/api/agents/{agent['id']}/models")
        self.assertEqual((catalog["client_name"], catalog["login_account_id"]), ("Team API", None))
        self.assertEqual(self.request("GET", f"/api/agents/{agent['id']}/capabilities")["models"], catalog["models"])
        with patch.object(self.service.workbench, "login", side_effect=AssertionError("started native login")), self.assertRaises(HTTPError) as err:
            self.request("POST", f"/api/agents/{agent['id']}/login", {})
        self.assertEqual(err.exception.code, 409)
        err.exception.close()
        self.request("PATCH", self.base + "/participants/gpt", {"overrides": source})
        seat = self.request("GET", self.base + "/participants/gpt/models")
        self.assertEqual((seat["provider_id"], seat["model_options"]), (provider["id"], catalog["model_options"]))

    def test_discovery_describes_codex_providers_and_workbuddy_bundled_cli(self):
        home = self.root / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text('model_provider="custom"\n[model_providers.custom]\n'
                                         'wire_api="responses"\nenv_key="PRIVATE_CONFIG_FIELD"\n', "utf8")
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            profile = next(p for p in agent_sources.discovered() if p["kind"] == "provider" and p["name"] == "custom")
        self.assertEqual((profile["config_section"], profile["active"]), ("model_providers.custom", True))
        self.assertNotIn("PRIVATE_CONFIG_FIELD", json.dumps(profile))
        folder = self.root / "installed buddy" / "WorkBuddyAI"
        bundle = folder / "resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs"
        bundle.parent.mkdir(parents=True)
        workbuddy_launcher(folder)
        bundle.touch()
        with patch("backend.agents.installations.cli_paths.which", return_value=sys.executable):
            params = {"directory": str(folder.parent)}
            candidates = self.request("POST", "/api/agents/discover", params)["profiles"]
            embedded = next(p for p in candidates if p["kind"] == "acp")
            desktop = next(p for p in candidates if p["kind"] == "desktop")
            self.assertEqual((embedded["name"], embedded["status"], embedded["runnable"]), ("WorkBuddy", "unverified", False))
            self.assertEqual(Path(embedded["path"]), bundle.resolve())
            self.assertEqual(desktop["acp_candidate_id"], embedded["candidate_id"])
            request = dict(params, candidate_id=desktop["candidate_id"], verify=True)
            with self.assertRaises(HTTPError) as exc:
                self.request("POST", "/api/agents/import", request)
            self.assertEqual(exc.exception.code, 502)
            self.assertNotIn("WorkBuddy", [a["name"] for a in self.request("GET", "/api/agents")["agents"]])
            flags = ["--serve", "--acp", "--host", "127.0.0.1", "--port", "0"]
            bundle.write_text(f"import sys,json\nassert sys.argv[1:] == {flags!r}\nfor line in sys.stdin:\n"
                              " p=json.loads(line); print(json.dumps(dict(jsonrpc='2.0',id=p['id'],"
                              "result=dict(protocolVersion=1,agentCapabilities={}))),flush=True)\n", "utf8")
            agent = self.request("POST", "/api/agents/import", request)
            self.assertEqual(agent["source_config"]["command"], [sys.executable, str(bundle.resolve()), *flags])

    def test_versioned_workbuddy_tracks_existing_import_and_respects_custom_commands(self):
        from backend.agents import installations
        root = self.root.resolve() / "WorkBuddyAI"
        old = root / installations.BUNDLED_WORKBUDDY
        current = root / "versions/5.12.4" / installations.BUNDLED_WORKBUDDY
        newer = root / "versions/5.12.5" / installations.BUNDLED_WORKBUDDY
        for path in (current, newer, root / "versions/.5.12.6.stub" / installations.BUNDLED_WORKBUDDY):
            path.parent.mkdir(parents=True)
            path.touch()
        workbuddy_launcher(root)
        record = root / "activation.record"
        record.write_text("WB-ACTIVATION-1\n2\npending\n5.12.5\n5.12.4\n0\n", "utf8")
        with patch.object(installations.cli_paths,"which",side_effect=lambda name, **kw: sys.executable if name=="node" else None):
            params = {"directory": str(root)}
            rows = self.request("POST", "/api/agents/discover", params)["profiles"]
            self.assertEqual([p["path"] for p in rows if p["kind"]=="acp"],[str(current)])
            cmd = installations.acp_command(old)
            def register(name, args):
                return self.request("POST", "/api/agents", dict(name=name,source_kind="acp",
                    discovered_from=str(old),command=args,role_prompt="preserve"))["id"]
            aid = register("WorkBuddy",cmd)
            manual = register("Custom",cmd + ["--my-option"])
            self.api("POST","/participants",dict(id="worker",agent_id=aid))
            self.service.framework.sources.save_local_catalog(self.service.framework.sources.one("agents",aid),
                                                               dict(login_status="logged_in",models={"stale":{}}))
            for path in (current,newer):
                with self.service.tx():
                    self.service.framework.sources.refresh_workbuddy_paths()
                rows = self.request("POST", "/api/agents/discover", params)["profiles"]
                desktop = next(p for p in rows if p["kind"]=="desktop")
                peer = next(p for p in rows if p["kind"]=="acp")
                self.assertEqual((desktop["agent_id"],peer["agent_id"]), (aid,aid))
                self.assertEqual(desktop["acp_candidate_id"],peer["candidate_id"])
                a = self.request("GET","/api/agents/"+aid)
                self.assertEqual(a["source_config"]["command"],installations.acp_command(path))
                self.assertEqual(a["role_prompt"],"preserve")
                self.assertNotIn("local_catalog",a["source_config"])
                self.assertEqual(self.request("GET","/api/agents/"+manual)["source_config"]["command"],cmd+["--my-option"])
                record.write_text("WB-ACTIVATION-1\n2\nactive\n5.12.5\n5.12.4\n0\n","utf8")

    def test_kimi_discovery_and_registered_agent_configuration(self):
        folder = self.root / "local agents" / "bin"
        folder.mkdir(parents=True)
        cli = folder / ("kimi.cmd" if os.name == "nt" else "kimi")
        cli.touch()
        cli.chmod(0o755)
        params = {"directory": str(folder.parent)}
        with patch.dict(os.environ, {"PATH": str(folder) + os.pathsep + os.environ["PATH"]}):
            for where in ({}, params):
                items = agent_sources.discovered(directory=where.get("directory"))
                kimi = next(i for i in items if i["name"] == "Kimi Code")
                self.assertEqual((kimi["kind"], Path(kimi["path"])), ("acp", cli.resolve()))
        caps = dict(chat="protocol_ready", image="declared", write="unknown")
        with patch("backend.agents.installations.verify", return_value=caps):
            agent = self.request("POST", "/api/agents/import", dict(params, candidate_id=kimi["candidate_id"], verify=True))
        url = "/api/agents/" + agent["id"]
        details = self.request("GET", url)
        self.assertEqual(details["source_config"]["command"], [str(cli.resolve()), "acp"])
        self.request("PATCH", url, dict(name="Kimi reviewer", role_prompt="check tests", source_kind="acp",
                                        command=details["source_config"]["command"]))
        self.assertEqual(self.request("GET", url)["source_config"]["verified_capabilities"], caps)
        self.service.framework.sources.verified.clear()
        rows = self.request("POST", "/api/agents/discover", params)["profiles"]
        self.assertEqual(next(i for i in rows if i["kind"] == "acp")["agent_id"], agent["id"])
        self.assertFalse(any(p["agent_id"] == agent["id"] for p in self.request("GET", self.base)["participants"]))
        seat = self.request("POST", self.base + "/participants",
                            dict(id="reviewer", agent_id=agent["id"], role_in_chat="review API"))
        self.assertEqual((seat["agent_id"], seat["role_in_chat"]), (agent["id"], "review API"))

    def test_pi_discovery_import_and_session_continuation(self):
        folder = self.root / "pi install" / "bin"
        folder.mkdir(parents=True)
        cli = folder / ("pi.cmd" if os.name == "nt" else "pi")
        cli.touch()
        cli.chmod(0o755)
        opts = dict(directory=str(folder.parent))
        with patch.dict(os.environ, {"PATH": str(folder) + os.pathsep + os.environ["PATH"]}):
            for scan in ({}, opts):
                found = self.request("POST", "/api/agents/discover", scan)
                item = next(p for p in found["candidates"] if p["name"] == "pi")
                self.assertEqual(Path(item["path"]), cli)
                self.assertEqual(item.get("candidate_id"), next(p["candidate_id"] for p in found["profiles"] if p["name"]=="pi"))
            agent = self.request("POST", "/api/agents/import", dict(opts, candidate_id=item["candidate_id"]))
        cfg = dict(agent["source_config"], kind=agent["source_kind"])
        self.assertEqual([Path(p) for p in cfg["command"]], [cli])
        fake = ("import json,sys; assert sys.argv[sys.argv.index('--mode')+1]=='json'; "
                "text=sys.argv[sys.argv.index('--session-id')+1] + ':' + sys.stdin.buffer.read().decode('utf8'); "
                "print(json.dumps(dict(type='message_end',message=dict(role='assistant',content=[dict(type='text',text=text)]))))")
        cfg["command"] = [sys.executable, "-c", fake]
        reply, sid = local_agents.call(cfg, "first", None, self.root, {}, lambda *_: None, threading.Event())
        self.assertEqual(reply, sid + ":first")
        self.assertEqual(local_agents.call(cfg, "中文 & second", sid, self.root, {}, lambda *_: None,
                                          threading.Event()), (sid + ":中文 & second", sid))

    def test_discovery_distinguishes_workbuddy_desktop_and_verified_codebuddy(self):
        folder = self.root / "installed"
        folder.mkdir()
        workbuddy_launcher(folder)
        marker = folder / "started"
        (folder / "peer.py").write_text(
            "import json,sys,pathlib\npathlib.Path(__file__).with_name('started').touch()\n"
            "for line in sys.stdin:\n"
            " p=json.loads(line)\n"
            " print(json.dumps(dict(jsonrpc='2.0',id=p['id'],result=dict(protocolVersion=1,"
            "agentCapabilities=dict(promptCapabilities=dict(image=True))))),flush=True)\n", "utf8")
        cli = folder / ("codebuddy.cmd" if os.name == "nt" else "codebuddy")
        cli.write_text(f'@"{sys.executable}" "%~dp0peer.py" %*\n' if os.name == "nt"
                       else f'#!/bin/sh\nexec "{sys.executable}" "{folder / "peer.py"}" "$@"\n', "utf8")
        cli.chmod(0o755)
        data = {"directory":str(folder)}
        found = self.request("POST", "/api/agents/discover", data)["candidates"]
        desktop = next(x for x in found if x["kind"] == "desktop")
        acp = next(x for x in found if x["kind"] == "acp")
        self.assertFalse(marker.exists())
        with self.assertRaises(HTTPError):
            self.request("POST", "/api/agents/import", dict(data, candidate_id=desktop["candidate_id"]))
        selected = dict(data, candidate_id=acp["candidate_id"])
        caps = self.request("POST", "/api/agents/discover/verify", selected)
        self.assertEqual(caps["capabilities"]["image"], "declared")
        self.assertTrue(marker.exists())
        agent = self.request("POST", "/api/agents/import", selected)
        self.assertEqual(agent["source_kind"], "acp")
        self.assertEqual(agent["source_config"]["command"], [str(cli.resolve()), "--acp"])
        self.assertEqual(self.request("GET", "/api/agents/"+agent["id"]+"/capabilities")["image_input"], "declared")

    def test_chat_native_issues_follow_seat_connection_and_account(self):
        def issues():
            return self.request("GET", self.base)["native_issues"]

        catalog = self.service.workbench.catalog
        for runner in ("claude", "gpt"):
            self.enterContext(patch.dict(catalog[runner], login="needs_login"))
        with self.service.tx() as db:
            db.execute("UPDATE project_members SET prepared=1 WHERE runner IN ('claude','gpt')")
        seat = self.base + "/participants/claude"
        self.assertEqual(issues()["claude"]["runner"], "claude")
        self.request("PATCH", seat, {"agent_id": "gpt"})
        self.assertEqual(issues()["claude"]["runner"], "gpt")

        account = self.request("POST", "/api/accounts", dict(runner="gpt", label="Team"))
        self.request("PATCH", seat, dict(overrides={"account_id": account["id"]}))
        issue = issues()["claude"]
        self.assertEqual((issue["account_id"], issue["status"]), (account["id"], "needs_login"))
        with self.service.tx() as db:
            db.execute("UPDATE auth_accounts SET status='logged_in' WHERE id=?", (account["id"],))
        current = issues()
        self.assertNotIn("claude", current)
        self.assertEqual(current["gpt"]["status"], "needs_login")

        provider = self.request("POST", "/api/providers", dict(
            name="gateway", protocol="openai_compatible", base_url=self.url
        ))
        self.request("PATCH", self.base + "/participants/gpt", dict(
            overrides={"provider_id": provider["id"], "model": "fixture"}
        ))
        borrowed = self.request("POST", "/api/agents", dict(
            name="gateway-CLI", source_kind="cli", borrow_runner="gpt", provider_id=provider["id"], model="fixture"
        ))
        self.request("PATCH", seat, dict(agent_id=borrowed["id"], overrides={"account_id": None}))
        current = issues()
        self.assertNotIn("gpt", current)
        self.assertNotIn("claude", current)

    def test_native_project_discovery_closes_the_codex_index(self):
        home = self.root / "cli-home"
        home.mkdir()
        work = self.service.workspace(self.rid)
        native = str(uuid.uuid4())
        index = home / "state_5.sqlite"
        connection = sqlite3.connect(index)
        with connection:
            connection.execute("CREATE TABLE threads(id,cwd)")
            connection.execute("INSERT INTO threads VALUES(?,?)", (native, str(work)))
        connection.close()
        reader = sqlite3.connect(index)
        self.addCleanup(reader.close)
        with patch.object(Path, "home", return_value=home), \
             patch.dict(os.environ, {k: str(home) for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "GEMINI_CLI_HOME")}), \
             patch("backend.agents.agent_sources.sqlite3.connect", return_value=reader):
            found = agent_sources.native_sessions(work)
        self.assertEqual([(s["runner"], s["native"]) for s in found], [("gpt", native)])
        with self.assertRaises(sqlite3.ProgrammingError):
            reader.execute("SELECT 1")

    def test_native_session_directory_matches_are_reused_only_during_one_scan(self):
        home = self.root / "empty-home"
        home.mkdir()
        work = self.service.workspace(self.rid)
        alias = str(work) + os.sep + "."
        ids = {str(uuid.uuid4()) for _ in range(40)}
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads(id,cwd)")
            db.executemany("INSERT INTO threads VALUES(?,?)", [(sid, alias) for sid in ids])
            db.execute("INSERT INTO threads VALUES(?,?)", (str(uuid.uuid4()), str(home)))
        db.close()
        with patch.object(Path, "home", return_value=home), \
             patch.dict(os.environ, {k: str(home) for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "GEMINI_CLI_HOME")}), \
             patch.object(agent_sources, "resolved_folder", wraps=agent_sources.resolved_folder) as resolve:
            self.assertEqual({s["native"] for s in agent_sources.native_sessions(work)}, ids)
            self.assertLessEqual(resolve.call_count, 3)
            self.assertEqual(len(agent_sources.native_sessions(home)), 1)

    def test_external_native_history_matches_folder_and_google_client(self):
        work = self.service.workspace(self.rid)
        home = self.root / "cli-home"
        agy = home / ".gemini/antigravity-cli"
        (agy / "conversations").mkdir(parents=True)
        native, other, claude = (str(uuid.uuid4()) for _ in range(3))
        db = sqlite3.connect(agy / "conversation_summaries.db")
        with db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris)")
            for sid, folder in [(native, work), (other, self.root)]:
                db.execute("INSERT INTO conversation_summaries VALUES(?,?)", (sid, json.dumps([folder.as_uri()])))
                (agy / "conversations" / (sid + ".db")).touch()
        db.close()
        bucket = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work))
        bucket.mkdir(parents=True)
        for sid, folder in [(claude, work), (other, self.root)]:
            (bucket / (sid + ".jsonl")).write_text(json.dumps({"cwd": str(folder)}) + "\n", "utf8")
        with patch.object(Path, "home", return_value=home), \
             patch.dict(os.environ, {k: str(home) for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "GEMINI_CLI_HOME")}):
            found = agent_sources.native_sessions(work)
            self.assertEqual({(s["runner"], s["native"]) for s in found}, {("antigravity", native), ("claude", claude)})
            bind = dict(action="bind", name="原生", native=native)
            with self.assertRaises(HTTPError) as error:
                self.request("POST", self.base + "/participants/gemini/sessions", bind)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            quota = self.request("POST", "/api/agents", {"name": "账号", "runner": "gemini", "account_id": "google-quota"})
            self.request("POST", self.base + "/participants", {"id": "quota", "agent_id": quota["id"]})
            url = self.base + "/participants/quota/sessions"
            self.assertEqual(self.request("GET", url)["native_runner"], "antigravity")
            bound = self.request("POST", url, bind)
            active = next(s for s in bound["sessions"] if s["active"])
            self.assertEqual(active["routes"][0]["native"], native)

    def setUp(self):
        super().setUp()
        self.server = room_app.make_server(self.service, 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.host = f"http://127.0.0.1:{self.server.server_port}"
        self.requests = []
        capture = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, obj):
                raw = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.reply({"data": [{"id": "dynamic-model", "supported_reasoning_efforts": ["high"]}]})

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                capture.append((self.path, data, self.headers.get("Authorization")))
                if self.path == "/v1/chat/completions" and data.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for e in [
                        dict(model="reported-model", choices=[dict(delta=dict(content="loopback-idea"))]),
                        dict(choices=[dict(delta=dict(content="\n[[STANCE:agree]]"), finish_reason="stop")]),
                        dict(choices=[], usage=dict(prompt_tokens=31, completion_tokens=7)),
                    ]:
                        self.wfile.write(b"data: " + json.dumps(e).encode() + b"\n\n")
                        self.wfile.flush()
                elif self.path == "/v1/messages":
                    self.reply(
                        dict(
                            type="message",
                            model=data["model"],
                            content=[dict(type="text", text="anthropic-ok")],
                            stop_reason="end_turn",
                        )
                    )
                elif self.path == "/writer/v1/chat/completions":
                    prompt = data["messages"][0]["content"]
                    answer = (
                        '[[TOOL {"tool":"write_file","path":"result.txt","content":"from API writer"}]]'
                        if "本次工具回执" in prompt else "[[LIST_MESSAGES 1]]"
                    )
                    self.reply(
                        {"model": "writer", "choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
                    )
                elif self.path == "/api/chat":
                    self.reply(dict(model=data["model"], message=dict(content="ollama-ok"), done=True))
                elif self.path.startswith("/v1beta/models/"):
                    self.reply(
                        dict(
                            modelVersion="g-test",
                            candidates=[dict(content=dict(parts=[dict(text="gemini-ok")]), finishReason="STOP")],
                        )
                    )
                elif self.path == "/v1/responses":
                    self.reply(
                        dict(
                            object="response",
                            status="completed",
                            output=[dict(content=[dict(type="output_text", text="responses-ok")])],
                        )
                    )
                else:
                    self.reply(dict(text="webhook-ok", session_id=data.get("session_id") or "hook-session"))

        self.gateway = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.gateway.serve_forever, daemon=True).start()
        self.addCleanup(self.gateway.server_close)
        self.addCleanup(self.gateway.shutdown)
        self.url = f"http://127.0.0.1:{self.gateway.server_port}"

    def request(self, method, path, data=None):
        req = Request(
            self.host + path,
            method=method,
            data=json.dumps(data or {}).encode() if method != "GET" else None,
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=6) as response:
            return json.load(response)

    def test_silent_provider_calls_wait_without_a_read_deadline_and_disconnect_on_stop(self):
        provider = {"protocol": "webhook", "base_url": self.url}
        for mcp in (False, True):
            with self.subTest(mcp=mcp):
                ready, disconnected, stop = threading.Event(), threading.Event(), threading.Event()
                timeouts, outcome, events = [], [], []
                original = HTTPConnection.getresponse
                def capture(conn):
                    timeouts.append(conn.sock.gettimeout())
                    return original(conn)
                def silent(handler):
                    handler.rfile.read(int(handler.headers["Content-Length"]))
                    if mcp:
                        handler.send_response(200)
                        handler.send_header("Content-Type", "text/event-stream")
                        handler.end_headers()
                    ready.set()
                    handler.connection.settimeout(2)
                    try:
                        if not handler.connection.recv(1):
                            disconnected.set()
                    except (TimeoutError, ConnectionResetError):
                        pass
                def run():
                    try:
                        if mcp:
                            local_agents.mcp_http({"provider": provider}, {}, {}, stop,
                                                  lambda k, v: events.append((k, v)),
                                                  session={"headers": {"MCP-Protocol-Version": "2025-06-18"}})
                        else:
                            model_providers.generate(provider, {}, "test", lambda *_: None, stop)
                    except Exception as error:
                        outcome.append(error)
                with patch.object(self.gateway.RequestHandlerClass, "do_POST", silent), \
                     patch.object(HTTPConnection, "getresponse", capture):
                    worker = threading.Thread(target=run, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(ready.wait(3))
                    finally:
                        stop.set()
                        worker.join(3)
                    self.assertEqual(timeouts, [None])
                    self.assertTrue(disconnected.wait(1))
                    self.assertFalse(worker.is_alive())
                    self.assertIsInstance(outcome[0], InterruptedError)
                    if mcp:
                        self.assertEqual([v["status"] for k, v in events if k == "tool"], ["in_progress", "interrupted"])

    def test_mcp_read_timeout_keeps_the_remote_tool_outcome_unknown(self):
        release = threading.Event()
        events = []
        def stalled(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            release.wait(3)

        with patch.object(self.gateway.RequestHandlerClass, "do_POST", stalled):
            try:
                with self.assertRaises(TimeoutError):
                    local_agents.mcp_http({"provider": {"protocol": "webhook", "base_url": self.url}},
                                          {}, {"timeout_sec": .25}, threading.Event(),
                                          lambda k, v: events.append((k, v)),
                                          session={"headers": {"MCP-Protocol-Version": "2025-06-18"}})
            finally:
                release.set()
        self.assertEqual([v["status"] for k, v in events if k == "tool"], ["in_progress", "interrupted"])

    def test_stream_finishes_on_done_with_connection_still_open(self):
        disconnected = threading.Event()
        def stream(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                                b'data: {"choices":[],"usage":{"completion_tokens":1}}\n\ndata: [DONE]\n\n')
            handler.wfile.flush()
            handler.connection.settimeout(1.5)
            try:
                if not handler.connection.recv(1):
                    disconnected.set()
            except TimeoutError:
                pass
        events = []
        with patch.object(self.gateway.RequestHandlerClass, "do_POST", stream):
            result = model_providers.generate({"protocol": "openai_compatible", "base_url": self.url}, {},
                                              "test", lambda *e: events.append(e), threading.Event())
        self.assertEqual(result, ("ok", None))
        self.assertIn(("usage", {"completion_tokens": 1}), events)
        self.assertTrue(disconnected.wait(1))

    def test_discovered_api_fourth_member_stream_evidence_and_parameter_inheritance(self):
        secret = "fixture-only-" + uuid.uuid4().hex
        self.enterContext(patch.dict(os.environ, {"ROOM_FIXTURE_KEY": secret}))
        p = self.request(
            "POST",
            "/api/providers",
            dict(
                protocol="openai_compatible", name="gateway", base_url=self.url, secret_ref="env:ROOM_FIXTURE_KEY"
            ),
        )
        result = self.request("POST", "/api/providers/" + p["id"] + "/test")
        self.assertEqual(result["models"], {"dynamic-model": {"high": "high"}})
        a = self.request(
            "POST",
            "/api/agents",
            dict(
                name="critic",
                source_kind="api",
                provider_id=p["id"],
                model="dynamic-model",
                params={"temperature": 0.4},
            ),
        )
        self.request("POST", self.base + "/participants", dict(id="fourth", agent_id=a["id"], display_tag="第四席"))
        project = self.service.snapshot(self.rid)["room"]["project_id"]
        self.request("PATCH", f"/api/projects/{project}/agents/{a['id']}", dict(temperature=0.3))
        self.request("PATCH", self.base + "/participants/fourth", dict(overrides={"temperature": 0.2}))
        skill = self.service.workspace(self.rid) / ".agents/skills/critic/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("wire fixture: cross-check the assumptions", "utf8")
        rule = dict(skill_id="project:.agents/critic", seats=["fourth"], stages=["idea"])
        self.request(
            "PATCH",
            self.base + "/discussion",
            dict(mode="parallel", order=["gemini", "claude", "gpt", "fourth"], max_rounds=1, manual_approval=True,
                 skill_injections=[rule]),
        )
        self.send("verify dynamic participants")
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        run = next(r for r in snap["runs"] if r["actor"] == "fourth")
        evidence = self.request("GET", f"/api/runs/{run['id']}")
        self.assertEqual(
            (evidence["model_used"], evidence["model_source"], evidence["token_usage"]["prompt_tokens"]),
            ("reported-model", "api_response", 31),
        )
        self.assertEqual(evidence["injected_skill_ids"], [])
        prompt = self.requests[0][1]["messages"][-1]["content"]
        self.assertNotIn("wire fixture: cross-check the assumptions", prompt)
        self.assertNotIn(str(skill.parent), prompt)
        self.assertEqual(self.requests[0][1]["temperature"], 0.2)
        self.assertEqual(self.requests[0][2], "Bearer " + secret)
        delta = next(e for e in snap["events"] if e["kind"] == "delta")
        with urlopen(self.host + self.base + f"/events?after={delta['id']-1}", timeout=3) as stream:
            while not (line := stream.readline()).startswith(b"data:"):
                self.assertTrue(line)
            self.assertEqual(json.loads(line[5:])["seq"], delta["seq"])
        self.assertNotIn(secret, json.dumps(evidence))
        self.assertNotIn(
            secret, self.service.db.execute("SELECT group_concat(headers) FROM providers").fetchone()[0]
        )
        self.send("one request", targets=["fourth"], overrides={"effort": "high", "temperature": 0.1})
        self.wait(lambda s: len(self.requests) >= 2 and s["runs"][-1]["status"] == "completed")
        self.assertEqual(self.requests[-1][1]["reasoning_effort"], "high")
        self.assertEqual(self.requests[-1][1]["temperature"], 0.1)
        self.assertEqual(self.request("GET", self.base + "/participants/fourth")["overrides"], {"temperature": 0.2})

    def test_protocol_bodies(self):
        for proto, opts, expected in [
            ("anthropic", {"thinking_budget": 1024}, "anthropic-ok"),
            ("ollama", {"effort": "low"}, "ollama-ok"),
            ("gemini_api", {"thinking_budget": 64}, "gemini-ok"),
            ("openai_compatible", {"api": "responses"}, "responses-ok"),
            ("webhook", {}, "webhook-ok"),
        ]:
            with self.subTest(proto=proto):
                text, _ = model_providers.generate(
                    dict(protocol=proto, base_url=self.url),
                    dict(model="dynamic", stream=False, **opts),
                    "fixture",
                    lambda *_: None,
                    threading.Event(),
                )
                self.assertEqual(text, expected)
        self.assertEqual(self.requests[0][1]["thinking"], {"type": "enabled", "budget_tokens": 1024})
        self.assertEqual(self.requests[1][1]["think"], "low")
        self.assertEqual(self.requests[2][1]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 64})

    def test_registered_providers_deliver_selected_role_and_model_to_room(self):
        for i, (protocol, opts, reply, key) in enumerate([
            ("openai_compatible", {"stream":True}, "loopback-idea", "messages"),
            ("openai_compatible", {"api":"responses"}, "responses-ok", "input"),
            ("anthropic", {}, "anthropic-ok", "messages"),
            ("gemini_api", {}, "gemini-ok", "contents"),
            ("ollama", {}, "ollama-ok", "messages"),
            ("webhook", {}, "webhook-ok", "prompt"),
        ]):
            with self.subTest(protocol=protocol, opts=opts):
                seat = f"probe-{i}"
                p = self.request("POST", "/api/providers", dict(protocol=protocol, name=seat, base_url=self.url))
                agent = self.request("POST", "/api/agents", dict(name=seat, provider_id=p["id"],
                    source_kind="webhook" if protocol == "webhook" else "api", model="fixture-model",
                    role_prompt="role-" + seat, params={"stream":False, **opts}))
                self.request("POST", self.base + "/participants", dict(id=seat, agent_id=agent["id"]))
                self.send("@" + seat + " check-" + seat)
                self.wait(lambda snap: any(e["actor"] == seat and reply in e["text"] and e["kind"] == "message"
                                           for e in snap["events"]))
                path, body, _ = self.requests[-1]
                self.assertIn("role-" + seat, str(body[key]))
                self.assertIn("check-" + seat, str(body[key]))
                self.assertIn("fixture-model", path if protocol == "gemini_api" else body["model"])

    def test_custom_cli_profile_import_and_accounts(self):
        project = self.service.snapshot(self.rid)["room"]["project_id"]
        work = self.service.workspace(self.rid)
        directory = work / ".claude" / "agents"
        directory.mkdir(parents=True)
        path = directory / "planner.md"
        path.write_text(
            "---\nname: Planner\nmodel: fixture\ntools: Read, Glob\n---\nORIGINAL_PROFILE_TOKEN", "utf8"
        )
        found = self.request("POST", "/api/agents/discover", {"project_id": project})
        profile = next(p for p in found["profiles"] if p["name"] == "planner")
        self.assertNotIn("ORIGINAL_PROFILE_TOKEN", json.dumps(found))
        agent = self.request(
            "POST",
            "/api/agents/import",
            dict(candidate_id=profile["candidate_id"], project_id=project, follow_source=True),
        )
        self.request("POST", self.base + "/participants", dict(id="planner", agent_id=agent["id"]))
        path.write_text(path.read_text("utf8").replace("ORIGINAL_PROFILE_TOKEN", "UPDATED_PROFILE_TOKEN"), "utf8")
        self.send("@planner verify role")
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertIn("UPDATED_PROFILE_TOKEN", self.calls[-1][2])
        script = self.root / "fixture.py"
        script.write_text(
            "import json,sys\np=json.load(sys.stdin)\nprint(json.dumps({'text':'custom-ok','session_id':p['session_id'] or 'local-1'}))",
            "utf8",
        )
        a = self.request(
            "POST",
            "/api/agents",
            dict(name="local", source_kind="custom_cli", command=[sys.executable, str(script)]),
        )
        self.request("POST", self.base + "/participants", dict(id="local", agent_id=a["id"]))
        self.send("@local run")
        self.wait(lambda s: any(e["text"] == "custom-ok" for e in s["events"]))
        self.assertEqual(
            self.api("GET", "/participants/local/sessions")["sessions"][0]["routes"][0]["native"], "local-1"
        )
        old = os.getenv("CODEX_HOME")
        account = self.request("POST", "/api/accounts", dict(runner="gpt", label="Team"))
        other = self.request("POST", "/api/accounts", dict(runner="gpt", label="Personal"))
        self.assertNotEqual(account["config_dir"], other["config_dir"])
        self.assertEqual(os.getenv("CODEX_HOME"), old)
        shared = self.request("POST", "/api/accounts", dict(runner="gemini", mode="account", label="Google 额度"))
        self.assertEqual(shared["credential_scope"], "system_shared")
        groups = self.request("GET", "/api/accounts")["clients"]
        self.assertEqual(sum(len(c["account_ids"]) for c in groups), 6)

    def test_custom_cli_may_close_stdout_before_finishing(self):
        program = ("import os, sys, time\nsys.stdin.read()\nprint('done', flush=True)\n"
                   "os.close(1)\ntime.sleep(3.3)")
        source = {"kind": "custom_cli", "adapter": "text", "command": [sys.executable, "-c", program]}
        result = local_agents.call(source, "test", None, self.root, {}, lambda *_: None, threading.Event())
        self.assertEqual(result, ("done", None))

    def test_api_seat_gets_a_file_reference_then_only_the_requested_bytes(self):
        p = self.request("POST", "/api/providers", dict(name="reader", protocol="openai_compatible", base_url=self.url))
        agent = self.request("POST", "/api/agents", dict(name="reader", source_kind="api", provider_id=p["id"],
                                                         model="test", params={"stream":False}))
        self.api("POST", "/participants", dict(id="reader", agent_id=agent["id"], in_discussion=False))
        raw = b"PK\x03\x04\x01\x02archive-tail"
        upload = Request(self.host + self.base + "/attachments?name=fixture.zip", data=raw,
                         headers={"Content-Type":"application/zip"})
        with workbench_browser(self.server).open(upload) as response:
            fid = json.load(response)["id"]
        requests = []
        def read(handler):
            prompt = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))["messages"][0]["content"]
            requests.append(prompt)
            text = f"[[READ_LIBRARY {fid} 2 4]]" if len(requests) == 1 else "核对完成"
            handler.reply({"model":"test", "choices":[{"message":{"content":text}, "finish_reason":"stop"}]})
        with patch.object(self.gateway.RequestHandlerClass, "do_POST", read):
            self.send("核对选定文件", targets=["reader"], attachment_ids=[fid])
            self.wait(lambda s:s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual(len(requests), 2)
        self.assertIsInstance(requests[0], str)
        self.assertIn(fid, requests[0])
        self.assertNotIn(base64.b64encode(raw).decode(), requests[0])
        part = json.loads(requests[1].split("本次工具回执\n")[-1])
        self.assertEqual((base64.b64decode(part["data"]), part["next_offset"], part["eof"]), (raw[2:6], 6, False))

    def test_direct_api_writer_can_query_history_but_cannot_write_via_workbench(self):
        p = self.request(
            "POST",
            "/api/providers",
            dict(name="filewriter", protocol="openai_compatible", base_url=self.url + "/writer"),
        )
        a = self.request(
            "POST",
            "/api/agents",
            dict(
                name="API writer", source_kind="api", provider_id=p["id"], model="writer", params={"stream": False}
            ),
        )
        self.api("POST", "/participants", dict(id="api-writer", agent_id=a["id"], in_discussion=False,
                                               overrides={"permissions": "discuss_only"}))
        self.api(
            "PATCH", "/discussion", dict(max_rounds=1, manual_approval=True, assignments={"backend": "api-writer"})
        )
        self.send("Implement confirmed plan")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        output = self.service.workspace(self.rid) / "result.txt"
        self.assertFalse(output.exists())
        self.api("POST", "/proposals/1/approve")
        snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertIn("工作台文件工具已停用", snap["runs"][-1]["error"])
        self.assertFalse(output.exists())
        prompts = [body["messages"][0]["content"] for route, body, _ in self.requests if route == "/writer/v1/chat/completions"]
        self.assertEqual(len(prompts), 2)
        self.assertIn('"messages":', prompts[1])
        self.assertEqual(self.request("GET", "/api/agents/" + a["id"] + "/capabilities")["permissions"], ["discuss_only"])

    def test_stdio_acp_and_mcp_agents(self):
        from backend.agents.local_agents import call

        script = self.root / "rpc.py"
        script.write_text(
            "import json,sys\n"
            "for line in sys.stdin:\n"
            " e=json.loads(line); m=e['method']; p=e.get('params',{})\n"
            " if 'id' not in e: continue\n"
            " if m=='tools/call' and p['arguments']['prompt']=='drop': sys.exit(0)\n"
            " if m=='session/prompt': print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'session-1','update':{'sessionUpdate':'agent_message_chunk','content':{'text':'ACP answer'}}}}),flush=True)\n"
            " result={'session/new':{'sessionId':'session-1'},'session/prompt':{'stopReason':'end_turn'},'tools/call':{'content':[{'type':'text','text':'MCP answer'}]}}.get(m,{})\n"
            " print(json.dumps({'jsonrpc':'2.0','id':e['id'],'result':result}),flush=True)\n",
            "utf8",
        )
        for kind, answer in (("acp", "ACP answer"), ("mcp", "MCP answer")):
            events = []
            reply, native = call(
                dict(kind=kind, command=[sys.executable, str(script)]),
                "check",
                None,
                self.root,
                {"workflow_step": kind == "mcp"},
                lambda k, v: events.append((k, v)),
                threading.Event(),
            )
            self.assertEqual(reply, answer)
            if kind == "acp":
                self.assertEqual(native, "session-1")
            else:
                tools = [v for k, v in events if k == "tool"]
                self.assertEqual([(v["name"], v["status"]) for v in tools],
                                 [("chat", "in_progress"), ("chat", "completed")])
                self.assertEqual(tools[0]["call_id"], tools[1]["call_id"])
                self.assertNotIn("read", [k for k, v in events])
                self.assertEqual([v["status"] for k, v in events if k == "workflow_tool"], ["started", "completed"])
                events.clear()
                with self.assertRaisesRegex(RuntimeError, "连接已结束"):
                    call(dict(kind=kind, command=[sys.executable, str(script)]), "drop", None, self.root, {"workflow_step": True},
                         lambda k, v: events.append((k, v)), threading.Event())
                self.assertEqual([v["status"] for k, v in events if k == "tool"], ["in_progress", "interrupted"])
                self.assertEqual([v["status"] for k, v in events if k == "workflow_tool"], ["started"])

    def test_acp_configuration_catalog_and_effective_seat_model_reach_native_session(self):
        script = self.root / "catalog peer.py"
        trace = self.root / "rpc.jsonl"
        script.write_text("""
import json, sys
model, thought = 'initial', 'low'
def options():
    return [dict(category=kind, type='select', id=key, currentValue=current,
                 options=[dict(value=v, name=v) for v in values])
            for kind, key, current, values in [('model', 'native-model', model, ['initial','seat-model']),
                                               ('thought_level', 'thinking', thought, ['low','high'])]]
for line in sys.stdin:
    msg=json.loads(line)
    method, params = msg['method'], msg['params']
    with open(sys.argv[1], 'a') as log:
        print(json.dumps([method,params]), file=log)
    if method == 'initialize':
        result = dict(protocolVersion=1,agentCapabilities={'sessionCapabilities':{'close':{}}},
                      authMethods=[dict(id='work',name='Work account'),dict(id='personal',name='Personal account')])
    elif method == 'authenticate':
        result = {'_meta': {'accessToken':'never-store-this'}}
    elif method in ('session/new', 'session/load'):
        result = dict(sessionId='fixture',configOptions=options(),models={'availableModels':[
            dict(modelId='initial',_meta={'supportsReasoning':False}), dict(modelId='seat-model',_meta={
                'effortOptions':[{'value':'high','name':'High reasoning'}]})]})
    elif method == 'session/set_config_option':
        if params['configId']=='native-model': model = params['value']
        if params['configId']=='thinking': thought = params['value']
        result = dict(configOptions=options())
    elif method == 'session/prompt':
        text=model+' effort='+thought
        print(json.dumps(dict(method='session/update',params=dict(sessionId='fixture',update=dict(
              sessionUpdate='agent_message_chunk', content=dict(type='text',text=text))))), flush=True)
        result = dict(stopReason='end_turn')
    else:
        result = {}
    print(json.dumps(dict(jsonrpc='2.0',id=msg['id'],result=result)), flush=True)
""", encoding="utf8")
        command = [sys.executable, str(script), str(trace)]
        agent = self.request("POST", "/api/agents", dict(name="ACP runner", source_kind="acp", command=command))
        url = "/api/agents/" + agent["id"]
        self.assertIn(agent["id"], [c.get("agent_id") for c in self.request("GET", "/api/accounts")["clients"]])
        methods = self.request("GET", url + "/login")["methods"]
        self.assertEqual([m["id"] for m in methods], ["work", "personal"])
        with self.assertRaises(HTTPError) as err:
            self.request("POST", url + "/login", {"method_id": "bogus"})
        self.assertEqual(err.exception.code, 400)
        trace.write_text("")
        catalog = self.request("POST", url + "/models/refresh", {})
        self.assertEqual(catalog["model_options"], [dict(id="initial", efforts=["auto"]),
                                                     dict(id="seat-model", efforts=["auto","high"])])
        self.assertEqual(self.request("GET", url + "/models")["models"], catalog["models"])
        self.assertEqual([json.loads(line)[0] for line in trace.read_text().splitlines()],
                         ["initialize","session/new","session/close"])
        started = self.request("POST", url + "/login", {"method_id":"personal"})
        self.assertTrue(started["login_pending"])
        for _ in range(100):
            state = self.request("GET", url + "/login")
            if not state["login_pending"]: break
            time.sleep(.04)
        self.assertEqual(state["login"], "logged_in")
        self.assertEqual([params for method,params in map(json.loads,trace.read_text().splitlines()) if method == "authenticate"],
                         [{"methodId":"personal"}])
        self.assertNotIn("never-store-this", json.dumps(self.request("GET", url)))
        self.request("PATCH", url, dict(model="initial", role_prompt="reviewer"))
        self.api("POST", "/participants", dict(id="reviewer", agent_id=agent["id"],
                 overrides=dict(model="seat-model",effort="high")))
        self.send("@reviewer check")
        self.wait(lambda s: any(e["text"] == "seat-model effort=high" for e in s["events"]))

    def test_local_catalog_and_cli_variants_follow_native_metadata(self):
        from backend.agents import installations, runner_catalog
        def returned(body):
            return agent_sources.subprocess.CompletedProcess([], 0, body, "")
        metadata = {"id":"catalog", "success":True, "data":{"models":[
            {"provider":"test", "id":"one", "name":"One", "reasoning":True, "headers":{"token":"private"},
             "thinkingLevelMap":{"minimal":None, "medium":None, "low":"low", "high":"high", "max":"max"}},
            {"provider":"test", "id":"two", "name":"Two", "reasoning":False}]}}
        with patch.object(runner_catalog, "_command", side_effect=[
                returned(json.dumps(metadata)), returned('{"status":"ready","authType":"api_key"}')]) as command:
            pi = installations.cli_catalog("pi", ["pi"])
            self.assertEqual(command.call_args.args, (["pi"],"auth","check","--provider","test","--json","--no-refresh"))
        self.assertEqual(pi["login_status"], "configured")
        self.assertEqual(list(pi["models"]["test/one"]), ["off","low","high","max"])
        self.assertEqual(list(pi["models"]["test/two"]), ["off"])
        self.assertNotIn("private", json.dumps(pi))
        out = 'vendor/first\n' + json.dumps({"name":"First","variants":{"fast":{},"old":{"disabled":True}}}, indent=2)
        with patch.object(runner_catalog, "_command", return_value=returned(out+'\nvendor/plain\n')):
            oc = installations.cli_catalog("opencode", ["opencode"])
        self.assertEqual(oc["models"], {"vendor/first":{"fast":"fast"},"vendor/plain":{}})
        self.assertEqual(oc["model_labels"], {"vendor/first":"First"})
        fake = ("import json,sys; print(json.dumps({'type':'text','sessionID':'x','part':"
                "{'text':sys.argv[sys.argv.index('--variant')+1]}}))")
        reply, _ = local_agents.call(dict(kind="custom_cli",adapter="opencode",command=[sys.executable,"-c",fake]),
                                     "test", None, self.root, {"effort":"fast"}, lambda *_: None, threading.Event())
        self.assertEqual(reply, "fast")

    def test_shutdown_cancels_inflight_model_discovery(self):
        import concurrent.futures

        sources = self.service.framework.sources
        agent = self.request("POST", "/api/agents", dict(name="slow catalog", source_kind="acp", command=[sys.executable]))
        started, fallback = threading.Event(), threading.Event()
        def probe(*_args, cancel=None):
            started.set()
            if (cancel or fallback).wait(3):
                raise InterruptedError("cancelled")
            return {"models": {}}

        with patch("backend.agents.installations.acp_catalog", side_effect=probe), concurrent.futures.ThreadPoolExecutor(1) as pool:
            result = pool.submit(sources.refresh_local_catalog, agent)
            self.assertTrue(started.wait(2))
            self.service.stop.set()
            sources.close_local_logins()
            with self.assertRaisesRegex(room_app.ApiError, "cancelled"):
                result.result(timeout=4)

    def test_acp_browser_login_url_is_available_only_while_authorizing(self):
        script = self.root / "browser_auth.py"
        done = self.root / "authorized"
        login_url = "https://accounts.example/login?state=private-state"
        script.write_text("""
import json,sys,time
from pathlib import Path
for line in sys.stdin:
    req=json.loads(line)
    if req["method"] == "initialize":
        result={"protocolVersion":1,"agentCapabilities":{},"authMethods":[{"id":"browser","name":"Browser"}]}
    elif req["method"] == "authenticate":
        for method, url in (("_codebuddy.ai/authUrl","https://accounts.example/login?state=private-state"),
                            ("session/update","https://ignored.example"),
                            ("_codebuddy.ai/authUrl","javascript:alert(1)"),
                            ("_codebuddy.ai/authUrl","https://user:secret@elsewhere.example")):
            print(json.dumps(dict(method=method,params=dict(authUrl=url))),flush=True)
        deadline=time.monotonic()+8
        while not Path(sys.argv[1]).exists() and time.monotonic()<deadline:
            time.sleep(.03)
        result={}
    else:
        result={"sessionId":"test"}
    print(json.dumps(dict(id=req["id"],result=result)),flush=True)
""", encoding="utf8")
        registered = self.request("POST", "/api/agents", dict(name="browser", source_kind="acp",
                                  command=[sys.executable, str(script), str(done)]))
        aid = registered["id"]
        url = "/api/agents/" + aid
        self.assertTrue(self.request("POST", url + "/login", {})["login_pending"])
        try:
            for _ in range(50):
                pending = self.request("GET", url + "/login")
                if pending.get("login_url"):
                    break
                time.sleep(.035)
            self.assertEqual(pending.get("login_url"), login_url)
            group = next(c for c in self.request("GET", "/api/accounts")["clients"] if c.get("agent_id") == aid)
            self.assertEqual(group["login_url"], login_url)
            self.assertNotIn("private-state", json.dumps(self.request("GET", url)))
        finally:
            done.touch()
        for _ in range(60):
            result = self.request("GET", url + "/login")
            if not result["login_pending"]:
                break
            time.sleep(.04)
        self.assertEqual(result["login"], "logged_in")
        self.assertFalse(result.get("login_url"))
        self.assertNotIn("private-state", json.dumps(self.request("GET", url)))

    def test_local_login_failure_can_retry_and_does_not_hold_an_open_client(self):
        agent = self.request("POST", "/api/agents", dict(name="Kimi fixture", source_kind="acp", command=[sys.executable]))
        url = "/api/agents/" + agent["id"] + "/login"
        sources = self.service.framework.sources
        sources.save_local_catalog(agent, {"auth_methods":[{"id":"a","type":"terminal","name":"Kimi account"}]})
        failure = RuntimeError("expired token=super-secret https://accounts.example/login?state=private-value")
        with patch.object(agent_sources.installations, "authenticate", side_effect=failure):
            self.assertTrue(self.request("POST", url, {"method_id":"a"})["login_pending"])
            sources.close_local_logins()
        failed = self.request("GET", url)
        self.assertFalse(failed["login_pending"])
        self.assertIn("expired",failed["detail"])
        self.assertNotIn("super-secret", failed["detail"])
        self.assertNotIn("private-value", json.dumps(self.request("GET", "/api/agents/" + agent["id"])))
        with (patch.object(agent_sources.installations, "authenticate"),
              patch.object(agent_sources.installations, "acp_catalog", return_value={"models":{}, "login_status":"available"})):
            self.assertTrue(self.request("POST", url, {"method_id":"a"})["login_pending"])
            sources.close_local_logins()
        state = self.request("GET", url)
        self.assertEqual((state["login"],state["detail"]), ("logged_in",None))

    def test_acp_terminal_login_uses_advertised_arguments_then_reconnects(self):
        script = self.root / "terminal_peer.py"
        trace = self.root / "terminal_calls"
        script.write_text("""
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    with open(sys.argv[1],"a") as f: print(m["method"],file=f)
    result = (dict(protocolVersion=1, agentCapabilities={}, authMethods=[
        dict(id="login", type="terminal", name="Use account", args=["--login"], env={"EXAMPLE_LANG":"en"})])
        if m["method"]=="initialize" else {"sessionId":"fixture"})
    print(json.dumps(dict(id=m["id"], result=result)),flush=True)
""", encoding="utf8")
        command = [sys.executable,str(script),str(trace)]
        agent = self.request("POST", "/api/agents", dict(name="terminal fixture", source_kind="acp", command=command))
        url = "/api/agents/" + agent["id"] + "/login"
        with patch.object(agent_sources.installations, "terminal_login") as terminal:
            self.request("POST",url,{"method_id":"login"})
            for _ in range(60):
                result = self.request("GET",url)
                if not result["login_pending"]:
                    break
                time.sleep(.05)
        self.assertEqual(result["login"], "logged_in")
        self.assertEqual(terminal.call_args.args[0], [*command, "--login"])
        self.assertEqual(terminal.call_args.args[2]["EXAMPLE_LANG"], "en")
        self.assertEqual(trace.read_text().splitlines(), ["initialize","initialize","initialize","session/new"])

    def test_registered_protocol_agents_reuse_the_process_for_history_receipts(self):
        script = self.root / "persistent.py"
        script.write_text("""
import json, os, sys
from pathlib import Path
with Path(sys.argv[1]).open('a', encoding='utf8') as log:
    log.write(str(os.getpid()) + '\\n')
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    method, params = msg['method'], msg['params']
    result = {}
    if method == 'session/new':
        result = {'sessionId':'local-chat'}
    if method in ('session/prompt','tools/call'):
        prompt = params['prompt'][0]['text'] if method == 'session/prompt' else params['arguments']['prompt']
        text = 'received ' + sys.argv[2] if '本次工具回执' in prompt else '[[LIST_MESSAGES 1]]'
        content = {'type':'text','text':text}
        if method == 'session/prompt':
            print(json.dumps({'method':'session/update','params':{'sessionId':'local-chat','update':
                  {'sessionUpdate':'agent_message_chunk','content':content}}}), flush=True)
            result = {'stopReason':'end_turn'}
        else:
            result = {'content':[content]}
    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':result}), flush=True)
""", encoding="utf8")
        for kind in ("acp", "mcp"):
            with self.subTest(kind=kind):
                log = self.root / (kind + "-pids")
                agent = self.request("POST", "/api/agents", dict(name=kind, source_kind=kind,
                                     command=[sys.executable, "-X", "utf8", str(script), str(log), kind]))
                self.api("POST", "/participants", dict(id=kind, agent_id=agent["id"]))
                self.send("@" + kind + " list messages")
                self.wait(lambda s: any(e["text"] == "received " + kind for e in s["events"]))
                self.assertEqual(len(log.read_text("utf8").splitlines()), 1)

    def test_remote_mcp_reuses_handshake_only_in_the_current_dispatch(self):
        seen = []
        sessions = iter(("one", "two"))

        def handle(handler):
            req = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            method = req["method"]
            sid = handler.headers.get("Mcp-Session-Id")
            seen.append((method, req.get("id"), sid))
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            if method == "initialize":
                handler.send_header("Mcp-Session-Id", next(sessions))
                result = {"protocolVersion": "2025-06-18"}
            else:
                result = {"content": [{"type": "text", "text": sid}]}
            handler.end_headers()
            handler.wfile.write(json.dumps({"id": req.get("id"), "result": result}).encode())

        source = {"kind": "mcp", "provider": {"protocol": "webhook", "base_url": self.url}}
        with patch.object(self.gateway.RequestHandlerClass, "do_POST", handle):
            for sid in ("one", "two"):
                with local_agents.dispatch(source, self.root, {}, threading.Event()) as send:
                    for text in ("initial", "receipt"):
                        self.assertEqual(send(text, None, lambda *_: None), (sid, None))
        self.assertEqual(seen, [entry for sid in ("one", "two") for entry in (
            ("initialize", 1, None), ("notifications/initialized", None, sid),
            ("tools/call", 2, sid), ("tools/call", 3, sid))])

    def test_registered_http_mcp_routes_multiline_results_and_failures_to_the_seat(self):
        received = []
        def handle(handler):
            req = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            method = req["method"]
            if method == "initialize":
                return handler.reply({"id":req["id"], "result":{"protocolVersion":"2025-06-18"}})
            if method == "notifications/initialized":
                handler.send_response(202)
                handler.end_headers()
                return
            received.append(req["params"])
            result = {"content":[{"type":"text", "text":"mcp-room-answer"}], "isError": len(received) > 1}
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(b": heartbeat\n\ndata:\n\nevent: message\ndata: " +
                                json.dumps({"id":req["id"], "result":result}, indent=1).replace("\n", "\ndata: ").encode() +
                                b"\n\n")
        with patch.object(self.gateway.RequestHandlerClass, "do_POST", handle):
            provider = self.request("POST", "/api/providers", dict(name="mcp-gateway", protocol="webhook", base_url=self.url))
            agent = self.request("POST", "/api/agents", dict(name="remote-mcp", source_kind="mcp",
                                 provider_id=provider["id"], tool_name="review", model="fixture", role_prompt="mcp-role"))
            self.request("POST", self.base + "/participants", dict(id="remote", agent_id=agent["id"]))
            self.send("@remote read")
            self.wait(lambda s: any(e["kind"] == "message" and e["text"] == "mcp-room-answer" for e in s["events"]))
            self.assertEqual((received[0]["name"], received[0]["arguments"]["model"]), ("review", "fixture"))
            self.assertIn("mcp-role", received[0]["arguments"]["prompt"])
            self.send("@remote try again")
            done = self.wait(lambda s: s["runs"][-1]["status"] == "failed")
            self.assertIn("MCP 工具执行失败", done["runs"][-1]["error"])
            for run, terminal in zip(done["runs"][-2:], ("completed", "failed")):
                tools = [e["tool_receipt"] for e in done["events"] if e["run_id"] == run["id"] and e["kind"] == "tool"]
                self.assertEqual([(v["name"], v["status"], v["paths"]) for v in tools],
                                 [("review", "in_progress", []), ("review", terminal, [])])
                self.assertEqual(tools[0]["call_id"], tools[1]["call_id"])

    def test_canvas_mcp_tracks_confirmed_and_disconnected_calls_per_step(self):
        calls = []
        def handle(handler):
            req = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            if req["method"] == "initialize":
                return handler.reply({"id": req["id"], "result": {"protocolVersion": "2025-06-18"}})
            if req["method"] == "notifications/initialized":
                handler.send_response(202)
                handler.end_headers()
                return
            calls.append(req)
            if len(calls) == 2:
                handler.close_connection = True
                return
            text = '同意\n[[WORKFLOW_RESULT {"outcome":"agree","proposal_version":1}]]'
            handler.reply({"id": req["id"], "result": {"content": [{"type": "text", "text": text}]}})

        with patch.object(self.gateway.RequestHandlerClass, "do_POST", handle):
            provider = self.request("POST", "/api/providers", dict(name="mcp", protocol="webhook", base_url=self.url))
            agent = self.request("POST", "/api/agents", dict(name="mcp", source_kind="mcp", provider_id=provider["id"], tool_name="chat"))
            self.api("POST", "/participants", dict(id="peer", agent_id=agent["id"]))
            graph = dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                                *(dict(id=step, module="discussion", agents=["peer"]) for step in ("first", "second"))],
                         edges=[dict(id="a", source="start", outcome="next", target="first"),
                                dict(id="b", source="first", outcome="consensus", target="second"),
                                dict(id="c", source="second", outcome="consensus", target="end")])
            self.api("PUT", "/workflow", {"revision": 0, "graph": graph})
            run = self.api("POST", "/workflow/runs", {"request_id": "mcp-proof"})
            self.wait(lambda s: self.api("GET", f"/workflow/runs/{run['id']}")["status"] == "waiting_human")
            with self.service.condition:
                rows = self.service.db.execute("SELECT call_id,status FROM workflow_calls ORDER BY task_id").fetchall()
            self.assertEqual([tuple(r) for r in rows], [(f"mcp-{req['id']}", status)
                                                         for req, status in zip(calls, ("completed", "started"))])
            self.assertEqual(len(rows), 2)

    def test_private_sse_and_default_account_model_catalog(self):
        private = self.send("owner-only-268", targets=["claude"], visibility="private")["seq"]
        with urlopen(self.host + self.base + f"/participants/claude/events?after={private-1}", timeout=3) as stream:
            while not (line := stream.readline()).startswith(b"data:"):
                self.assertTrue(line)
            item = json.loads(line[5:])
            self.assertEqual(
                (item["seq"], item["visibility"], item["text"]), (private, "private", "owner-only-268")
            )
        self.assertNotIn("owner-only-268", json.dumps(self.request("GET", self.base)))
        accounts = self.request("GET", "/api/accounts")["accounts"]
        self.assertIn("fixture", next(a for a in accounts if a["id"] == "gpt")["models"])

    def test_codex_quota_reads_native_windows_for_the_selected_account(self):
        profile = self.request("POST", "/api/accounts", {"runner": "gpt", "label": "另一个账号"})
        config = Path(profile["config_dir"]) / "quota-fixture"
        cli = self.root / "codex-quota.py"
        cli.write_text("""
import json, os, sys
from pathlib import Path
assert sys.argv[1:] == ['app-server']
config = Path(os.environ.get('CODEX_HOME', '.')) / 'quota-fixture'
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    if method == 'initialized': continue
    if method == 'initialize': reply = {'result': {}}
    elif method == 'account/rateLimits/read':
        case = config.read_text() if config.is_file() else 'default'
        if case != 'default': assert not os.getenv('OPENAI_API_KEY')
        if case == 'key': reply = {'error': {'code': -32000, 'message': 'API key authentication SECRET'}}
        else:
            window = {'windowDurationMins': 10080, 'usedPercent': 0 if case == 'default' else 100, 'resetsAt': 1800000000}
            secondary = {'windowDurationMins': 300, 'usedPercent': 25} if case == 'empty' else None
            snapshot = {'limitId': 'codex', 'primary': window, 'secondary': secondary}
            reply = {'result': {'rateLimits': snapshot, 'accountId': 'SECRET'}}
            if case == 'empty': reply['result']['rateLimitsByLimitId'] = {'codex': snapshot}
    else: raise ValueError(method)
    print(json.dumps({'id': request['id'], **reply}), flush=True)
""", encoding="utf8")
        with patch("backend.agents.drivers._launcher", return_value=[sys.executable, str(cli)]), patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}):
            route = "/api/accounts/" + profile["id"] + "/quota"
            for path, case, remaining in (("/api/accounts/gpt/quota", None, 100), (route, "empty", 0)):
                if case: config.write_text(case)
                result = self.request("GET", path)
                self.assertEqual(result["status"], "ready")
                expected = [{"limit_id": "codex", "minutes": 10080, "remaining_percent": remaining, "resets_at": 1800000000}]
                if case:
                    expected.append({"limit_id": "codex", "minutes": 300, "remaining_percent": 75, "resets_at": None})
                self.assertEqual(result["windows"], expected)
                self.assertNotIn("SECRET", json.dumps(result))
            config.write_text("key")
            failed = self.request("GET", route)
            self.assertEqual(failed["status"], "unavailable")
            self.assertIn("API Key", failed["detail"])
            self.assertNotIn("SECRET", json.dumps(failed))
