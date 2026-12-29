"""Public group composer, liaison choice and active-turn delivery."""
import json
import os
import sys
import threading
import unittest
from contextlib import nullcontext
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError

from backend.agents import drivers
from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture


class LiaisonTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()

    def test_edit_grant_is_scoped_to_the_current_contact_and_not_a_group_default(self):
        def update(seat, enabled):
            self.api("POST", "/coordination", dict(action="liaison_edit", seat=seat, enabled=enabled))

        chat = self.api("GET", self.base)["chat"]
        self.assertFalse(chat["liaison_edit"])
        for seat, value, status in [("gemini", "false", 400), ("gpt", True, 409)]:
            with self.assertRaises(HTTPError) as raised:
                update(seat, value)
            self.assertEqual(raised.exception.code, status)
        update("gemini", True)
        self.assertTrue(self.api("GET", "/view")["chat"]["liaison_edit"])
        self.api("POST", "/api/chat-defaults", {"chat_id": self.rid})
        other = self.api("POST", f"/api/projects/{chat['project_id']}/chats", {"title": "继承席位"})
        self.assertFalse(self.api("GET", "/api/chats/" + other["id"])["chat"]["liaison_edit"])
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.assertFalse(self.api("GET", self.base)["chat"]["liaison_edit"])
        self.api("POST", "/coordination", dict(action="liaison", seat="gemini"))
        self.assertFalse(self.api("GET", self.base)["chat"]["liaison_edit"])

    def test_auto_contact_changes_and_agent_rebinding_clear_edit_grants(self):
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gemini", enabled=True))
        self.api("PATCH", "/discussion", dict(order=["gemini", "gpt"]))
        self.api("PATCH", "/discussion", dict(order=["gemini", "claude"]))
        self.assertFalse(self.api("GET", self.base)["chat"]["liaison_edit"])
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gemini", enabled=True))
        self.api("PATCH", "/participants/gemini", dict(agent_id="gpt"))
        self.assertFalse(self.api("GET", self.base)["chat"]["liaison_edit"])

    def test_contact_is_a_room_seat_independent_of_coordination_and_portable(self):
        chat = self.api("GET", self.base)["chat"]
        self.assertEqual(chat["liaison"], "gemini")  # GPT is not participating in the legacy fixture.
        path = f"/api/projects/{chat['project_id']}/chats"
        default = self.api("POST", path, {"title": "内置默认"})["id"]
        self.assertEqual(self.api("GET", "/api/chats/" + default)["chat"]["liaison"], "gpt")
        self.api("POST", "/participants", dict(id="second", agent_id="gpt", display_tag="搭档"))
        self.api("POST", "/coordination", dict(action="settings", enabled=True, coordinator="gemini"))
        self.api("POST", "/coordination", dict(action="liaison", seat="second"))
        self.assertEqual(self.api("GET", self.base)["chat"]["liaison"], "second")
        self.assertEqual(self.api("GET", "/coordination")["coordinator"], "gemini")
        for invalid in ("missing", None, 1):
            with self.assertRaises(HTTPError) as caught:
                self.api("POST", "/coordination", dict(action="liaison", seat=invalid))
            with caught.exception as error:
                self.assertEqual(error.code, 400)
        self.api("POST", "/api/chat-defaults", {"chat_id": self.rid})
        other = self.api("POST", path, {"title": "继承席位"})["id"]
        self.assertEqual(self.api("GET", "/api/chats/" + other)["chat"]["liaison"], "second")
        explicit = self.api("POST", path, {"agent_ids": ["claude"]})["id"]
        self.assertEqual(self.api("GET", "/api/chats/" + explicit)["chat"]["liaison"], "claude")
        self.api("DELETE", "/participants/second")
        self.assertEqual(self.api("GET", self.base)["chat"]["liaison"], "gemini")
        self.assertEqual(self.api("GET", "/api/chats/" + other)["chat"]["liaison"], "second")


