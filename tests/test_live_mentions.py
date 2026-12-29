"""A busy seat receives ordinary @mentions through its active native turn."""

import json
import sqlite3
import threading
import unittest
from contextlib import closing

from backend import room_app
from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


class LiveMentionTests(FrameworkFixture, unittest.TestCase):
    def start_busy(self, *, workflow=False):
        self.ready, self.finish = threading.Event(), threading.Event()
        self.addCleanup(self.finish.set)

        def runner(actor, role, prompt, native, cwd, notify, cancel, **kwargs):
            if not self.ready.is_set():
                with notify.steering() as window:
                    self.window = window
                    self.ready.set()
                    self.finish.wait(6)
            if role in ("single", "review"):
                self.calls.append((actor, role, prompt, native))
                vote = dict(outcome="completed") if role == "single" else dict(outcome="approved", completion=review_details())
                return "原任务交付\n[[WORKFLOW_RESULT " + json.dumps(vote) + "]]", native or "worker"
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kwargs)

        self.service.runner = runner
        if workflow:
            revision = self.api("GET", "/workflow")["revision"]
            self.api("PUT", "/workflow", dict(graph=graph(), revision=revision))
            self.api("POST", "/workflow/runs", dict(request_id="busy"))
        else:
            self.send("开始工作", targets=["gpt"])
        self.assertTrue(self.ready.wait(3))
        return self.service.snapshot(self.rid)["runs"][0]["id"]

    def events(self, kind):
        return [e for e in self.service.snapshot(self.rid)["events"] if e["event_type"] == kind]

    def test_message_before_hook_opens_reaches_the_same_active_turn(self):
        started, open_hook = threading.Event(), threading.Event()
        self.addCleanup(open_hook.set)
        received = []

        def runner(actor, role, prompt, native, cwd, notify, cancel, **kwargs):
            started.set()
            open_hook.wait(5)
            with notify.steering() as window:
                received.append(window.take())
                if received[-1]:
                    window.settle("accepted")
                received.append(window.take())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kwargs)

        self.service.runner = runner
        self.send("启动中", targets=["gpt"])
        self.assertTrue(started.wait(3))
        seq = self.send("@gpt 顺便核对字段")["seq"]
        open_hook.set()
        snap = self.wait(lambda s: all(r["status"] == "completed" for r in s["runs"]))
        self.assertEqual(len(snap["runs"]), 1)
        self.assertIn("顺便核对字段", received[0] or "")
        self.assertIsNone(received[1])
        self.assertEqual([e["refs"] for e in self.events("mention_accepted")], [[seq]])

    def test_client_without_hook_runs_a_single_followup_on_the_same_seat(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def runner(*args, **kwargs):
            started.set()
            release.wait(5)
            return self.run_turn(*args, **kwargs)

        self.service.runner = runner
        self.send("原始任务", targets=["gpt"])
        self.assertTrue(started.wait(3))
        seq = self.send("@gpt 核对日志")["seq"]
        release.set()
        snap = self.wait(lambda s: len(s["runs"]) >= 2 and all(r["status"] == "completed" for r in s["runs"]))
        first, followup = snap["runs"]
        self.assertEqual((followup["role"], followup["actor"], followup["source_id"]), ("direct", "gpt", seq))
        self.assertEqual(followup["chat_id"], first["chat_id"])
        self.assertNotIn("核对日志", self.calls[0][2])
        self.assertEqual(self.calls[1][2].count("核对日志"), 1)
        self.assertFalse(self.events("mention_accepted"))

    def test_restart_requeues_only_messages_not_taken_by_the_native_reader(self):
        self.start_busy()
        offered = self.send("@gpt 已送出但没有回执")["seq"]
        self.assertIn("没有回执", self.window.take() or "")
        pending = self.send("@gpt 还在等原生客户端")["seq"]
        clone = self.root / "recovery"
        clone.mkdir()
        with self.service.condition, closing(sqlite3.connect(clone / "rooms.sqlite")) as db:
            self.service.db.backup(db)
        self.finish.set()
        with closing(room_app.RoomService(clone, runner=self.run_turn, native_store=False)) as recovered:
            runs = recovered.snapshot(self.rid)["runs"]
            self.assertEqual([r["source_id"] for r in runs if r["source_id"] in (offered, pending)], [pending])

    def test_shutdown_preserves_a_mention_that_has_not_been_sent(self):
        job = self.start_busy()
        seq = self.send("@gpt 关机前排队")["seq"]
        # Signal shutdown as RoomService.close does, keeping the DB open for inspection.
        with self.service.condition:
            self.service.stop.set()
            self.service.active[job].set()
            self.service.condition.notify_all()
        self.finish.set()
        snap = self.wait(lambda s: s["runs"][0]["status"] == "interrupted")
        self.assertEqual([(r["source_id"], r["status"]) for r in snap["runs"][1:]], [(seq, "queued")])

    def test_explicit_stop_does_not_restart_a_seat_for_a_pending_mention(self):
        job = self.start_busy()
        self.send("@gpt 改一下标题")
        self.api("POST", "/participants/gpt/stop", {"run_id": job})
        self.finish.set()
        snap = self.wait(lambda s: s["runs"][0]["status"] == "interrupted")
        self.assertEqual(len(snap["runs"]), 1)
        self.assertFalse(self.events("mention_accepted"))

    def test_seat_panel_ignores_quoted_messages_directed_to_another_seat(self):
        self.start_busy()
        ref = self.send("@gemini 给另一个席位的提示")["seq"]
        self.api("POST", "/participants/gpt/command",
                 dict(text="说说当前进度", refs=[ref], client_request_id="from-panel", task="direct"))
        text = self.window.take() or ""
        self.assertIn("说说当前进度", text)
        self.assertNotIn("另一个席位的提示", text)
        self.window.settle("accepted")

    def test_one_off_settings_do_not_change_an_inflight_request(self):
        self.start_busy()
        seq = self.send("@gpt 单独回答", overrides={"effort": "high"})["seq"]
        self.assertIsNone(self.window.take())
        self.assertFalse(self.events("mention_pending"))
        with self.service.condition:
            row = self.service.db.execute("SELECT params FROM runs WHERE source_id=?", (seq,)).fetchone()
            self.assertEqual(json.loads(row["params"])["effort"], "high")

    def test_revoking_file_access_before_hook_reads_only_delivers_text(self):
        self.use_http()
        file = self.api("POST", "/attachments?name=outline.md", b"hidden content", content_type="text/markdown")
        project = self.service.snapshot(self.rid)["room"]["project_id"]
        self.start_busy()
        seq = self.send("@gpt 补充说明", attachment_ids=[file["id"]])["seq"]
        self.api("PATCH", f"/api/projects/{project}/file-library/access", dict(mode="selected", seats=[]))
        text = self.window.take() or ""
        self.assertIn("补充说明", text)
        self.assertIn("无权读取", text)
        for hidden in (file["id"], "outline.md", "hidden content"):
            self.assertNotIn(hidden, text)
        self.window.settle("accepted")
        self.assertEqual([e["refs"] for e in self.events("mention_accepted")], [[seq]])
        self.assertEqual(self.service.snapshot(self.rid)["attachment_deliveries"][0]["status"], "restricted")

    def test_typed_mention_reaches_busy_writer_once_and_does_not_change_the_vote(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gemini"))
        job = self.start_busy(workflow=True)
        packet = dict(text="@gpt 目前改到哪里了", client_request_id="same-message")
        seq = self.api("POST", "/messages", packet)["seq"]
        self.assertEqual(self.api("POST", "/messages", packet)["seq"], seq)
        self.assertEqual(self.events("user_command")[-1]["target_agents"], ["gpt"])
        self.assertEqual([e["refs"] for e in self.events("mention_pending")], [[seq]])
        text = self.window.take() or ""
        self.assertIn("目前改到哪里了", text)
        self.assertNotIn("你是本群对接人", text)
        self.assertNotIn("start_workflow", text)
        self.window.settle("accepted", "正在检查入口")
        self.assertIsNone(self.window.take())
        accepted, = self.events("mention_accepted")
        self.assertEqual((accepted["actor"], accepted["target_agents"], accepted["refs"], accepted["run_id"],
                          accepted["visibility"]), ("gpt", ["gpt"], [seq], job, "directed"))
        reply, = self.events("mention_reply")
        self.assertEqual((reply["refs"], reply["text"]), ([seq], "正在检查入口"))
        self.assertEqual([r["status"] for r in self.service.snapshot(self.rid)["runs"]], ["running"])
        self.assertFalse(self.events("liaison_accepted"))
        self.finish.set()
        self.wait(lambda _: self.api("GET", "/workflow/runs")["runs"][0]["status"] == "completed")
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])
        self.assertIn("原任务交付", self.calls[-1][2])
        self.assertNotIn("正在检查入口", self.calls[-1][2])

    def test_public_mention_carries_reference_and_attachment_id_only(self):
        self.use_http()
        ref = self.send("原始规格蓝色", mode="note")["seq"]
        file = self.api("POST", "/attachments?name=spec.md", b"raw fixture bytes", content_type="text/markdown")
        self.start_busy()
        seq = self.send("请看这一版", targets=["gpt"], visibility="public",
                        refs=[ref], attachment_ids=[file["id"]])["seq"]
        text = self.window.take() or ""
        self.assertIn("请看这一版", text)
        self.assertIn("原始规格蓝色", text)
        self.assertIn(file["id"], text)
        self.assertNotIn("raw fixture bytes", text)
        self.window.settle("accepted")
        self.assertEqual([e["refs"] for e in self.events("mention_accepted")], [[seq]])

    def test_one_message_can_reach_a_busy_and_an_idle_seat_exactly_once_each(self):
        self.start_busy()
        seq = self.send("@gpt @gemini 各自报告进度")["seq"]
        self.assertIn("各自报告进度", self.window.take() or "")
        self.window.settle("accepted")
        self.assertIsNone(self.window.take())
        self.finish.set()
        snap = self.wait(lambda s: all(r["status"] == "completed" for r in s["runs"]))
        self.assertEqual([r["actor"] for r in snap["runs"] if r["source_id"] == seq], ["gemini"])
        self.assertEqual([(e["actor"], e["refs"]) for e in self.events("mention_accepted")], [("gpt", [seq])])

    def test_mention_of_contact_seat_cannot_use_contact_dispatch(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.start_busy()
        seq = self.send("@gpt 只问当前状态")["seq"]
        text = self.window.take() or ""
        self.assertIn("只问当前状态", text)
        self.assertNotIn("你是本群对接人", text)
        request = dict(action="send_message", target="gemini", text="越权留言", question_id=seq)
        self.window.settle("accepted", "[[COORDINATE " + json.dumps(request) + "]]")
        self.assertFalse(self.events("liaison_dispatch"))
        self.assertFalse(self.events("agent_request"))

    def test_resume_keeps_intervening_notes_without_replaying_a_live_command(self):
        self.start_busy()
        self.send("中间的旁白", mode="note")
        seq = self.send("@gpt 仅执行一次的标记")["seq"]
        self.assertIn("仅执行一次的标记", self.window.take() or "")
        self.window.settle("accepted")
        self.finish.set()
        self.wait(lambda s: s["runs"][0]["status"] == "completed")
        self.send("@gpt 新的问题")
        self.wait(lambda s: len(s["runs"]) == 2 and s["runs"][-1]["status"] == "completed")
        self.assertTrue(self.calls[1][3])
        self.assertIn("中间的旁白", self.calls[1][2])
        self.assertNotIn("仅执行一次的标记", self.calls[1][2])
        self.send("@gpt 解释之前的请求", refs=[seq])
        self.wait(lambda s: len(s["runs"]) == 3 and s["runs"][-1]["status"] == "completed")
        self.assertIn("仅执行一次的标记", self.calls[2][2])

    def test_rejection_queues_a_single_direct_turn_without_liaison_tools(self):
        self.start_busy()
        seq = self.send("帮忙核对标题", targets=["gpt"])["seq"]
        self.assertIn("帮忙核对标题", self.window.take() or "")
        self.window.settle("rejected")
        self.finish.set()
        snap = self.wait(lambda s: all(r["status"] == "completed" for r in s["runs"]))
        first, retry = snap["runs"]
        self.assertEqual((retry["role"], retry["source_id"], retry["actor"]), ("direct", seq, "gpt"))
        self.assertEqual(retry["chat_id"], first["chat_id"])
        self.assertEqual(self.calls[-1][2].count("帮忙核对标题"), 1)
        self.assertNotIn("你是本群对接人", self.calls[-1][2])
        self.assertFalse(self.events("mention_accepted"))

    def test_unconfirmed_steer_is_not_replayed(self):
        self.start_busy()
        seq = self.send("@gpt 注意空输入")["seq"]
        self.assertIn("注意空输入", self.window.take() or "")
        self.finish.set()  # The native reader closes before receiving an acknowledgement.
        snap = self.wait(lambda s: s["runs"][0]["status"] == "completed")
        self.assertEqual(len(snap["runs"]), 1)
        self.assertEqual([e["refs"] for e in self.events("mention_uncertain")], [[seq]])
        self.assertFalse(self.events("mention_accepted"))

    def test_private_message_never_enters_a_group_turn(self):
        self.start_busy()
        self.send("单独说的话", targets=["gpt"], visibility="private")
        self.assertIsNone(self.window.take())
        self.assertFalse(self.events("mention_pending"))
        self.finish.set()
        snap = self.wait(lambda s: s["runs"][0]["status"] == "completed" and
                         self.api("GET", "/participants/gpt/private")["runs"][-1]["status"] == "completed")
        self.assertEqual([r["visibility"] for r in snap["runs"]], ["directed"])
        self.assertNotIn("单独说的话", self.calls[0][2])
