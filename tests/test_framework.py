"""End-to-end checks for configurable seats, shared history and approval."""

import json
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

from backend import room_app
from tests.test_room import fixture_runner_info, workbench_browser


class FrameworkFixture:
    def setUp(self):
        self.enterContext(patch("backend.agents.runner_catalog.inspect_runner", side_effect=fixture_runner_info))
        self.enterContext(patch("backend.agents.runner_catalog.login_status", return_value="configured"))
        self.enterContext(
            patch("backend.agents.runner_catalog.scan_models", side_effect=lambda a: ("fixture", fixture_runner_info(a)["models"]))
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.calls = []
        self.join = None
        self.service = room_app.RoomService(self.root, runner=self.run_turn, native_store=False)
        self.addCleanup(self.service.close)
        self.rid = self.service.create()["id"]
        self.base = "/api/chats/" + self.rid

    def run_turn(self, actor, role, prompt, native, cwd, callback, cancel, **options):
        self.calls.append((actor, role, prompt, native))
        if role == "idea" and self.join:
            self.join.wait(4)
        if role in ("idea", "critique"):
            reply = actor + "-evidence\n[[STANCE:" + ("agree" if role == "critique" else "propose") + "]]"
        elif role == "summary":
            reply = "共识：实现接口。分歧：存储。分工：见配置。待决定：无。\n[[SCOPE:BACKEND]]"
        elif role == "backend":
            (cwd / "result.txt").write_text("done", "utf8")
            reply = "写入完成\n[[IMPLEMENTED]]"
        elif role == "review":
            callback("read", "result.txt")
            reply = "已读\n[[APPROVED]]"
        else:
            reply = "direct-answer"
        return reply, native or str(uuid.uuid4())

    def api(self, method, path, data=None):
        result = self.service.framework.route(method, self.base + path, data or {})
        return result[1]

    def send(self, text, **extra):
        return self.api("POST", "/messages", dict(text=text, client_request_id=uuid.uuid4().hex, **extra))

    def use_http(self):
        server = room_app.make_server(self.service, port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        browser = workbench_browser(server)
        def request(method, path, data=None, *, content_type="application/json"):
            target = path if path.startswith("/api/") else self.base + path
            req = Request(f"http://127.0.0.1:{server.server_port}{target}", method=method,
                          data=data if isinstance(data, bytes) else json.dumps(data).encode() if data is not None else None,
                          headers={"Content-Type": content_type})
            with browser.open(req, timeout=5) as response:
                return json.load(response) if response.headers.get_content_type() == "application/json" else response.read()
        self.api = request

    def wait(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            snap = self.service.snapshot(self.rid)
            if predicate(snap):
                return snap
            time.sleep(0.02)
        self.fail(str(snap["runs"])[-4000:])


class FrameworkTests(FrameworkFixture, unittest.TestCase):
    def test_selected_registered_agents_own_the_room_and_survive_migration(self):
        self.use_http()
        script = self.root / "local_reply.py"
        script.write_text('import json,sys\njson.load(sys.stdin)\nprint(json.dumps({"text":"local reply"}))', encoding="utf8")
        agents = [self.api("POST", "/api/agents", dict(name=name, source_kind="custom_cli",
                  command=[sys.executable, str(script)]))["id"] for name in ("WorkBuddy", "Kimi")]
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        url = f"/api/projects/{pid}/chats"
        before = len(self.api("GET", url)["chats"])
        for invalid in ([], [agents[0], agents[0]], ["missing"], [None]):
            with self.subTest(invalid=invalid), self.assertRaises(HTTPError):
                self.api("POST", url, dict(agent_ids=invalid))
        self.assertEqual(len(self.api("GET", url)["chats"]), before)
        room = self.api("POST", url, dict(agent_ids=agents, discussion=dict(mode="parallel", manual_approval=True)))
        self.rid = room["id"]
        self.base = "/api/chats/" + self.rid
        with self.service.tx() as db:
            room_app.framework.migrate(db)
        snapshot = self.api("GET", self.base)
        self.assertEqual([(s["id"], s["agent_id"]) for s in snapshot["participants"]], list(zip(("workbuddy", "kimi"), agents)))
        discussion = self.api("GET", "/discussion")
        self.assertEqual(discussion["order"], ["workbuddy", "kimi"])
        self.assertEqual(discussion["assignments"], dict(backend="workbuddy", synthesis="workbuddy", frontend="kimi", review="kimi"))
        self.assertEqual({s["actor"] for s in self.service.snapshot(self.rid)["chats"]}, {"workbuddy", "kimi"})
        self.send("@kimi 确认")
        self.wait(lambda s: any(e["text"] == "local reply" for e in s["events"]))
        self.assertEqual([r["participant_id"] for r in self.service.snapshot(self.rid)["runs"]], ["kimi"])

    def test_composer_explains_native_permissions_and_approves_a_note(self):
        def post(text, key, **extra):
            return self.api("POST", "/messages", dict(text=text, client_request_id=key, **extra))

        result = self.send("/权限 席位 @gpt 只读")
        event = next(e for e in self.service.snapshot(self.rid)["events"] if e["id"] == result["seq"])
        self.assertIn("原生客户端", event["text"])
        self.assertNotIn("permissions", self.api("GET", "/participants/gpt")["overrides"])
        with self.assertRaises(room_app.ApiError):
            self.send("/权限 项目 @gpt 终端", targets=["gpt"], visibility="private")
        self.send("提到 /权限 项目 @gpt 只读", mode="note")
        with patch("backend.agents.native_history.client_home", return_value=self.root), patch("backend.framework.subprocess.Popen") as editor:
            first = post("/原生权限 @gpt", "open")
            self.assertEqual(post("/原生权限 @gpt", "open")["seq"], first["seq"])
            self.assertEqual(editor.call_count, 1)
            with self.assertRaises(room_app.ApiError):
                post("/权限 项目 @gpt 只读", "open")
        snap = self.service.snapshot(self.rid)
        self.assertEqual(snap["runs"], [])
        self.assertFalse(snap["room"]["discussion_configured"])
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.send("讨论交付方式")
        before = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.send("/附言 v1 先用 JSON")
        self.send("/附言 v1 最终用 TXT")
        self.assertEqual(len(before["runs"]), len(self.service.snapshot(self.rid)["runs"]))
        self.api("POST", "/proposals/1/approve", {"start": False})
        proposal = self.api("GET", "/proposals")["proposals"][0]
        self.assertEqual(proposal["user_addendum"], "最终用 TXT")
        self.assertEqual(proposal["contract_text"].count("最终用 TXT"), 1)
        self.assertNotIn("先用 JSON", proposal["contract_text"])
        with self.assertRaises(room_app.ApiError):
            self.send("/附言 v1 过期")

    def test_private_native_confirmation_stays_private_and_resumes_the_same_run(self):
        self.use_http()
        turns = []
        def runner(actor, role, prompt, native, cwd, notify, cancel, **options):
            turns.append(actor)
            index = notify("native_approval", dict(detail="native-tool fixture", options=["允许本次", "拒绝本次"],
                                                   connected=lambda: True))
            return f"native-choice-{index}", native or str(uuid.uuid4())
        self.service.runner = runner
        private = dict(visibility="private", targets=["gpt"])
        self.send("测试工具确认", **private)
        def pending(_):
            with self.service.condition:
                return bool(self.service.framework.native_approvals)
        self.wait(pending)
        with self.service.condition:
            qid, = self.service.framework.native_approvals
        def question():
            return next(e for e in self.api("GET", "/participants/gpt/private")["events"] if e["id"] == qid)
        self.assertEqual(question()["native_approval"], dict(detail="native-tool fixture", options=["允许本次", "拒绝本次"]))
        command = f"/回答 #{qid} "
        with self.assertRaises(HTTPError) as public:
            self.send(command + "1")
        self.assertEqual(public.exception.code, 404)
        with self.assertRaises(HTTPError) as invalid:
            self.send(command + "3", **private)
        self.assertEqual(invalid.exception.code, 400)
        self.api("POST", f"/participants/gpt/questions/{qid}/answer", {"text": "2"})
        snap = self.wait(lambda _: self.api("GET", "/participants/gpt/private")["runs"][-1]["status"] == "completed")
        self.assertIsNone(question()["native_approval"])
        self.assertEqual(turns, ["gpt"])
        self.assertFalse(any(e["id"] == qid for e in snap["events"]))
        with self.service.condition:
            rows = self.service.db.execute("SELECT text,visibility,targets FROM events WHERE room_id=? AND "
                                           "(event_type LIKE 'native_approval%' OR (kind='whisper' AND text='native-choice-1')) ORDER BY id",
                                           (self.rid,)).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertIn(f"/回答 #{qid}", rows[0]["text"])
        self.assertTrue(all(r["visibility"] == "private" and json.loads(r["targets"]) == ["gpt"] for r in rows))
        self.assertEqual(rows[-1]["text"], "native-choice-1")
        self.send(command + "2", **private)
        with self.assertRaises(HTTPError) as duplicate:
            self.send(command + "1", **private)
        self.assertEqual(duplicate.exception.code, 409)

    def test_disconnected_native_request_loses_choices_in_public_history(self):
        self.use_http()
        connected = threading.Event()
        connected.set()
        def runner(actor, role, prompt, native, cwd, notify, cancel, **options):
            notify("native_approval", dict(detail="browse_skill", options=["Allow", "Deny"], connected=connected.is_set))
            return "done", native or str(uuid.uuid4())
        self.service.runner = runner
        self.send("检查 Skill", targets=["gpt"])
        snap = self.wait(lambda s: any(e["event_type"] == "native_approval" for e in s["events"]))
        question = next(e for e in snap["events"] if e["event_type"] == "native_approval")
        self.assertEqual(question["native_approval"]["options"], ["Allow", "Deny"])
        connected.clear()
        self.wait(lambda s: any(r["id"] == question["run_id"] and r["status"] == "failed" for r in s["runs"]))
        old = next(e for e in self.api("GET", "")["events"] if e["id"] == question["id"])
        self.assertIsNone(old["native_approval"])
        with self.assertRaises(HTTPError) as expired:
            self.api("POST", f"/participants/gpt/questions/{question['id']}/answer", {"text": "1"})
        self.assertEqual(expired.exception.code, 409)

    def test_advance_to_summary_once_despite_late_critique(self):
        self.use_http()
        self.api("PATCH", "/discussion", dict(mode="sequential", max_rounds=None))
        entered, release = threading.Event(), threading.Event()
        idea_entered, idea_release = threading.Event(), threading.Event()

        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "idea":
                idea_entered.set()
                idea_release.wait(5)
            if role == "critique":
                entered.set()
                if not release.wait(8):
                    raise TimeoutError("评议未获释放")
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)

        self.service.runner = runner
        self.send("讨论导出接口")
        try:
            self.assertTrue(idea_entered.wait(3))
            note = self.send("导出还需支持制表符")["seq"]
            idea_release.set()
            self.assertTrue(entered.wait(3))
            self.send("导出要保留列名")
            actions = self.api("GET", "/stage-actions")["actions"]
            action, = [item for item in actions if item["target"] == "summary"]
            self.api("POST", "/advance", action)
            self.api("POST", "/advance", action)
        finally:
            idea_release.set()
            release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        idea = next(e["id"] for e in snap["events"] if e["event_type"] == "idea")
        critique = next(r for r in snap["runs"] if r["role"] == "critique")
        self.assertEqual((critique["source_id"], critique["supplement_ids"]), (idea, [note]))
        self.assertNotIn("critique", [e["event_type"] for e in snap["events"]])
        self.send("拍板附言：列名沿用原文")
        confirm, = self.api("GET", "/stage-actions")["actions"]
        self.assertEqual((confirm["target"], confirm["seats"]), ("backend", ["gpt"]))
        self.assertEqual(self.api("POST", "/advance", confirm)["seq"], self.api("POST", "/advance", confirm)["seq"])
        self.wait(lambda s: any(r["role"] == "backend" and r["status"] == "completed" for r in s["runs"]))
        roles = [role for _, role, _, _ in self.calls]
        for role in ("idea", "critique", "summary", "backend"):
            self.assertEqual(roles.count(role), 1, role)
        summary = next(prompt for _, role, prompt, _ in self.calls if role == "summary")
        implementation = next(prompt for _, role, prompt, _ in self.calls if role == "backend")
        self.assertIn("导出要保留列名", summary)
        self.assertIn("拍板附言：列名沿用原文", implementation)
        self.assertEqual(len(self.api("GET", "/proposals")["proposals"]), 1)

    def test_advance_to_frontend_waits_for_backend_exit(self):
        self.use_http()
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1,
                                              assignments={"review": "gemini", "frontend": "gemini"}))
        started, stopping, release, exited = (threading.Event() for _ in range(4))
        frontend_calls = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "backend":
                (cwd / "partial.txt").write_text("已写入", "utf8")
                started.set()
                try:
                    if not cancel.wait(8):
                        raise TimeoutError("后端未收到停止请求")
                    stopping.set()
                    if not release.wait(8):
                        raise TimeoutError("后端未获释放")
                    raise InterruptedError("用户跳过后端")
                finally:
                    exited.set()
            if role == "frontend":
                frontend_calls.append((exited.is_set(), prompt, (cwd / "partial.txt").read_text("utf8")))
                (cwd / "page.html").write_text("<main>导出</main>", "utf8")
                return "页面已写入\n[[IMPLEMENTED]]", native or str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)

        self.service.runner = runner
        self.send("实现导出接口和页面")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "fullstack", "start": True})
        try:
            self.assertTrue(started.wait(3))
            note = self.send("下载按钮显示文件类型")
            self.assertEqual(note["delivery_status"], "received")
            actions = self.api("GET", "/stage-actions")["actions"]
            action, = [item for item in actions if item["target"] == "frontend"]
            self.assertEqual(action["skipped"], ["backend", "review"])
            self.assertEqual(action["seats"], ["gemini"])
            self.assertEqual([step["seats"] for step in action["skipped_steps"]], [["gpt"], ["gemini"]])
            self.api("POST", "/advance", action)
            self.api("POST", "/advance", action)
            self.assertTrue(stopping.wait(3))
            self.assertEqual(frontend_calls, [])
            self.assertEqual(self.api("GET", "/stage-actions")["status_text"], "正在停止后端")
            second = self.send("切换期间也要保留这句")
            self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "handoff")
        finally:
            release.set()
        snap = self.wait(lambda s: any(r["role"] == "frontend" and r["status"] == "completed" for r in s["runs"]))
        frontend_call, = frontend_calls
        old_writer_exited, prompt, retained = frontend_call
        self.assertTrue(old_writer_exited)
        self.assertEqual(retained, "已写入")
        self.assertIn("下载按钮显示文件类型", prompt)
        self.assertIn(action["label"], prompt)
        self.assertIn("切换期间也要保留这句", prompt)
        writer = next(r for r in snap["runs"] if r["role"] == "frontend")
        self.assertEqual(writer["supplement_ids"], [note["seq"], second["seq"]])
        self.assertTrue(any(action["label"] in (event["text"] or "") for event in snap["events"]))
        roles = [r["role"] for r in snap["runs"]]
        self.assertEqual(roles.count("idea"), 1)
        self.assertEqual(roles.count("frontend"), 1)
        self.assertNotIn("review", roles)

    def test_unknown_writer_exit_keeps_the_handoff_waiting(self):
        import os
        self.api("PATCH", "/discussion", dict(max_rounds=1))
        started = threading.Event()
        drivers = room_app.drivers
        with drivers._start_cli([sys.executable, "-c", "import time; time.sleep(30)"], self.root, os.environ.copy()) as proc, \
                drivers._process_tree(proc, suspended=bool(drivers.SUSPENDED)) as tree:
            def runner(actor, role, *args, **opts):
                if role == "backend":
                    args[-2]("process_started", {"tree": tree, "pid": proc.pid})
                    started.set()
                    args[-1].wait(5)
                    raise drivers.ProcessExitUnknown("无法核实退出")
                return self.run_turn(actor, role, *args, **opts)
            self.service.runner = runner
            self.send("实现接口")
            self.assertTrue(started.wait(3))
            review = next(a for a in self.api("GET", "/stage-actions")["actions"] if a["target"] == "review")
            self.api("POST", "/advance", review)
            self.wait(lambda s: s["runs"][-1]["status"] == "needs_review")
            state = self.api("GET", "/stage-actions")
            self.assertEqual((state["phase"], state["actions"]), ("handoff", []))
            self.assertIn("退出状态待核对", state["status_text"])
            self.assertNotIn("review", [role for _, role, *_ in self.calls])
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([r["status"] for r in done["runs"] if r["role"] == "backend"], ["interrupted"])
        self.assertEqual([r["status"] for r in done["runs"] if r["role"] == "review"], ["completed"])

    def test_already_queued_writer_from_another_chat_waits_for_project_tree_exit(self):
        import os
        self.use_http()
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        other = self.api("POST", f"/api/projects/{pid}/chats", dict(participants=[]))["id"]
        self.api("PATCH", "/discussion", dict(max_rounds=1))
        self.api("PATCH", f"/api/chats/{other}/discussion", dict(max_rounds=1))
        entered, release, another_ran = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        drivers = room_app.drivers
        with drivers._start_cli([sys.executable, "-c", "import time; time.sleep(30)"], self.root, os.environ.copy()) as proc, \
                drivers._process_tree(proc, suspended=bool(drivers.SUSPENDED)) as tree:
            def runner(actor, role, *args, **opts):
                if role == "backend":
                    if not entered.is_set():
                        entered.set()
                        release.wait(6)
                        raise drivers.ProcessExitUnknown("退出待确认", tree)
                    another_ran.set()
                return self.run_turn(actor, role, *args, **opts)
            self.service.runner = runner
            self.send("第一群开发后端")
            self.assertTrue(entered.wait(3))
            self.api("POST", f"/api/chats/{other}/messages", dict(text="第二群开发后端", client_id="second"))
            self.wait(lambda _: any(r["role"] == "backend" and r["status"] == "queued"
                                    for r in self.service.snapshot(other)["runs"]))
            release.set()
            self.wait(lambda s: s["runs"][-1]["status"] == "needs_review")
            self.assertFalse(another_ran.wait(0.3))
        self.wait(lambda _: self.service.snapshot(other)["room"]["phase"] == "done")
        self.assertTrue(another_ran.is_set())
        self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "paused")

    def test_handoff_waits_for_every_unconfirmed_exit_in_project(self):
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        other = self.service.workbench.group_chats(pid, {"participants": []})["id"]
        with self.service.condition:
            with self.service.tx() as db:
                for rid in (self.rid, other):
                    seq = self.service.event(db, rid, "user", "user", "交接")
                    db.execute("INSERT INTO runs(room_id,role,actor,status,source_id,exit_guard,advance_id) "
                               "VALUES(?,'backend','gpt','needs_review',?,?,?)", (rid, seq, json.dumps({"room":rid}), seq))
                    if rid == self.rid:
                        db.execute("UPDATE rooms SET phase='handoff',stage_advance_id=?,ready_role='delivery' WHERE id=?", (seq, rid))
            with patch.object(room_app.drivers, "tree_exited", side_effect=lambda tree: tree["room"] == self.rid):
                self.service.next_exit_check = 0
                self.service.refresh_process_exits()
            self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "handoff")
            self.assertEqual(self.service.snapshot(self.rid)["runs"][-1]["status"], "interrupted")
            with patch.object(room_app.drivers, "tree_exited", return_value=True):
                self.service.next_exit_check = 0
                self.service.refresh_process_exits()
            self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "done")
            self.assertEqual(self.service.snapshot(other)["runs"][-1]["status"], "interrupted")

    def test_plain_supplements_at_approval_are_frozen_together(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.send("讨论导出格式")
        before = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        notes = ["保留中文标题", "导出文件使用 UTF-8"]
        for note in notes:
            self.send(note)
        after = self.service.snapshot(self.rid)
        self.assertEqual(after["room"]["phase"], "awaiting_approval")
        self.assertEqual(len(after["runs"]), len(before["runs"]))
        proposal, = self.api("GET", "/proposals")["proposals"]
        for note in notes:
            self.assertIn(note, proposal["user_addendum"])
        self.api("POST", "/proposals/1/approve", {"start": False, "addendum": "人工验收"})
        frozen, = self.api("GET", "/proposals")["proposals"]
        for note in notes:
            self.assertEqual(frozen["contract_text"].count(note), 1)
        self.assertIn("人工验收", frozen["contract_text"])

    def test_delivery_lists_unsent_note_and_can_return_it_to_original_seat(self):
        self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=True, assignments={"frontend": "gpt"}))
        entered, release = threading.Event(), threading.Event()
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "frontend":
                prompts.append((actor, prompt))
                entered.set()
                release.wait(5)
                return "页面完成\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        self.send("实现页面")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "frontend"})
        try:
            self.assertTrue(entered.wait(3))
            note = self.send("最后才收到的说明")["seq"]
        finally:
            release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertTrue(any(e["event_type"] == "undelivered_supplements" and note in e["refs"] for e in snap["events"]))
        state = self.api("GET", "/stage-actions")
        self.assertEqual([m["id"] for m in state["pending_supplements"]], [note])
        action, = state["actions"]
        self.assertEqual((action["target"], action["seats"]), ("continue_owner", ["gpt"]))
        self.api("POST", "/advance", action)
        self.api("POST", "/advance", action)
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([a for a, _ in prompts], ["gpt", "gpt"])
        self.assertNotIn("最后才收到的说明", prompts[0][1])
        self.assertIn("最后才收到的说明", prompts[1][1])
        self.assertEqual(self.api("GET", "/stage-actions")["pending_supplements"], [])

    def test_implementation_can_finish_after_25_tool_receipts(self):
        self.api("PATCH", "/discussion", dict(max_rounds=1))
        count = 0
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            nonlocal count
            if role == "backend":
                count += 1
                if count == 2:
                    self.assertNotIn("本次职责 backend", prompt)
                    self.assertIn("本次工具回执", prompt)
                if count <= 26:
                    return "[[LIST_MESSAGES 1]]", native or str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        self.send("实现功能")
        snap = self.wait(lambda s: s["room"]["phase"] in ("done", "paused"))
        self.assertEqual((snap["room"]["phase"], count), ("done", 27))

    def test_old_file_request_cannot_edit_the_workspace_or_trigger_a_second_call(self):
        self.api("PATCH", "/discussion", dict(max_rounds=1))
        target = self.service.workspace(self.rid) / "result.txt"
        target.write_text("original", "utf8")
        requests = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role != "backend":
                return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
            requests.append(prompt)
            if len(requests) == 1:
                return '[[TOOL {"tool":"write_file","path":"result.txt","content":"changed"}]]', native
            return "完成。\n[[IMPLEMENTED]]", native

        self.service.runner = runner
        self.send("实现功能")
        snap = self.wait(lambda s: s["room"]["phase"] in ("done", "paused"))
        self.assertEqual(target.read_text("utf8"), "original")
        self.assertEqual(len(requests), 1)
        self.assertNotIn("[[TOOL", requests[0])
        self.assertIn("原生", snap["runs"][-1]["error"])

    def test_file_lookups_from_chat_do_not_return_workspace_content(self):
        work = self.service.workspace(self.rid)
        (work / "sample.txt").write_text("only-on-disk", "utf8")
        prompts = []

        for op in ("read_file", "glob", "grep", "apply_patch"):
            with self.subTest(op=op):
                before = len(prompts)
                def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
                    prompts.append(prompt)
                    if len(prompts) > before + 1:
                        return "查询结束", native
                    request = dict(tool=op, path="sample.txt", pattern="*.txt", old="only-on-disk", new="changed")
                    return "[[TOOL " + json.dumps(request) + "]]", native

                self.service.runner = runner
                seq = self.send("查询本次文件", targets=["gpt"], overrides={"permissions": "read_only"})["seq"]
                snap = self.wait(lambda s: any(r["source_id"] == seq and (r["error"] or r["status"] == "completed")
                                               for r in s["runs"]))
                run = next(r for r in snap["runs"] if r["source_id"] == seq)
                self.assertIn("工作台文件工具已停用", run["error"])
                self.assertEqual(len(prompts), before + 1)
                self.assertNotIn("本轮只读", prompts[before])
                self.assertEqual((work / "sample.txt").read_text("utf8"), "only-on-disk")

    def test_discussion_queries_chat_history_with_file_permissions_off(self):
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            prompts.append(prompt)
            if len(prompts) == 1:
                return "[[LIST_MESSAGES 1]]", native or str(uuid.uuid4())
            if len(prompts) == 2:
                mid = self.service.snapshot(self.rid)["runs"][-1]["source_id"]
                return f"[[READ_MESSAGE {mid} 1]]", native
            return "已查到原文", native

        self.service.runner = runner
        self.send("群聊原文 db-check", targets=["gpt"], overrides={"permissions": "discuss_only"})
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual(len(prompts), 3)
        self.assertIn('"messages":', prompts[1])
        self.assertIn("群聊原文 db-check", prompts[2])
        self.assertIn("无需文件权限", prompts[0])
        self.assertIn("[[LIST_MESSAGES", prompts[0])
        self.assertIn("[[READ_MESSAGE", prompts[0])
        self.assertNotIn("[[TOOL", prompts[0])

    def test_direct_delivery_after_failed_preflight_preserves_undelivered_text(self):
        self.use_http()
        self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=True))
        self.send("制作导出页面")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "frontend", "start": False})
        note = self.send("保留完整的导出标题")["seq"]
        actions = self.api("GET", "/stage-actions")["actions"]
        self.assertEqual([a["target"] for a in actions], ["frontend", "delivery"])
        with patch.object(self.service.framework, "native_settings", side_effect=ValueError("未通过登录检查")):
            self.api("POST", "/advance", actions[0])
            snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertEqual(snap["runs"][-1]["supplement_ids"], [])
        self.assertIsNone(snap["runs"][-1]["invoked_ms"])
        state = self.api("GET", "/stage-actions")
        self.assertEqual([v["id"] for v in state["pending_supplements"]], [note])
        early, = state["actions"]
        self.assertEqual((early["target"], early["skipped"]), ("delivery", ["frontend"]))
        self.api("POST", "/advance", early)
        self.api("POST", "/advance", early)
        done = self.service.snapshot(self.rid)
        self.assertEqual(done["room"]["phase"], "done")
        self.assertEqual([e["refs"] for e in done["events"] if e["event_type"] == "undelivered_supplements"], [[note]])

    def test_supplement_during_first_turn_reaches_next_member(self):
        self.api("PATCH", "/discussion", dict(mode="sequential", manual_approval=True, max_rounds=1))
        entered, release = threading.Event(), threading.Event()
        calls = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role in ("idea", "critique"):
                calls.append((actor, prompt, cancel))
                if len(calls) == 1:
                    entered.set()
                    release.wait(4)
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)

        self.service.runner = runner
        self.send("评议开聊流程")
        try:
            self.assertTrue(entered.wait(3))
            supplement = self.send("也检查刷新后的成员配置", mode="soft")["seq"]
        finally:
            release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertEqual([actor for actor, _, _ in calls], ["gemini", "claude"])
        self.assertFalse(calls[0][2].is_set())
        self.assertNotIn("也检查刷新后的成员配置", calls[0][1])
        self.assertIn("也检查刷新后的成员配置", calls[1][1])
        idea, critique, _ = snap["runs"]
        original = next(e["id"] for e in snap["events"] if e["event_type"] == "idea")
        self.assertEqual((idea["supplement_ids"], critique["source_id"], critique["supplement_ids"]), ([], original, [supplement]))
        self.assertEqual(next(e["refs"] for e in snap["events"] if e["event_type"] == "critique"), [original])

    def test_native_modes_inherit_by_agent_and_override_one_seat_at_dispatch(self):
        path = "/participants/gpt/native-permissions"
        second = "/participants/reviewer/native-permissions"
        self.api("POST", "/participants", {"id": "reviewer", "agent_id": "gpt"})
        self.assertEqual(self.api("GET", path)["effective"], {})
        self.api("PATCH", path, dict(scope="project", client="codex", mode="read-only", approval="on-request", reviewer="auto_review"))
        self.api("PATCH", second, dict(scope="seat", client="codex", mode="workspace-write"))
        self.assertEqual(self.api("GET", second)["effective"], dict(mode="workspace-write", approval="on-request", reviewer="auto_review"))
        self.assertEqual(self.api("GET", path)["effective"]["mode"], "read-only")
        observed = []
        def runner(actor, role, prompt, native, cwd, notify, cancel, **kw):
            observed.append(kw["settings"]["native_permissions"])
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)
        self.service.runner = runner
        self.send("@reviewer 核对方案")
        self.wait(lambda s: any(e["event_type"] == "direct" for e in s["events"]))
        self.assertEqual(observed, [dict(mode="workspace-write", approval="on-request", reviewer="auto_review")])
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", second, dict(scope="seat", client="claude", mode="plan"))
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", path, dict(scope="project", client="codex", mode="unknown"))
        self.assertEqual(self.api("PATCH", second, dict(scope="seat", client="codex", mode=None))["effective"],
                         dict(mode="read-only", approval="on-request", reviewer="auto_review"))
        self.assertNotIn("reviewer", self.api("PATCH", path, dict(scope="project", client="codex", reviewer=None))["effective"])
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", "/participants/claude/native-permissions", dict(scope="seat", client="claude", reviewer="user"))

    def test_codex_speed_inherits_across_seats_without_changing_reasoning_or_other_clients(self):
        path = "/participants/gpt/native-permissions"
        self.api("POST", "/participants", {"id": "second", "agent_id": "gpt"})
        other = "/participants/second/native-permissions"
        options = self.api("GET", path)
        self.assertNotIn("service_tier", options["effective"])
        self.assertEqual(set(next(c for c in options["controls"] if c["key"] == "service_tier")["choices"]),
                         {"fast", "standard"})
        self.api("PATCH", path, dict(scope="project", client="codex", service_tier="fast", mode="read-only"))
        self.assertEqual(self.api("GET", other)["effective"]["service_tier"], "fast")
        self.api("PATCH", other, dict(scope="seat", client="codex", service_tier="standard"))
        seen = []
        def runner(*args, settings):
            seen.append(settings["native_permissions"])
            return self.run_turn(*args, settings=settings)
        self.service.runner = runner
        self.send("@second 处理这个问题")
        self.wait(lambda s: any(e["event_type"] == "direct" for e in s["events"]))
        self.assertEqual(seen, [dict(service_tier="standard", mode="read-only")])
        self.api("PATCH", other, dict(scope="seat", client="codex", service_tier=None))
        self.assertEqual(self.api("GET", other)["effective"]["service_tier"], "fast")
        gemini_client = self.api("GET", "/participants/gemini/native-permissions")["client"]
        for seat, client, tier in (("gpt", "codex", "invalid"), ("gpt", "codex", True), ("gemini", gemini_client, "fast")):
            with self.assertRaises(room_app.ApiError):
                self.api("PATCH", f"/participants/{seat}/native-permissions",
                         dict(scope="seat", client=client, service_tier=tier))

    def test_fast_setting_does_not_leak_into_borrowed_runners(self):
        from backend.agents import native_modes
        for actor, client in (("claude", "claude"), ("gpt", "codex")):
            path = f"/participants/{actor}/native-permissions"
            patch = dict(scope="seat", client=client, service_tier="fast")
            self.assertEqual(self.api("PATCH", path, patch)["effective"]["service_tier"], "fast")
            with self.service.tx() as db:
                room = self.service.find(db, self.rid)
                src = dict(kind="api", runner=actor, agent_id=actor, borrow_runner=actor)
                self.assertNotIn("service_tier", native_modes.effective(db, room, actor, src))
                options = native_modes.settings(db, room, actor, src)
                self.assertNotIn("controls", options)
                self.assertNotIn("service_tier", options["seat"])
                with self.assertRaises(room_app.ApiError):
                    native_modes.settings(db, room, actor, src, patch)
            self.assertEqual(self.api("GET", path)["effective"]["service_tier"], "fast")

    def test_antigravity_permission_presets_inherit_without_reinterpreting_legacy_auto(self):
        self.service.workbench.gemini_mode = "account"
        path = "/participants/gemini/native-permissions"
        self.api("POST", "/participants", {"id": "second", "agent_id": "gemini"})
        second = "/participants/second/native-permissions"
        result = self.api("GET", path)
        self.assertEqual(result["client"], "antigravity")
        self.assertEqual([key for key in result["modes"] if key.startswith("preset:")],
                         ["preset:request-review", "preset:default", "preset:auto", "preset:turbo"])
        for mode in ("preset:request-review", "preset:default", "preset:auto", "preset:turbo"):
            self.api("PATCH", path, dict(client="antigravity", scope="project", mode=mode))
            self.assertEqual(self.api("GET", second)["effective"], {"mode": mode})
        self.api("PATCH", second, dict(client="antigravity", scope="seat", mode="auto"))
        self.assertEqual(self.api("GET", second)["effective"], {"mode": "auto"})
        self.assertEqual(self.api("GET", path)["effective"], {"mode": "preset:turbo"})
        self.assertEqual(self.api("PATCH", second, dict(client="antigravity", scope="seat", mode=None))["effective"],
                         {"mode": "preset:turbo"})
        received = []
        def runner(*args, settings):
            received.append((settings["connection_mode"], settings["native_permissions"]))
            return self.run_turn(*args, settings=settings)

        self.service.workbench.catalog["gemini"]["default_model"] = "gemini-2.5-pro"
        self.service.runner = runner
        with patch.object(self.service.workbench, "turn_login", return_value=dict(installed=True, login="configured", cli_status="ready")):
            self.send("@second 核对方案")
            self.wait(lambda s: any(e["event_type"] == "direct" for e in s["events"]))
        self.assertEqual(received, [("account", {"mode": "preset:turbo"})])
        self.assertEqual(self.api("PATCH", path, dict(client="antigravity", scope="project", mode=None))["effective"], {})
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", path, dict(client="antigravity", scope="project", mode="preset:unknown"))
        self.service.workbench.gemini_mode = "gemini_cli"
        result = self.api("GET", path)
        self.assertEqual(result["client"], "gemini")
        self.assertNotIn("preset:turbo", result["modes"])

    def test_project_terminal_seat_override_native_settings_and_dispatch(self):
        project = self.service.snapshot(self.rid)["room"]["project_id"]
        path = f"/api/projects/{project}/agents/gpt"
        self.service.framework.route("PATCH", path, {"permissions": "workspace_terminal"})
        self.assertEqual(self.api("GET", "/participants/gpt")["project_overrides"]["permissions"], "workspace_terminal")
        self.api("PATCH", "/participants/gpt", {"overrides": {"permissions": "read_only", "ask_user": False}})
        with self.service.condition:
            db = self.service.db
            room = self.service.find(db, self.rid)
            seat = self.service.framework.participant(db, room, "gpt")
            self.assertEqual(self.service.framework.effective(db, room, seat, {})[0]["permissions"], "native")
        self.api("PATCH", "/participants/gpt", {"overrides": {"permissions": None}})
        seen = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "backend":
                seen.append((options["settings"].get("permission"), prompt))
                callback("process_started", "")
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.send("写后端")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "backend", "addendum": "采用本地 SQLite"})
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIsNone(seen[0][0])
        for word in ("采用本地 SQLite", "本席位本轮不向用户提问"):
            self.assertIn(word, seen[0][1])
        self.assertNotIn("[[TOOL {JSON}]]", seen[0][1])
        proposal = self.api("GET", "/proposals")["proposals"][0]
        self.assertNotIn("采用本地 SQLite", proposal["summary_text"])
        self.assertEqual(proposal["contract_text"].count("采用本地 SQLite"), 1)
        run = next(r for r in snap["runs"] if r["role"] == "backend")
        times = [run[k] for k in ("dispatched_ms", "invoked_ms", "process_ms", "first_output_ms")]
        self.assertEqual(times, sorted(times))
        self.assertIsNone(run["visible_ms"])
        self.api("POST", f"/runs/{run['id']}/visible", {"visible_ms": times[-1], "clock_error_ms": 1})
        self.assertEqual(self.service.snapshot(self.rid)["runs"][-2]["visible_ms"], times[-1])
        with patch("backend.agents.native_history.client_home", return_value=self.root), patch("backend.framework.subprocess.Popen") as launch:
            result = self.api("POST", "/participants/gpt/native-settings")
            self.assertEqual(result["path"], str(self.root / "config.toml"))
            self.assertEqual(launch.call_args.args[0][-1], result["path"])
            with self.assertRaises(room_app.ApiError):
                self.api("POST", "/participants/gpt/native-settings", {"path": "unrelated"})

    def test_explicit_retry_preserves_source_and_inherits_native_permissions(self):
        granted = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "backend":
                granted.append(options["settings"].get("permission"))
                if len(granted) == 1:
                    raise RuntimeError("local shell unavailable")
                self.assertNotIn("已为本次实现开启原生终端", prompt)
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.send("实现后端")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        paused = self.wait(lambda s: s["room"]["phase"] == "paused")
        failed = paused["runs"][-1]
        self.send("/权限 席位 @gpt 终端")
        current = self.service.snapshot(self.rid)
        self.assertEqual((current["room"]["phase"], current["runs"]), ("paused", paused["runs"]))
        self.api("POST", "/participants/gpt/retry", {"run_id": failed["id"]})
        finished = self.wait(lambda s: s["room"]["phase"] == "done")
        actual = next(r for r in finished["runs"] if r["retry_of"] == failed["id"])
        self.assertEqual(actual["source_id"], failed["source_id"])
        self.assertEqual(granted, [None, None])

    def test_question_resumes_original_writer_and_keeps_partial_changes(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "backend":
                prompts.append(prompt)
                if len(prompts) == 1:
                    (cwd / "result.txt").write_text("partial", "utf8")
                    return "交付格式是什么？\n[[ASK_USER]]", str(uuid.uuid4())
                return "已完成\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.send("请实现")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        snap = self.wait(lambda s: s["runs"][-1]["status"] == "waiting_user")
        q = next(e for e in snap["events"] if e["event_type"] == "agent_question")
        path = f"/participants/gpt/questions/{q['id']}/answer"
        with self.assertRaises(room_app.ApiError):
            self.api("POST", path, {"text": " "})
        response = self.send(f"/回答 #{q['id']} 只需 TXT")
        self.assertEqual(self.api("POST", path, {"text": "只需 TXT"})["seq"], response["seq"])
        finished = self.wait(lambda s: s["room"]["phase"] == "done")
        writer = next(r for r in finished["runs"] if r["id"] == response["run_id"])
        self.assertEqual(writer["source_id"], q["refs"][0])
        self.assertIn(response["seq"], writer["supplement_ids"])
        self.assertIn("交付格式是什么", prompts[1])
        self.assertIn("只需 TXT", prompts[1])

    def test_private_question_is_channel_local_and_stop_invalidates_it(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True))
        self.service.runner = lambda *a, **kw: ("私密决定？\n[[ASK_USER]]", str(uuid.uuid4()))
        self.send("私下", targets=["claude"], visibility="private")
        read = lambda: self.api("GET", "/participants/claude/private")
        self.wait(lambda _: any(e["event_type"] == "agent_question" for e in read()["events"]))
        q = next(e for e in read()["events"] if e["event_type"] == "agent_question")
        self.assertNotIn("私密决定", json.dumps(self.service.snapshot(self.rid), ensure_ascii=False))
        with self.assertRaises(room_app.ApiError):
            self.send(f"/回答 #{q['id']} 私密答案")
        with self.assertRaises(room_app.ApiError):
            self.send(f"/回答 #{q['id']} 私密答案", targets=["gpt"], visibility="private")
        self.send(f"/回答 #{q['id']} 私密答案", targets=["claude"], visibility="private")
        self.wait(lambda s: sum(e["event_type"] == "agent_question" for e in read()["events"]) == 2)
        self.assertNotIn("私密答案", json.dumps(self.service.snapshot(self.rid), ensure_ascii=False))
        q = next(e for e in reversed(read()["events"]) if e["event_type"] == "agent_question")
        self.api("POST", "/participants/claude/stop", {"run_id": q["run_id"]})
        with self.assertRaises(room_app.ApiError):
            self.api("POST", f"/participants/claude/questions/{q['id']}/answer", {"text": "太迟了"})
        self.api("PATCH", "/participants/claude", {"overrides": {"ask_user": False}})
        self.send("@claude 公开")
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "failed")
        self.assertFalse(any(e["event_type"] == "agent_question" for e in self.service.snapshot(self.rid)["events"]))

    def test_private_conversation_does_not_block_same_seats_public_discussion(self):
        self.api("PATCH", "/discussion", dict(mode="parallel", manual_approval=True, max_rounds=1))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "direct":
                entered.set()
                release.wait(6)
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.send("只在私聊中", targets=["gemini"], visibility="private")
        self.assertTrue(entered.wait(3))
        self.send("公开讨论")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertEqual(self.api("GET", "/participants/gemini/private")["runs"][0]["status"], "running")
        self.assertTrue(all("只在私聊中" not in call[2] for call in self.calls))
        release.set()

    def test_soft_supplement_during_scope_review_reaches_first_writer_in_same_contract(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        entered, release = threading.Event(), threading.Event()
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "scope_review":
                self.assertIn("保留 CLI", prompt)
                entered.set()
                release.wait(4)
                return "范围判定\n[[SCOPE:BACKEND]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.send("先设计")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "auto", "addendum": "保留 CLI"})
        self.assertTrue(entered.wait(3))
        self.send("补充恢复历史")
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([role for _, role, *_ in self.calls], ["idea", "critique", "summary", "backend", "review"])
        for _, role, prompt, _ in self.calls:
            self.assertEqual(prompt.count("条件未变可复用本轮已通过的全量测试结果"), int(role in ("backend", "review")))
        frozen, = self.api("GET", "/proposals")["proposals"]
        for note in ("保留 CLI", "补充恢复历史"):
            self.assertIn(note, frozen["contract_text"])
            self.assertIn(note, self.calls[-2][2])

    def test_replacing_running_writer_cancels_old_review_and_preserves_files(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        entered = threading.Event()
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "backend":
                (cwd / "partial.txt").write_text("retain", "utf8")
                entered.set()
                cancel.wait(4)
                return "旧任务\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.send("旧实现")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        self.assertTrue(entered.wait(3))
        replacement = self.send("换成新任务", mode="interrupt")["seq"]
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        old = next(r for r in snap["runs"] if r["role"] == "backend")
        self.assertEqual(old["status"], "interrupted")
        self.assertFalse(any(r["role"] == "review" for r in snap["runs"]))
        self.assertIn(replacement, [r["source_id"] for r in snap["runs"] if r["id"] > old["id"]])
        self.assertEqual((self.service.workspace(self.rid) / "partial.txt").read_text(), "retain")

    def test_queued_parallel_peer_includes_new_input_without_seeing_sibling_answer(self):
        self.api("PATCH", "/discussion", dict(mode="parallel", manual_approval=True, max_rounds=1))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "direct" and actor == "claude":
                entered.set()
                release.wait(4)
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        self.send("@claude 先办定向任务")
        self.assertTrue(entered.wait(3))
        original = self.send("并行评议")["seq"]
        self.wait(lambda s: any(e["actor"] == "gemini" and e["event_type"] == "idea" for e in s["events"]))
        addition = self.send("额外验收项")["seq"]
        release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        peer = next(r for r in snap["runs"] if r["actor"] == "claude" and r["role"] == "idea")
        self.assertEqual((peer["source_id"], peer["supplement_ids"]), (original, [addition]))
        self.assertLess(peer["cutoff"], addition)
        prompt = next(c[2] for c in self.calls if c[:2] == ("claude", "idea"))
        self.assertIn("额外验收项", prompt)
        self.assertNotIn("gemini-evidence", prompt)

    def test_classic_chat_question_and_permission_use_the_original_stage(self):
        self.api("PATCH", "/discussion", {"allow_discussion_questions": True})
        self.api("PATCH", "/participants/gemini", {"overrides": {"ask_user": True}})
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            prompts.append((role, prompt))
            return ("要哪种格式？\n[[ASK_USER]]" if len(prompts) == 1 else "收到"), native or str(uuid.uuid4())
        self.service.runner = runner
        self.service.post(self.rid, {"text": "请起草", "client_id": "classic"})
        snap = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "waiting_user")
        q = next(e for e in snap["events"] if e["event_type"] == "agent_question")
        self.send(f"/回答 #{q['id']} 只需提纲")
        snap = self.wait(lambda s: s["runs"][-1]["status"] == "completed")
        self.assertFalse(snap["room"]["discussion_configured"])
        self.assertEqual([r for r, _ in prompts], ["intake", "intake"])
        self.assertIn("只需提纲", prompts[1][1])

    def test_only_an_explicit_timeout_starts_a_timer(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        with patch("backend.framework.threading.Timer", wraps=threading.Timer) as timers:
            self.send("讨论")
            self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
            self.assertEqual(timers.call_count, 0)

        entered = threading.Event()
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            entered.set()
            cancel.wait(3)
            return "完成\n[[IMPLEMENTED]]", native
        self.service.runner = runner
        self.api("PATCH", "/discussion", {"round_timeout_sec": 1})
        self.api("POST", "/proposals/1/approve", {"scope": "frontend"})
        self.assertTrue(entered.wait(3))
        time.sleep(1.15)
        run = self.service.snapshot(self.rid)["runs"][-1]
        self.assertEqual((run["role"], run["status"]), ("frontend", "running"))
        self.api("POST", "/participants/claude/stop", {"run_id": run["id"]})
        stopped = self.wait(lambda s: s["runs"][-1]["status"] == "interrupted")
        self.api("POST", "/participants/claude/retry", {"run_id": stopped["runs"][-1]["id"],
                                                       "overrides": {"timeout_sec": 1}})
        failed = self.wait(lambda s: s["runs"][-1]["status"] == "failed")
        self.assertIn("超时", failed["runs"][-1]["error"])
        self.api("PATCH", "/discussion", {"round_timeout_sec": None})
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", "/discussion", {"round_timeout_sec": -1})

    def test_legacy_default_timeout_is_migrated_once(self):
        with self.service.tx() as db:
            db.execute("PRAGMA user_version=0")
            db.execute("UPDATE rooms SET discussion=? WHERE id=?", ('{"round_timeout_sec":600}', self.rid))
            for number, status in enumerate(("completed", "running"), 1):
                db.execute("INSERT INTO discussion_rounds(room_id,revision,round_no,cutoff,source_id,config,status) "
                           "VALUES(?,1,?,0,0,?,?)", (self.rid, number, '{"round_timeout_sec":600}', status))
            room_app.framework.migrate(db)
            self.assertIsNone(room_app.framework.config(self.service.find(db, self.rid))["round_timeout_sec"])
            rounds = db.execute("SELECT json_extract(config,'$.round_timeout_sec') FROM discussion_rounds ORDER BY id")
            self.assertEqual([r[0] for r in rounds], [600, None])
            self.service.framework.settings(db, self.service.find(db, self.rid), {"round_timeout_sec": 600})
            room_app.framework.migrate(db)
            self.assertEqual(room_app.framework.config(self.service.find(db, self.rid))["round_timeout_sec"], 600)

    def test_skipping_failed_frontend_hands_same_task_to_saved_replacement(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role != "frontend":
                return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
            self.calls.append((actor, role, prompt, native))
            if actor == "claude":
                (cwd / "partial.txt").write_text("first attempt", "utf8")
                raise RuntimeError("原席位不可用")
            entered.set()
            release.wait(4)
            (cwd / "view.txt").write_text("second attempt", "utf8")
            return "接手完成\n[[IMPLEMENTED]]", native

        self.service.runner = runner
        self.send("实现页面")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", dict(scope="frontend", text="FRONTEND-CONTRACT"))
        snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        failed, contract = snap["runs"][-1], snap["room"]["contract_id"]
        path = "/participants/claude/skip"
        with self.assertRaises(room_app.ApiError):
            self.api("POST", path, {"run_id": failed["id"]})
        self.api("PATCH", "/discussion", {"assignments": {"frontend": "gemini"}})
        saved = self.service.snapshot(self.rid)
        self.assertEqual(len(saved["runs"]), len(snap["runs"]))
        self.assertEqual(saved["room"]["stage_recovery"], {
            "run_id": failed["id"], "seat": "claude", "target": "gemini", "role": "frontend",
        })
        with self.assertRaises(room_app.ApiError):
            self.api("POST", path, {"run_id": failed["id"], "to": "gpt"})
        self.send("接手时核对局部文件")
        self.send("@claude 查询状态")
        self.wait(lambda s: s["runs"][-1]["role"] == "direct" and s["runs"][-1]["status"] == "completed")
        handoff = {"run_id": failed["id"], "to": "gemini"}
        self.api("POST", path, handoff)
        self.assertTrue(entered.wait(4))
        with self.assertRaises(room_app.ApiError):
            self.api("POST", path, handoff)
        release.set()
        end = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(contract, end["room"]["contract_id"])
        self.assertEqual([(r["participant_id"], r["status"]) for r in end["runs"] if r["role"] == "frontend"],
                         [("claude", "failed"), ("gemini", "completed")])
        new = end["runs"][-1]
        self.assertEqual(new["source_id"], contract)
        prompt = self.calls[-1][2]
        self.assertIn("本群的身份是 [gemini]", prompt)
        self.assertIn("FRONTEND-CONTRACT", prompt)
        self.assertIn("接手时核对局部文件", prompt)
        report = next(e["text"] for e in end["events"] if e["kind"] == "progress" and e["run_id"] == new["id"]
                      and "view.txt" in e["text"])
        self.assertIn("partial.txt", report)
        with self.service.tx() as db:
            self.assertEqual(db.execute("SELECT retry_of FROM runs WHERE id=?", (new["id"],)).fetchone()[0], failed["id"])
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/participants/claude/retry", {"run_id": failed["id"]})

    def test_continue_reassigns_only_owner_of_the_current_frozen_step(self):
        step = {"role": "backend", "seat": "claude", "instruction": "API-FIRST"}
        review = {"role": "review", "seat": "gpt", "instruction": "CHECK-API"}
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1, steps=[step, review]))

        def runner(actor, role, *args, **opts):
            if role == "backend" and actor == "claude":
                raise RuntimeError("账号不可用")
            return self.run_turn(actor, role, *args, **opts)

        self.service.runner = runner
        self.send("交接测试")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve")
        self.wait(lambda s: s["room"]["phase"] == "paused")
        self.api("PATCH", "/discussion", {"steps": [dict(step, seat="gemini"), dict(review, seat="claude")]})
        self.send("继续")
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([(r["role"], r["participant_id"], r["stage_no"]) for r in snap["runs"][-2:]],
                         [("backend", "gemini", 0), ("review", "gpt", 1)])
        self.assertIn("API-FIRST", self.calls[-2][2])
        self.assertIn("CHECK-API", self.calls[-1][2])

    def test_auto_scope_dispatches_only_the_reviewers_selected_roles(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1,
                 assignments={"review": "gemini", "frontend": "gpt", "backend": "claude"}))
        scope = "frontend"

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "scope_review":
                self.calls.append((actor, role, prompt, native))
                return "按本次改动判断。\n[[SCOPE:" + scope.upper() + "]]", native
            if role == "frontend":
                self.calls.append((actor, role, prompt, native))
                (cwd / "view.txt").write_text(scope, "utf8")
                return "已改界面\n[[IMPLEMENTED]]", native
            if role == "backend":
                self.calls.append((actor, role, prompt, native))
                (cwd / "result.txt").write_text(scope, "utf8")
                return "已改接口\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        for version, scope in enumerate(("frontend", "backend", "fullstack"), 1):
            with self.subTest(scope=scope):
                self.send(f"需求 {version}")
                self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
                before = len(self.calls)
                edited = f"用户确认的正文 {version}"
                result = self.api("POST", f"/proposals/{version}/approve", {"scope": "auto", "text": edited})
                self.assertEqual(result["phase"], "scope_review")
                snap = self.wait(lambda s: s["room"]["phase"] in ("done", "paused"))
                self.assertEqual(snap["room"]["phase"], "done")
                expected = [("gemini", "scope_review")]
                if scope != "frontend":
                    expected.extend([("claude", "backend"), ("gemini", "review")])
                if scope != "backend":
                    expected.append(("gpt", "frontend"))
                self.assertEqual([(a, r) for a, r, *_ in self.calls[before:]], expected)
                self.assertIn(edited, self.calls[before][2])
                p = self.api("GET", "/proposals")["proposals"][-1]
                self.assertEqual((p["scope"], p["contract_scope"], p["contract_text"]), ("backend", scope, edited))
                receipt = next(e for e in snap["events"] if e["run_id"] == snap["runs"][-len(expected)]["id"]
                               and e["kind"] == "message")
                contract = next(e for e in snap["events"] if e["id"] == p["contract_id"])
                self.assertIn(receipt["id"], contract["refs"])

    def test_custom_steps_skip_opposite_writer_and_paused_answer_gets_execution_receipt(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1, steps=[
            {"role": "backend", "seat": "claude"}, {"role": "review", "seat": "gemini"},
            {"role": "frontend", "seat": "gpt"}
        ]))
        self.send("只改 SVG")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "frontend"})
        snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertEqual([(r["role"], r["participant_id"]) for r in snap["runs"] if r["role"] in ("frontend", "backend", "review")],
                         [("frontend", "gpt")])
        self.send("@gpt 写哪了")
        self.wait(lambda s: s["runs"][-1]["role"] == "direct" and s["runs"][-1]["status"] == "completed")
        prompt = self.calls[-1][2]
        self.assertIn("纯前端", prompt)
        self.assertIn("已暂停", prompt)
        failure = next(e for e in snap["events"] if e["kind"] == "error")
        self.assertIn(f"[#{failure['id']}]", prompt)
        self.assertIn(failure["text"], prompt)
        self.send("继续")
        self.wait(lambda s: s["runs"][-1]["role"] == "frontend" and s["room"]["phase"] == "paused")
        self.service.runner = lambda *a, **kw: ("现有文件已满足定稿。\n[[IMPLEMENTED]]", str(uuid.uuid4()))
        self.send("继续")
        done = self.wait(lambda s: s["runs"][-1]["status"] in ("completed", "failed"))
        self.assertEqual(done["room"]["phase"], "done")
        reply = next(e for e in done["events"] if e["kind"] == "message" and e["run_id"] == done["runs"][-1]["id"])
        self.assertEqual(reply["file_change_count"], 0)
        self.assertIn("0 个文件变更", reply["text"])

    def test_custom_review_with_partial_read_receipts_can_finish(self):
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "backend":
                (cwd / "second.txt").touch()
            if role == "review":
                prompts.append(prompt)
                callback("tool", dict(name="read_file", status="completed", call_id="read-1", paths=["result.txt"]))
                callback("tool", dict(name="read_file", status="failed", call_id="read-2", paths=["second.txt"]))
                return "审查通过\n[[APPROVED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1, steps=[
            {"role":"backend", "seat":"gpt"}, {"role":"review", "seat":"gemini"}]))
        self.send("实现后端")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope":"backend"})
        snap = self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))
        self.assertEqual(snap["room"]["phase"], "done", snap["runs"][-1]["error"])
        prompt, = prompts
        self.assertIn("second.txt", prompt)
        self.assertNotIn("逐一读取", prompt)
        receipts = [e["tool_receipt"] for e in snap["events"] if e["kind"] == "tool" and e["run_id"] == snap["runs"][-1]["id"]]
        self.assertEqual([r["status"] for r in receipts], ["completed", "failed"])

    def test_review_retry_keeps_real_errors_but_retires_file_coverage_requests(self):
        prompts = []
        errors = ["审查读取回执覆盖 0/1 个变更文件，缺少：result.txt", "审查客户端连接中断"]

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role != "review":
                return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
            prompts.append(prompt)
            if len(prompts) <= len(errors):
                raise RuntimeError(errors[len(prompts) - 1])
            return "审查通过\n[[APPROVED]]", native

        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(max_rounds=1, steps=[
            {"role": "backend", "seat": "gpt"}, {"role": "review", "seat": "gemini"}]))
        self.send("实现后端")
        for error in errors:
            failed = self.wait(lambda s: s["room"]["phase"] == "paused")["runs"][-1]
            self.assertIn(error, failed["error"])
            self.api("POST", "/participants/gemini/retry", {"run_id": failed["id"]})
        snap = self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))
        self.assertEqual(snap["room"]["phase"], "done", snap["runs"][-1]["error"])
        self.assertIn(errors[1], prompts[-1])
        for prompt in prompts[1:]:
            self.assertNotIn("读取回执覆盖", prompt)
            self.assertNotIn("补齐缺项", prompt)

    def test_auto_scope_without_recommendation_waits_on_invalid_reply_and_honors_freeze_only(self):
        self.api("PATCH", "/discussion", dict(auto_scope=True, max_rounds=1, execution="worktree",
                 writers=["claude", "gpt"]))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "summary":
                return "共识：只改页面。分歧：无。分工：见配置。待决定：范围。", native
            if role == "scope_review":
                self.assertNotIn("permission", opts["settings"])
                if "EDIT-HOLD" not in prompt:
                    return "还没确定\n[[SCOPE:BACKEND]]\n[[SCOPE:FRONTEND]]", native
                entered.set()
                release.wait(4)
                return "[[SCOPE:FRONTEND]]", native
            if role == "worktree":
                self.assertNotEqual(cwd, self.service.workspace(self.rid))
                self.assertIn("本席位在独立工作树负责：纯前端", prompt)
                (cwd / "ui.txt").write_text("ui", "utf8")
                return "已完成\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        self.send("判定范围")
        snap = self.wait(lambda s: any(r["role"] == "scope_review" and r["status"] == "failed" for r in s["runs"]))
        self.assertEqual(snap["room"]["phase"], "awaiting_approval")
        self.assertIsNone(snap["room"]["contract_id"])
        self.assertIsNone(self.api("GET", "/proposals")["proposals"][0]["scope"])
        self.api("POST", "/proposals/1/approve", dict(scope="auto", text="EDIT-HOLD", start=False))
        self.assertTrue(entered.wait(4))
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "ready")
        self.assertEqual(snap["room"]["scope"], "frontend")
        self.assertFalse(any(r["role"] in ("backend", "review", "frontend", "worktree") for r in snap["runs"]))
        self.api("POST", "/execution/start")
        written = self.wait(lambda s: s["room"]["phase"] == "done")["runs"][len(snap["runs"]):]
        self.assertEqual([(r["participant_id"], r["role"]) for r in written], [("claude", "worktree")])
        self.assertEqual((self.service.workspace(self.rid) / "ui.txt").read_text(), "ui")

    def test_explicit_replacement_supersedes_inflight_scope_review_without_dispatch(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        entered = threading.Event()
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "scope_review":
                entered.set()
                cancel.wait(4)
                return "旧结论\n[[SCOPE:FULLSTACK]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        self.send("第一版")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "auto"})
        self.assertTrue(entered.wait(4))
        self.send("第二版需求", mode="interrupt")
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertIsNone(snap["room"]["contract_id"])
        self.assertEqual([p["status"] for p in self.api("GET", "/proposals")["proposals"]], ["superseded", "pending"])
        old = next(r for r in snap["runs"] if r["role"] == "scope_review")
        self.assertEqual(old["status"], "interrupted")
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/participants/claude/retry", {"run_id": old["id"]})
        self.assertFalse(any(r["role"] in ("backend", "frontend") for r in snap["runs"]))

    def test_scope_review_stop_retry_preserves_edits_and_respects_discussion_only(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        entered, retried, release = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "scope_review":
                self.assertIn("待确认的完整方案正文：\nEDIT-STOP", prompt)
                if entered.is_set():
                    retried.set()
                    release.wait(4)
                else:
                    entered.set()
                    cancel.wait(4)
                return "只改服务端。\n[[SCOPE:BACKEND]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.send("第一版")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", dict(scope="auto", text="EDIT-STOP"))
        self.assertTrue(entered.wait(4))
        self.send("停止")
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertEqual(self.api("GET", "/proposals")["proposals"][0]["approval_text"], "EDIT-STOP")
        self.api("POST", "/participants/claude/retry", {"run_id": snap["runs"][-1]["id"]})
        self.assertTrue(retried.wait(4))
        self.send("只讨论")
        release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "ready")
        self.assertFalse(any(r["role"] in ("backend", "frontend") for r in snap["runs"]))
        self.assertEqual(self.api("GET", "/proposals")["proposals"][0]["contract_text"], "EDIT-STOP")

    def test_fullstack_scope_assigns_one_worktree_per_distinct_layer_owner(self):
        self.api("PATCH", "/discussion", dict(auto_scope=True, max_rounds=1, execution="worktree",
                 writers=["claude", "gpt"], assignments={"backend": "gpt", "frontend": "gemini"}))
        assignments = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "scope_review":
                return "[[SCOPE:FULLSTACK]]", native
            if role == "worktree":
                layer = next(s for s in ("纯前端", "纯后端", "全栈") if "本席位在独立工作树负责：" + s in prompt)
                assignments.append((actor, layer))
                (cwd / (actor + ".txt")).write_text(layer, "utf8")
                return "完成\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.send("分别负责")
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertCountEqual(assignments, [("gpt", "纯后端"), ("gemini", "纯前端")])
        assignments.clear()
        self.api("PATCH", "/discussion", {"assignments": {"frontend": "gpt"}})
        self.send("同一席位负责两侧")
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(assignments, [("gpt", "全栈")])

    def test_parallel_board_versions_revision_and_reassigned_execution(self):
        self.api(
            "PATCH",
            "/discussion",
            {
                "mode": "parallel",
                "manual_approval": True,
                "max_rounds": 2,
                "assignments": {"backend": "claude", "review": "gpt"},
            },
        )
        self.join = threading.Barrier(2)
        self.send("design the backend")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        first = [x for x in self.calls if x[1] == "idea"]
        self.assertEqual(len(first), 2)
        self.assertTrue(all("-evidence" not in x[2] for x in first))
        self.assertTrue(all("独立提出实现方案" in x[2] and "不要调用" not in x[2] for x in first))
        second = [x for x in self.calls if x[1] == "critique"]
        self.assertEqual(len(second), 2)
        for call in second:
            self.assertIn("不复述已达成的共识", call[2])
            self.assertTrue(call[3], "本轮应沿用各自的原生会话")
            for sender in ("gemini", "claude"):
                self.assertEqual(sender + "-evidence" in call[2], sender != call[0])
        self.assertFalse((self.service.workspace(self.rid) / "result.txt").exists())
        self.api("POST", "/proposals/1/reject", {"note": "use sqlite REV203"})
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertTrue(all("REV203" in x[2] for x in self.calls if x[1] == "idea" and x not in first))
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/proposals/1/approve")
        self.api("POST", "/proposals/2/approve", {"text": "user-edited contract"})
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([(a, r) for a, r, *_ in self.calls[-2:]], [("claude", "backend"), ("gpt", "review")])
        self.assertIn("改动位置", self.calls[-2][2])
        self.assertIn("复现条件", self.calls[-1][2])
        self.assertIn("user-edited contract", self.calls[-1][2])

    def test_private_and_direct_do_not_start_discussion(self):
        self.api("PATCH", "/discussion", {"manual_approval": True})
        self.send("PRIVATE_NEVER_PUBLIC", targets=["claude"], visibility="private")
        self.wait(lambda _: len(self.calls) == 1 and not self.service.active)
        self.send("@claude public followup")
        self.wait(lambda _: len(self.calls) == 2 and not self.service.active)
        self.assertIsNone(self.calls[1][3])
        self.assertNotIn("PRIVATE_NEVER_PUBLIC", self.calls[1][2])
        self.assertNotIn("PRIVATE_NEVER_PUBLIC", json.dumps(self.service.snapshot(self.rid)))
        self.assertEqual([r for a, r, *_ in self.calls], ["direct", "direct"])

    def test_directed_writer_can_deliver_existing_code_but_still_needs_its_marker(self):
        self.api("PATCH", "/discussion", {"manual_approval": True, "max_rounds": 1})
        self.send("交付现有实现")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"start": False})
        replies = iter(("可以交付。\n[[IMPLEMENTED]]", "尚未确认。"))
        self.service.runner = lambda *a, **kw: (next(replies), str(uuid.uuid4()))
        def deliver(text):
            seq = self.send(text, targets=["gpt"], visibility="directed", task="write")["seq"]
            return self.wait(lambda s: s["runs"][-1]["source_id"] == seq and s["runs"][-1]["status"] in ("completed", "failed"))
        done = deliver("代码写完了，直接交付吧")
        run = done["runs"][-1]
        self.assertEqual((done["room"]["phase"], run["status"]), ("done", "completed"))
        self.assertIsNone(run["error"])
        reply = next(e for e in done["events"] if e["run_id"] == run["id"] and e["kind"] == "message")
        self.assertEqual(reply["file_change_count"], 0)
        self.assertIn("可以交付。", reply["text"])
        self.assertIn("0 个文件变更", reply["text"])
        with self.service.condition:
            raw = self.service.db.execute("SELECT text FROM events WHERE id=?", (reply["id"],)).fetchone()[0]
            marker = self.service.db.execute("SELECT marker FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        self.assertEqual(raw, "可以交付。")
        self.assertEqual(marker, "[[IMPLEMENTED]]")
        failed = deliver("再核对一次")
        self.assertEqual(failed["runs"][-1]["error"], "缺少 [[IMPLEMENTED]] 完成标记")
        self.assertEqual(failed["room"]["phase"], "paused")

    def test_reordered_speakers_and_editable_stage_sequence(self):
        cfg = {
            "mode": "sequential",
            "order": ["gpt", "gemini"],
            "assignments": {"synthesis": "claude"},
            "max_rounds": 1,
            "manual_approval": True,
            "steps": [
                {"role": "frontend", "seat": "gpt", "instruction": "UI-FIRST"},
                {"role": "backend", "seat": "gemini", "instruction": "API-SECOND"},
                {"role": "review", "seat": "claude", "instruction": "VERIFY-BOTH"},
            ],
        }
        self.api("PATCH", "/discussion", cfg)
        baseline = self.run_turn

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "frontend":
                self.calls.append((actor, role, prompt, native))
                (cwd / "ui.txt").write_text("first", "utf8")
                return "first done\n[[IMPLEMENTED]]", native
            if role == "review":
                callback("read", "ui.txt")
            return baseline(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.send("test order")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertEqual(
            [(a, r) for a, r, *_ in self.calls], [("gpt", "idea"), ("gemini", "critique"), ("claude", "summary")]
        )
        self.assertIn("gpt-evidence", self.calls[1][2])
        self.api("POST", "/proposals/1/approve", {"start": False, "scope": "fullstack"})
        self.assertEqual(self.service.snapshot(self.rid)["room"]["phase"], "ready")
        self.api("POST", "/execution/start")
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(
            [(a, r) for a, r, *_ in self.calls[-3:]],
            [("gpt", "frontend"), ("gemini", "backend"), ("claude", "review")],
        )
        for c, step in zip(self.calls[-3:], cfg["steps"]):
            self.assertIn(step["instruction"], c[2])

    def test_soft_interjection_during_summary_is_attached_once_to_the_proposal(self):
        self.api("PATCH", "/discussion", dict(mode="parallel", manual_approval=True, max_rounds=1))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def gate(actor, role, *args, **opts):
            if role == "summary" and not entered.is_set():
                entered.set()
                release.wait(3)
            return self.run_turn(actor, role, *args, **opts)

        self.service.runner = gate
        self.send("base requirement")
        self.assertTrue(entered.wait(4))
        self.send("LATE REQUIREMENT")
        self.send("background only", mode="note")
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        summaries = [c for c in self.calls if c[1] == "summary"]
        self.assertEqual(len(summaries), 1)
        self.assertNotIn("LATE REQUIREMENT", summaries[0][2])
        self.send("pending note", mode="note")
        self.api("POST", "/proposals/1/approve", {"start": False})
        frozen, = self.api("GET", "/proposals")["proposals"]
        self.assertEqual(frozen["user_addendum"], "LATE REQUIREMENT")
        self.assertEqual(frozen["contract_text"].count("LATE REQUIREMENT"), 1)

    def test_stop_only_one_then_retry_same_prompt_and_skip_failed_member(self):
        self.api("PATCH", "/discussion", dict(mode="parallel", manual_approval=True, max_rounds=1))
        entered = threading.Event()
        attempts = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if actor == "claude" and role == "idea":
                attempts.append(prompt)
                if len(attempts) == 1:
                    entered.set()
                    cancel.wait(5)
                    raise InterruptedError()
                raise ValueError("simulated 429")
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.send("member control")
        self.assertTrue(entered.wait(4))
        self.api("POST", "/participants/claude/stop")
        snap = self.wait(
            lambda s: len(s["runs"]) == 2 and all(r["status"] in ("completed", "interrupted") for r in s["runs"])
        )
        self.assertEqual(next(r["status"] for r in snap["runs"] if r["actor"] == "gemini"), "completed")
        self.api("POST", "/participants/claude/retry")
        self.wait(lambda s: s["runs"][-1]["status"] == "failed")
        self.assertEqual(attempts[0], attempts[1])
        self.api("POST", "/participants/claude/skip")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")

    def test_retry_retains_original_request_and_appends_later_supplement(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        original = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role == "idea":
                original.append(prompt)
                if len(original) == 1:
                    raise RuntimeError("临时断开")
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
        self.service.runner = runner
        anchor = self.send("保留这条评议对象")["seq"]
        failed = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "failed")["runs"][-1]
        self.send("过期的字号要求")
        supplement = self.send("增加字体要求")["seq"]
        self.api("POST", "/participants/gemini/retry", {"run_id": failed["id"]})
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        retry = next(r for r in snap["runs"] if r["retry_of"] == failed["id"])
        self.assertEqual((retry["source_id"], retry["supplement_ids"]), (anchor, [supplement]))
        self.assertNotIn("增加字体要求", original[0])
        self.assertIn("增加字体要求", original[1])
        self.assertIn("保留这条评议对象", original[1])
        self.assertFalse(any("过期的字号要求" in prompt for _, _, prompt, _ in self.calls))

    def test_classic_resume_keeps_only_last_unsent_input_in_context(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def post(text):
            return self.service.legacy_post(self.rid, {"text": text, "client_id": uuid.uuid4().hex})["seq"]

        def runner(actor, role, prompt, native, *args, **kw):
            if role == "intake":
                return "草案\n[[PLAN_READY]]", str(uuid.uuid4())
            if role == "debate":
                started.set()
                release.wait(4)
                return "评议意见", str(uuid.uuid4())
            self.calls.append(prompt)
            if len(self.calls) == 1:
                raise RuntimeError("中断")
            return "收到", str(uuid.uuid4())

        self.service.runner = runner
        post("保留的原始任务")
        self.assertTrue(started.wait(3))
        post("旧的未发补充")
        release.set()
        failed = self.wait(lambda s: s["room"]["phase"] == "paused")["runs"][-1]
        self.assertIn("旧的未发补充", self.calls[0])
        latest = post("最新补充")
        post("继续")
        done = self.wait(lambda s: s["runs"][-1]["status"] == "completed")
        retry = done["runs"][-1]
        self.assertEqual((retry["source_id"], retry["supplement_ids"]), (failed["source_id"], [latest]))
        self.assertIn("保留的原始任务", self.calls[-1])
        self.assertIn("最新补充", self.calls[-1])
        self.assertNotIn("旧的未发补充", self.calls[-1])

    def test_retry_discards_superseded_supplements_from_cached_prompt_and_later_review(self):
        self.use_http()
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.send("按这条需求开发")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        sent = []

        def runner(actor, role, prompt, native, *args, **kw):
            sent.append(prompt)
            if len(sent) == 1:
                started.set()
                release.wait(4)
                return "[[LIST_MESSAGES 1]]", str(uuid.uuid4())
            if len(sent) == 2:
                raise RuntimeError("断开")
            return self.run_turn(actor, role, prompt, native, *args, **kw)

        def attach(name):
            file = self.api("POST", f"/attachments?name={name}.md", name.encode(), content_type="text/markdown")
            return self.send(name, attachment_ids=[file["id"]])["seq"], file["id"]

        self.service.runner = runner
        self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        self.assertTrue(started.wait(3))
        first, stale = attach("outdated-request")
        release.set()
        failed = self.wait(lambda s: s["room"]["phase"] == "paused")["runs"][-1]
        self.assertIn(first, failed["supplement_ids"])
        self.assertIn(stale, sent[1])
        self.send("中间草稿")
        last, fresh = attach("newest-request")
        self.api("POST", "/participants/gpt/retry", {"run_id": failed["id"]})
        finished = self.wait(lambda s: s["room"]["phase"] == "done")
        retry = next(r for r in finished["runs"] if r["retry_of"] == failed["id"])
        self.assertEqual(retry["supplement_ids"], [last])
        self.assertEqual(retry["source_id"], failed["source_id"])
        self.assertIn("newest-request", sent[2])
        self.assertIn(fresh, sent[2])
        for prompt in sent[2:]:
            self.assertNotIn("中间草稿", prompt)
            self.assertNotIn("outdated-request", prompt)
            self.assertNotIn(stale, prompt)
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_hard_interrupt_and_private_history_receipts(self):
        self.api("PATCH", "/discussion", dict(mode="parallel", manual_approval=True, max_rounds=1))
        private = self.send("whisper-only-438", targets=["claude"], visibility="private")["seq"]
        self.wait(lambda _: len(self.calls) == 1 and not self.service.active)
        entered = threading.Barrier(3)
        cancelled = []
        receipts = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "idea" and "RESET-417" not in prompt:
                entered.wait(4)
                cancel.wait(5)
                cancelled.append(actor)
                raise InterruptedError()
            if role == "direct" and "最新" not in prompt and "本次工具回执" not in prompt:
                return f"[[READ_MESSAGE {private} 1]]", native
            if role == "direct":
                receipts.append(prompt)
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.send("slow")
        entered.wait(4)
        self.send("RESET-417", mode="interrupt")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertCountEqual(cancelled, ["claude", "gemini"])
        self.send("@gemini look up old record")
        self.wait(lambda _: len(receipts) == 1)
        self.assertIn('"ok": false', receipts[0])
        self.assertNotIn("whisper-only-438", receipts[0])
        self.assertNotIn("whisper-only-438", json.dumps(self.service.snapshot(self.rid)))
        self.api("POST", f"/events/{private}/publish")
        self.assertIn("whisper-only-438", json.dumps(self.service.snapshot(self.rid)))

    def test_parallel_worktrees_merge_then_conflict_preserves_main(self):
        from backend.projects import worktree_runs

        self.api(
            "PATCH",
            "/discussion",
            dict(
                mode="parallel", manual_approval=True, max_rounds=1, execution="worktree", writers=["claude", "gpt"]
            ),
        )
        work = self.service.workspace(self.rid)
        dirs = []
        clash = False

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "worktree":
                dirs.append(cwd)
                (cwd / ("same.txt" if clash else actor + ".txt")).write_text(actor, "utf8")
                return "written\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        for n in (1, 2):
            self.send("independent changes " + str(n))
            self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
            head = worktree_runs.head(work)
            self.api("POST", f"/proposals/{n}/approve")
            if n == 1:
                self.wait(lambda s: s["room"]["phase"] == "done")
                self.assertNotEqual(dirs[0], dirs[1])
                self.assertNotIn(work, dirs)
                self.assertEqual((work / "claude.txt").read_text(), "claude")
                self.assertEqual((work / "gpt.txt").read_text(), "gpt")
                clash = True
            else:
                failed = self.wait(lambda s: s["room"]["phase"] == "merge_conflict")
                notice = next(e["text"] for e in failed["events"] if e["event_type"] == "merge_conflict")
                for token in ("@claude", "@gpt", "same.txt", "双方新增", "暂存目录"):
                    self.assertIn(token, notice)
                self.assertEqual(notice.count("重试合并"), 1)
                self.assertEqual(worktree_runs.head(work), head)
                self.assertFalse((work / "same.txt").exists())

    def test_worktrees_with_zero_changes_finish_alone_and_alongside_a_changed_writer(self):
        from backend.projects import worktree_runs
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1, execution="worktree", writers=["claude", "gpt"]))
        work = self.service.workspace(self.rid)
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "worktree":
                if change_gpt and actor == "gpt":
                    (cwd / "result.txt").write_text("ready", encoding="utf8")
                return "交付。\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        for version, change_gpt in enumerate((False, True), 1):
            before = worktree_runs.head(work)
            self.send(f"交付 {version}")
            self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
            self.api("POST", f"/proposals/{version}/approve")
            snap = self.wait(lambda s: s["room"]["phase"] in ("done", "paused", "merge_conflict"))
            self.assertEqual(snap["room"]["phase"], "done")
            reports = [e for e in snap["events"] if e["event_type"] == "worktree"][-2:]
            self.assertEqual({e["actor"]: e["file_change_count"] for e in reports}, {"gpt": int(change_gpt), "claude": 0})
            self.assertEqual(worktree_runs.head(work), before)
        self.assertEqual((work / "result.txt").read_text(encoding="utf8"), "ready")

    def test_replacing_a_seat_switches_native_client_and_recovers_original(self):
        self.api("PATCH", "/discussion", {"manual_approval": True})

        def sent(count):
            return self.wait(lambda s: len(s["runs"]) == count and s["runs"][-1]["status"] == "completed")

        self.send("@claude first")
        sent(1)
        saved = self.api("GET", "/participants/claude/sessions")["sessions"][0]["native"]
        self.api("PATCH", "/participants/claude", {"agent_id": "gpt"})
        self.send("@claude second")
        sent(2)
        self.assertEqual((self.calls[-1][0], self.calls[-1][3]), ("gpt", None))
        self.api("PATCH", "/participants/claude", {"agent_id": "claude"})
        self.send("@claude third")
        sent(3)
        self.assertEqual((self.calls[-1][0], self.calls[-1][3]), ("claude", saved))
        self.api("POST", "/sessions", {"targets": ["claude", "gemini"], "name": "alternate", "action": "new"})
        self.assertTrue(
            all(
                any(r["name"] == "alternate" and r["active"] for r in g["sessions"])
                for g in self.api("GET", "/sessions", {"targets": ["claude", "gemini"]}).values()
            )
        )

    def test_unknown_inflight_run_is_not_replayed_after_restart(self):
        import sqlite3
        from contextlib import closing

        clone = self.root / "recovery"
        clone.mkdir()
        self.api("PATCH", "/discussion", dict(manual_approval=True))
        self.send("@gpt once")
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        with self.service.condition, closing(sqlite3.connect(clone / "rooms.sqlite")) as db:
            self.service.db.backup(db)
            db.execute("UPDATE runs SET status='running'")
            db.commit()
        calls = []
        with closing(room_app.RoomService(clone, runner=lambda *args, **kwargs: calls.append(args), native_store=False)) as recovered:
            self.assertEqual(recovered.snapshot(self.rid)["runs"][0]["status"], "needs_review")
            self.assertEqual(calls, [])

    def test_soft_input_during_last_review_is_offered_at_delivery(self):
        self.api(
            "PATCH",
            "/discussion",
            dict(mode="parallel", manual_approval=True, max_rounds=1, assignments={"review": "gemini"}),
        )
        entered, release = threading.Event(), threading.Event()

        def reviewer(actor, role, *args, **opts):
            if role == "review":
                entered.set()
                release.wait(4)
            return self.run_turn(actor, role, *args, **opts)

        self.service.runner = reviewer
        self.send("initial task")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve")
        self.assertTrue(entered.wait(4))
        note = self.send("CHANGE_AFTER_REVIEW_STARTED")["seq"]
        release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertFalse(snap["runs"][-1]["review_action_required"])
        self.assertEqual([m["id"] for m in self.api("GET", "/stage-actions")["pending_supplements"]], [note])
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/participants/gemini/retry")