class ContactMessagingTests(FrameworkFixture, unittest.TestCase):
    def test_authorized_contact_edits_in_one_direct_turn_without_a_plan_or_workflow(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        initial = self.service.snapshot(self.rid)["room"]["phase"]
        def runner(actor, role, prompt, native, cwd, *args, **options):
            self.calls.append((actor, role, prompt, native))
            if "本轮允许你直接修改代码" in prompt:
                (cwd / "label.py").write_text("title = '新的标题'", "utf8")
            return "检查完成", "same-session"
        self.service.runner = runner
        for enabled in (False, True, False):
            self.api("POST", "/coordination", dict(action="liaison_edit", seat="gpt", enabled=enabled))
            source = self.send("把标题里的错别字改了", task="liaison")["seq"]
            snap = self.wait(lambda s: any(r["source_id"] == source and r["status"] == "completed" for r in s["runs"]))
            prompt = self.calls[-1][2]
            self.assertEqual("本轮允许你直接修改代码" in prompt, enabled)
            self.assertEqual("不得自行修改文件" in prompt, not enabled)
            self.assertEqual(snap["room"]["phase"], initial)
            if enabled:
                self.assertIn("编码前思考", prompt)
                self.assertIn("无需启动工作流", prompt)
                self.assertIn("start_workflow", prompt)
                self.assertEqual(self.calls[-1][3], "same-session")
                self.assertTrue((self.service.workspace(self.rid) / "label.py").is_file())
                sent = [e for e in snap["events"] if e["event_type"] == "liaison_reply" and source in e["refs"]]
                self.assertEqual(sent[0]["file_change_count"], 1)
                self.assertTrue(any(e["event_type"] == "exec_report" and "label.py" in e["text"] for e in snap["events"]))
        self.assertEqual([(r["actor"], r["role"]) for r in snap["runs"]], [("gpt", "direct")] * 3)
        self.assertFalse(self.api("GET", "/workflow/runs")["runs"])

    def test_edit_grant_never_overrides_native_read_only_or_applies_to_other_channels(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gpt", enabled=True))
        self.api("PATCH", "/participants/gpt/native-permissions", dict(scope="seat", client="codex", mode="read-only"))
        self.send("请改个小问题", task="liaison")
        self.wait(lambda _: len(self.calls) == 1)
        self.assertIn("只读", self.calls[0][2])
        self.assertIn("不得自行修改文件", self.calls[0][2])
        self.api("PATCH", "/participants/gpt/native-permissions", dict(scope="seat", client="codex", mode="workspace-write"))
        self.send("普通点名", targets=["gpt"])
        self.send("私聊", targets=["gpt"], visibility="private")
        self.wait(lambda _: len(self.calls) == 3)
        for call in self.calls:
            self.assertNotIn("本轮允许你直接修改代码", call[2])

    def test_revoking_edit_before_a_queued_contact_runs_prevents_write(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(actor, role, prompt, native, *args, **kwargs):
            self.calls.append(prompt)
            if len(self.calls) == 1:
                entered.set()
                release.wait(5)
            return "答复", "session"
        self.service.runner = runner
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gemini", enabled=True))
        self.send("第一件事", task="liaison")
        self.assertTrue(entered.wait(3))
        self.send("第二件事", task="liaison")
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gemini", enabled=False))
        release.set()
        self.wait(lambda _: len(self.calls) == 2)
        self.assertIn("本轮允许你直接修改代码", self.calls[0])
        self.assertIn("不得自行修改文件", self.calls[1])

    def test_repeat_questions_are_incremental_and_never_leak_private_activity(self):
        self.send("内部秘密", visibility="private", targets=["gpt"])
        self.wait(lambda _: len(self.calls) == 1)
        self.send("第一个对接问题", task="liaison")
        self.wait(lambda s: len(s["runs"]) == 1 and s["runs"][-1]["status"] == "completed")
        self.send("第二个对接问题", task="liaison")
        self.wait(lambda s: len(s["runs"]) == 2 and s["runs"][-1]["status"] == "completed")
        self.assertTrue(self.calls[-1][3])
        self.assertNotIn("内部秘密", self.calls[-1][2])
        self.assertNotIn("第一个对接问题", self.calls[-1][2])
        self.assertEqual(self.calls[-1][2].count("第二个对接问题"), 1)

    def test_disallowed_contact_combinations_have_no_side_effects(self):
        for bad in (dict(mode="interrupt"), dict(mode="note"), dict(visibility="public"),
                    dict(visibility="private", targets=["gemini"]), dict(targets=["gemini", "gpt"]),
                    dict(review_run_id=1)):
            with self.subTest(bad=bad), self.assertRaises(ApiError) as caught:
                self.send("不应派发", task="liaison", **bad)
            self.assertEqual(caught.exception.code, 400)
        snapshot = self.service.snapshot(self.rid)
        self.assertFalse(snapshot["runs"])
        self.assertFalse(any(e["text"] == "不应派发" for e in snapshot["events"]))

    def test_team_can_start_while_contact_is_still_answering(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.api("PATCH", "/discussion", dict(order=["gemini", "gpt"], mode="parallel"))
        def runner(*args, **kwargs):
            if args[1] == "direct":
                entered.set()
                release.wait(5)
            return self.run_turn(*args, **kwargs)
        self.service.runner = runner
        self.send("先帮我看看", task="liaison")
        self.assertTrue(entered.wait(3))
        self.send("正式任务")
        self.wait(lambda _: any(r == "idea" and a == "gemini" for a, r, *_ in self.calls))
        self.assertNotIn("先帮我看看", self.calls[0][2])
        release.set()
        self.wait(lambda _: any(r == "idea" and a == "gpt" for a, r, *_ in self.calls))
        self.assertEqual(sum(r == "direct" for _, r, *_ in self.calls), 1)

    def test_contact_first_then_broadcast_never_starts_team_early(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.api("PATCH", "/discussion", dict(order=["gemini", "gpt"], mode="parallel"))
        message = dict(text="只在这里商量", task="liaison", client_request_id="first")
        before = self.api("GET", "/view")["chat"]["phase"]
        sent = self.api("POST", "/messages", message)
        snap = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual(snap["room"]["phase"], before)
        self.assertEqual([(a, r) for a, r, *_ in self.calls], [("gpt", "direct")])
        self.assertIn("只在这里商量", self.calls[0][2])
        self.assertEqual(next(e for e in snap["events"] if e["id"] == sent["seq"])["target_agents"], ["gpt"])
        self.api("POST", "/coordination", dict(action="liaison", seat="gemini"))
        self.assertEqual(self.api("POST", "/messages", message)["seq"], sent["seq"])
        with self.assertRaises(ApiError) as caught:
            self.send("旧页面", targets=["gpt"], task="liaison")
        self.assertEqual(caught.exception.code, 409)
        self.send("按正式目标开始")
        self.wait(lambda _: any(r == "idea" and a == "gemini" for a, r, *_ in self.calls))
        peer = next(p for a, r, p, _ in self.calls if a == "gemini" and r == "idea")
        self.assertIn("按正式目标开始", peer)
        self.assertNotIn("只在这里商量", peer)
        self.assertNotIn("direct-answer", peer)
        self.assertEqual(sum(r == "direct" for _, r, *_ in self.calls), 1)

    def test_busy_without_steer_waits_for_same_seat_and_session(self):
        release = threading.Event()
        self.addCleanup(release.set)
        def runner(*args, **kwargs):
            if not self.calls:
                args[5]("delta", "检查进度")
                release.wait(5)
            return self.run_turn(*args, **kwargs)
        self.service.runner = runner
        self.send("进行中的任务", targets=["gemini"])
        self.wait(lambda s: any(e["text"] == "检查进度" for e in s["events"]))
        sent = self.send("到哪里了", task="liaison")
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        runs = self.service.snapshot(self.rid)["runs"]
        self.assertEqual([r["status"] for r in runs], ["running", "queued"])
        self.assertEqual(runs[-1]["source_id"], sent["seq"])
        release.set()
        snap = self.wait(lambda s: s["runs"][-1]["status"] == "completed")
        self.assertEqual([r["actor"] for r in snap["runs"]], ["gemini", "gemini"])
        self.assertEqual(len({r["chat_id"] for r in snap["runs"]}), 1)
        self.assertTrue(self.calls[-1][3])
        self.assertEqual(self.calls[-1][2].count("到哪里了"), 1)
        self.assertIn("对接人", self.calls[-1][2])


# A real bidirectional pipe, no network or live model. The first turn can
# finish only after receiving a steer on that turn, never a new turn/start.
APP_SERVER = r"""
import sys, json
respond = lambda **data: print(json.dumps(data), flush=True)
thread = "12121212-3456-4712-bbbb-123456789123"
def emit(method, **params):
    respond(method=method, params=dict(threadId=thread, turnId="active", **params))
def end(text):
    emit("item/completed", item=dict(id="answer", type="agentMessage", text=text))
    emit("turn/completed", turn=dict(id="active", status="completed"))
for line in sys.stdin:
    m = json.loads(line)
    method, params = m["method"], m.get("params", {})
    if method == "initialize":
        respond(id=m["id"], result={})
    if method in ("thread/start", "thread/resume"):
        resumed = method == "thread/resume"
        if resumed:
            assert params["threadId"] == thread
        respond(id=m["id"], result=dict(thread=dict(id=thread)))
    if method == "turn/start":
        respond(id=m["id"], result=dict(turn=dict(id="active")))
        if not resumed:
            emit("item/agentMessage/delta", itemId="answer", delta="READY")
        else:
            assert "check-now" in params["input"][0]["text"]
            end("QUEUED")
    if method == "turn/steer":
        assert not resumed and params["threadId"] == thread and params["expectedTurnId"] == "active"
        assert len(params["input"]) == 1 and "check-now" in params["input"][0]["text"]
        if sys.argv[1] == "reject":
            respond(id=m["id"], error=dict(code=-32601, message="not supported"))
        elif sys.argv[1] == "accept":
            respond(id=m["id"], result=dict(turnId="active"))
        else:
            respond(id=m["id"], result=dict(turnId="wrong"))
        end("READY OK")
"""


class NativeContactTests(FrameworkFixture, unittest.TestCase):
    def test_connection_drop_after_original_result_does_not_lose_the_delivery(self):
        program = r"""
import json, sys
sid = '00000000-1234-4000-a000-000000000012'
def emit(**fields):
    print(json.dumps(dict(fields, session_id=sid)), flush=True)
main = json.loads(sys.stdin.readline())
emit(type='command_lifecycle', command_uuid=main['uuid'], state='started')
emit(type='assistant', message=dict(content=[dict(type='text', text='working')]))
extra = json.loads(sys.stdin.readline())
assert extra['session_id'] == sid
emit(type='command_lifecycle', command_uuid=extra['uuid'], state='queued')
emit(type='result', subtype='success', result='original complete')
"""
        cmd = [sys.executable, "-u", "-X", "utf8", "-c", program]
        self.enterContext(patch.object(drivers, "_native_command", return_value=(cmd, None)))
        self.service.runner = drivers.run_agent
        self.api("POST", "/coordination", dict(action="liaison", seat="claude"))
        self.send("first", targets=["claude"])
        self.wait(lambda s: any(e["text"] == "working" for e in s["events"]))
        self.send("second", task="liaison")
        snap = self.wait(lambda s: any(e["event_type"] == "liaison_uncertain" for e in s["events"])
                         and s["runs"][0]["status"] != "running")
        self.assertEqual([r["status"] for r in snap["runs"]], ["completed"])
        self.assertTrue(any(e["kind"] == "message" and e["text"].endswith("original complete") for e in snap["events"]))

    @unittest.skipUnless(os.getenv("WORKBENCH_TEST_CLAUDE"), "optional isolated Claude Code")
    def test_installed_claude_separates_original_result_from_queued_answer(self):
        from tests.verify_room import LocalModel, isolated_environment

        started, release, inserted = threading.Event(), threading.Event(), threading.Event()
        requests = []

        class Model(LocalModel):
            def do_POST(self):
                if self.path.split("?")[0] != "/v1/messages":
                    self.send_error(404)
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(json.dumps(body["messages"]))
                if len(requests) == 1:
                    started.set()
                    release.wait(5)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for name, fields in self.claude_events(body["model"], f"answer-{len(requests)}"):
                    payload = json.dumps(dict(type=name, **fields))
                    self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Model))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        env = isolated_environment(self.root, f"http://127.0.0.1:{server.server_port}")
        env.update({k: str(self.root) for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME")})
        command = [os.environ["WORKBENCH_TEST_CLAUDE"], "--print", "--verbose", "--input-format", "stream-json",
                   "--output-format", "stream-json", "--permission-prompt-tool", "stdio"]
        self.enterContext(patch.object(drivers, "_native_command", return_value=(command, env)))
        from backend.agents.native_turns import JsonLines
        send = JsonLines.send

        def trace(client, payload, *args, **kwargs):
            send(client, payload, *args, **kwargs)
            if "progress-marker" in json.dumps(payload):
                inserted.set()

        self.enterContext(patch.object(JsonLines, "send", trace))
        self.service.runner = drivers.run_agent
        self.api("POST", "/coordination", dict(action="liaison", seat="claude"))
        self.send("first-request", targets=["claude"])
        self.assertTrue(started.wait(10), str(self.service.snapshot(self.rid)["runs"])[-600:])
        sent = self.send("progress-marker", task="liaison")
        self.assertTrue(inserted.wait(3))
        release.set()
        snap = self.wait(lambda s: s["runs"][0]["status"] == "completed")
        self.assertEqual(len(snap["runs"]), 1)
        replies = {e["event_type"]: e for e in snap["events"] if e["kind"] == "message"}
        self.assertEqual(replies["direct"]["text"], "answer-1")
        self.assertEqual(replies["liaison_reply"]["text"], "answer-2")
        self.assertEqual(replies["liaison_reply"]["refs"], [sent["seq"]])
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].count("progress-marker"), 1)

    @unittest.skipUnless(os.getenv("WORKBENCH_TEST_AGY"), "optional isolated Antigravity ACP")
    def test_installed_antigravity_receives_insert_on_same_turn(self):
        from tests.verify_drivers import Fixture
        from tests.verify_room import isolated_environment

        started, release, cancel = threading.Event(), threading.Event(), threading.Event()
        requests, outcomes, answers = [], [], []

        class Model(Fixture):
            def do_POST(self):
                # The CLI may also generate a title on a separate lightweight model.
                if "streamGenerateContent" in self.path and "flash-lite" not in self.path:
                    if not started.is_set():
                        started.set()
                        release.wait(3)
                    requests.append(self.path)
                try:
                    super().do_POST()
                except ConnectionError:
                    if "flash-lite" not in self.path:
                        raise

        class Inbox:
            inflight = None

            def take(self):
                if started.is_set() and not self.inflight and not outcomes:
                    self.inflight = 1
                    threading.Timer(.4, release.set).start()
                    return "progress-marker"

            def settle(self, outcome, reply=""):
                self.inflight = None
                outcomes.append(outcome)
                answers.append(reply)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Model))
        server.markers, server.requests, server.gemini_key = ["progress-marker"], [], "local-fixture"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        endpoint = f"http://127.0.0.1:{server.server_port}"
        home = self.root / "agy-home"
        config = home / ".gemini/antigravity-cli/settings.json"
        config.parent.mkdir(parents=True)
        model = f"gemini-api://{endpoint}/models/gemini-2.5-pro"
        config.write_text(json.dumps({"modelProvider": "gemini", "customModels": [{"modelName": model, "label": "fixture"}]}), encoding="utf8")
        env = isolated_environment(self.root, endpoint)
        env.update({k: str(home) for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME")})
        env.update(GEMINI_API_KEY=server.gemini_key, GOOGLE_GEMINI_BASE_URL=endpoint)
        command = [os.environ["WORKBENCH_TEST_AGY"], "--model", model, "acp"]
        self.enterContext(patch.object(drivers, "_native_command", return_value=(command, env)))
        guard = threading.Timer(25, cancel.set)
        self.addCleanup(guard.cancel)
        guard.start()

        def notify(*_):
            pass

        notify.steering = lambda: nullcontext(Inbox())
        with drivers.dispatch_runner(drivers.run_agent, "gemini") as send:
            answer, sid = send("gemini", "direct", "first-public-request", None, self.root, notify, cancel,
                               settings={"connection_mode": "account", "model": model})
        self.assertTrue(sid)
        self.assertEqual(answer, "Gemini public reply")
        self.assertEqual(outcomes, ["accepted"])
        self.assertEqual([a.strip() for a in answers], ["Gemini public reply"])
        self.assertEqual(len(requests), 2)
        self.assertEqual(sum("progress-marker" in seen for seen, name, _ in server.requests if "flash-lite" not in name), 1)

    @unittest.skipUnless(os.getenv("WORKBENCH_TEST_CODEX"), "optional isolated Codex app-server")
    def test_installed_codex_receives_insert_on_same_turn(self):
        from tests.verify_room import LocalModel, isolated_environment

        started, release = threading.Event(), threading.Event()
        requests = []
        class Model(LocalModel):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body["input"])
                if len(requests) == 1:
                    started.set()
                    release.wait(6)
                events = self.codex_events(body["model"], f"answer-{len(requests)}")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for i, (name, fields) in enumerate(events):
                    payload = json.dumps(dict(type=name, sequence_number=i, **fields))
                    self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Model))
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        env = isolated_environment(self.root, "http://127.0.0.1:%d" % server.server_port)
        command = [os.environ["WORKBENCH_TEST_CODEX"], "app-server", "--listen", "stdio://"]
        self.enterContext(patch.object(drivers, "_native_command", return_value=(command, env)))
        self.service.runner = drivers.run_agent
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.send("first-public-request", targets=["gpt"])
        self.assertTrue(started.wait(8), str(self.service.snapshot(self.rid)["runs"])[-600:])
        self.send("progress-marker", task="liaison")
        self.wait(lambda s: any(e["event_type"] == "liaison_accepted" for e in s["events"]))
        release.set()
        snap = self.wait(lambda s: s["runs"][0]["status"] == "completed")
        self.assertEqual(len(snap["runs"]), 1)
        self.assertEqual(len(requests), 2)
        self.assertEqual(json.dumps(requests[-1]).count("progress-marker"), 1)
        self.assertTrue(any("answer-2" in e["text"] and e["kind"] == "message" for e in snap["events"]))

    def steer(self, outcome, *, mention=False):
        command = [sys.executable, "-u", "-X", "utf8", "-c", APP_SERVER, outcome]
        self.enterContext(patch.object(drivers, "_native_command", return_value=(command, os.environ.copy())))
        self.service.runner = drivers.run_agent
        self.api("POST", "/coordination", dict(action="liaison", seat="gemini" if mention else "gpt"))
        self.send("running-job", targets=["gpt"])
        self.wait(lambda s: any(e["text"] == "READY" for e in s["events"]))
        request = dict(text="@gpt check-now" if mention else "check-now", client_request_id="ask-once")
        if not mention:
            request["task"] = "liaison"
        seq = self.api("POST", "/messages", request)["seq"]
        self.assertEqual(seq, self.api("POST", "/messages", request)["seq"])
        snap = self.wait(lambda s: all(r["status"] == "completed" for r in s["runs"]))
        return seq, snap

    def test_mention_steers_codex_before_turn_finishes(self):
        seq, snap = self.steer("accept", mention=True)
        self.assertEqual(len(snap["runs"]), 1)
        self.assertEqual([(e["refs"], e["run_id"]) for e in snap["events"] if e["event_type"] == "mention_accepted"],
                         [([seq], snap["runs"][0]["id"])])
        self.assertFalse(any(e["event_type"] == "liaison_accepted" for e in snap["events"]))
        self.assertTrue(any(e["text"] == "READY OK" for e in snap["events"]))

    def test_steer_in_place_with_ack_does_not_spawn_another_run(self):
        seq, snap = self.steer("accept")
        self.assertEqual(len(snap["runs"]), 1)
        self.assertEqual([e["refs"] for e in snap["events"] if e["event_type"] == "liaison_accepted"], [[seq]])
        self.assertTrue(any(e["text"] == "READY OK" for e in snap["events"]))

    def test_explicit_rejection_falls_back_once_after_current_turn(self):
        seq, snap = self.steer("reject")
        self.assertEqual(len(snap["runs"]), 2)
        self.assertEqual(snap["runs"][-1]["source_id"], seq)
        self.assertTrue(any(e["text"] == "QUEUED" and e["event_type"] == "liaison_reply" for e in snap["events"]))

    def test_ambiguous_confirmation_never_resends_or_claims_delivery(self):
        seq, snap = self.steer("wrong")
        self.assertEqual(len(snap["runs"]), 1)
        self.assertEqual([e["refs"] for e in snap["events"] if e["event_type"] == "liaison_uncertain"], [[seq]])
