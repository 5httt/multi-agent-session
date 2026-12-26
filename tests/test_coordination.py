import unittest

from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture


class CoordinationTests(FrameworkFixture, unittest.TestCase):
    def test_cancelling_queued_peer_releases_waiter(self):
        from backend import coordination
        with self.service.tx() as db:
            seq = coordination.request(db, self.service.find(db, self.rid), "gpt", "claude", "进度", wait=True)
            task = db.execute("SELECT r.* FROM runs r JOIN peer_requests p ON p.run_id=r.id WHERE p.id=?",
                              (seq,)).fetchone()
            self.service.framework.cancel(db, dict(task))
            self.assertEqual(db.execute("SELECT status FROM peer_requests WHERE id=?", (seq,)).fetchone()[0],
                             "cancelled")

    def change(self, action, **data):
        return self.api("POST", "/coordination", dict(action=action, **data))

    def test_dependencies_scope_and_ready_event(self):
        self.assertFalse(self.api("GET", "/coordination")["enabled"])
        first = self.change("create_task", owner="gpt", title="代码")["tasks"][0]["id"]
        tasks = self.change("create_task", title="验证", dependencies=[first])["tasks"]
        second = next(t for t in tasks if t["id"] != first)
        self.assertEqual(second["status"], "blocked")
        with self.assertRaises(ApiError):
            self.change("update_task", id=second["id"], status="completed")
        for invalid in ([True], [first, first], [9999]):
            with self.assertRaises(ApiError):
                self.change("create_task", title="循环", dependencies=invalid)
        with self.assertRaises(ApiError):
            self.change("settings", coordinator="missing", enabled=True)
        for _ in range(2):
            result = self.change("update_task", id=first, status="completed", summary="ok", artifacts=["src/app.py"])
        self.assertEqual(next(t for t in result["tasks"] if t["id"] != first)["status"], "pending")
        self.assertEqual(len([e for e in self.api("GET", "/view")["events"] if e["event_type"] == "task_ready"]), 1)
        other = self.service.create()["id"]
        with self.assertRaises(ApiError):
            self.service.framework.route("POST", f"/api/chats/{other}/coordination",
                                         dict(action="update_task", id=first, status="pending"))

    def test_public_question_replies_in_turn_once_without_rescheduling_the_group(self):
        self.change("settings", enabled=True, coordinator="gpt")
        def ask(actor, role, prompt, native, *args, **kwargs):
            self.calls.append((actor, prompt))
            if actor == "claude":
                return "单测覆盖 8 个用例", "peer"
            if len(self.calls) == 1:
                return '[[COORDINATE {"action":"ask_agent","target":"claude","text":"覆盖几个用例","wait":true}]]', "main"
            return "已核实", native
        self.service.runner = ask
        self.send("找人确认", targets=["gpt"])
        self.wait(lambda snap: len(self.calls) >= 3 and snap["runs"][-1]["status"] == "completed")
        self.assertEqual([a for a, _ in self.calls], ["gpt","claude","gpt"])
        self.assertIn("仅受阻时用 wait=true", self.calls[0][1])
        self.assertIn("正文将自动回传", self.calls[1][1])
        self.assertNotIn("wait=true", self.calls[1][1])
        self.assertIn("单测覆盖 8 个用例", self.calls[2][1])
        self.assertEqual(self.api("GET", "/coordination")["requests"][0]["status"], "answered")

    def test_no_implicit_mentions_or_private_sharing(self):
        self.change("settings", enabled=True, coordinator="")
        def respond(actor, role, prompt, native, *args, **kwargs):
            self.calls.append(prompt)
            if len(self.calls) == 1:
                return '[[COORDINATE {"action":"ask_agent","target":"claude","text":"secret"}]]', "main"
            return "普通文本 @claude", native
        self.service.runner = respond
        self.send("private", targets=["gpt"], visibility="private")
        self.wait(lambda _: self.api("GET", "/participants/gpt/private")["runs"][-1]["status"] == "completed")
        self.assertNotIn("COORDINATE", self.calls[0])
        self.assertFalse(self.api("GET", "/coordination")["requests"])
        self.assertFalse(any("secret" in e["text"] for e in self.api("GET", "/view")["events"]))

    def test_trigger_actions_use_room_seats(self):
        from backend.coordination import trigger_action
        event = dict(id=3, type="external", text="打包成功")
        with self.service.tx() as db:
            for action in ("create_task", "invoke_agent"):
                trigger_action(self.service, db, self.rid, dict(type=action,target="gpt",prompt="核对构建"), event)
            with self.assertRaises(ApiError):
                trigger_action(self.service, db, self.rid, dict(type="retry"), event)
        self.wait(lambda snap: self.calls and snap["runs"][-1]["status"] == "completed")
        self.assertIn("打包成功", self.calls[0][2])
        self.assertEqual(self.api("GET", "/coordination")["tasks"][0]["owner"], "gpt")
