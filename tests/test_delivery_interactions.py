"""Cross-channel delivery checks against an isolated workbench and simulated clients."""

import json
import threading
import unittest
import uuid
from urllib.error import HTTPError

from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


class DeliveryFixture(FrameworkFixture):
    def setUp(self):
        super().setUp()
        self.use_http()

    def upload(self, name):
        return self.api("POST", "/attachments?name=" + name, b"private bytes", content_type="text/markdown")["id"]

    def canvas_turn(self, actor, role, prompt, native, *args, **kwargs):
        if role == "direct":
            return super().run_turn(actor, role, prompt, native, *args, **kwargs)
        self.calls.append((actor, role, prompt, native))
        result = {"single": dict(outcome="completed"),
                  "review": dict(outcome="approved", completion=review_details())}[role]
        return "本轮交付\n[[WORKFLOW_RESULT " + json.dumps(result) + "]]", native or str(uuid.uuid4())


class GroupContinuationTests(DeliveryFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=False, execution="serial"))

    def choices(self):
        return {a["target"]: a["token"] for a in self.api("GET", "/stage-actions")["continuations"]}

    def test_group_insertion_reaches_live_writer_once(self):
        opened, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        inserts = []

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "backend":
                with notify.steering() as window:
                    opened.set()
                    release.wait(5)
                    inserts.append(window.take())
                    if inserts[-1]:
                        window.settle("accepted")
                    inserts.append(window.take())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)

        self.service.runner = worker
        self.send("开发接口")
        self.assertTrue(opened.wait(4))
        try:
            msg = dict(text="增加分页", client_request_id="insert")
            note = self.api("POST", "/messages", msg)["seq"]
            self.assertEqual(self.api("POST", "/messages", msg)["seq"], note)
        finally:
            release.set()
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(inserts, ["增加分页", None])
        writer, = [r for r in done["runs"] if r["role"] == "backend"]
        self.assertIn(note, writer["supplement_ids"])
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def pause_at(self, stage):
        opened = threading.Event()
        def worker(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == stage:
                opened.set()
                cancel.wait(6)
                raise InterruptedError("已暂停")
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)
        self.service.runner = worker
        self.send("开发接口")
        self.assertTrue(opened.wait(4))
        self.api("POST", "/pause", {})
        paused = self.wait(lambda s: s["runs"][-1]["status"] == "interrupted")
        self.service.runner = self.run_turn
        return paused

    def test_withdraw_before_and_after_native_take(self):
        opened, take, taken, finish = (threading.Event() for _ in range(4))
        self.addCleanup(finish.set)
        self.addCleanup(take.set)
        inserts = []

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "backend":
                with notify.steering() as window:
                    opened.set()
                    take.wait(5)
                    inserts.append(window.take())
                    taken.set()
                    finish.wait(5)
                    window.settle("accepted")
                    inserts.append(window.take())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)

        self.service.runner = worker
        self.send("开发一个新接口")
        self.assertTrue(opened.wait(4))
        first = self.send("错误的补充")["seq"]
        self.api("POST", f"/events/{first}/withdraw", {})
        second = self.send("新的补充")["seq"]
        take.set()
        self.assertTrue(taken.wait(4))
        with self.assertRaises(HTTPError) as conflict:
            self.api("POST", f"/events/{second}/withdraw", {})
        self.assertEqual(conflict.exception.code, 409)
        finish.set()
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(inserts, ["新的补充", None])
        self.assertFalse(any("错误的补充" in call[2] for call in self.calls))

    def test_paused_basic_writer_can_explicitly_start_the_saved_graph(self):
        self.pause_at("backend")
        value = graph()
        self.api("PUT", "/workflow", dict(graph=value, revision=0))
        choices = self.choices()
        self.assertEqual(next(iter(choices)), "resume")
        self.assertIn("canvas", choices)
        value["nodes"][1]["agents"] = ["gemini"]
        self.api("PUT", "/workflow", dict(graph=value, revision=1))
        with self.assertRaises(HTTPError) as stale:
            self.send("发往旧画布", continuation=choices["canvas"])
        self.assertEqual(stale.exception.code, 409)
        self.service.runner = self.canvas_turn
        sent = self.send("从最新画布开始", continuation=self.choices()["canvas"])
        self.wait(lambda s: s["room"]["phase"] == "done")
        flow = self.api("GET", "/workflow/runs/" + str(sent["workflow_run_id"]))
        self.assertEqual(flow["revision"], 2)
        self.assertEqual([c[:2] for c in self.calls[-2:]], [("gemini", "single"), ("claude", "review")])

    def test_cancel_before_first_dispatch_does_not_reactivate_earlier_basic_writer(self):
        self.pause_at("backend")
        value = dict(nodes=[dict(id="start", kind="start"), dict(id="gate", module="approval"), dict(id="end", kind="end")],
                     edges=[dict(id="a", source="start", outcome="next", target="gate"),
                            dict(id="b", source="gate", outcome="approved", target="end"),
                            dict(id="c", source="gate", outcome="rejected", target="end")])
        self.api("PUT", "/workflow", dict(graph=value, revision=0))
        wid = self.send("从画布开始", continuation=self.choices()["canvas"])["workflow_run_id"]
        entry = self.api("GET", "/stage-actions")["current_entry_id"]
        self.api("POST", f"/workflow/runs/{wid}/actions", dict(action="cancel", request_id="cancel", entry_id=entry))
        options = self.api("GET", "/stage-actions")
        self.assertEqual(options.get("start_workflow_revision"), 1)
        new = self.send("提交下一项需求")
        self.assertNotEqual(new["workflow_run_id"], wid)
        self.assertEqual(self.api("GET", "/stage-actions")["wait_reason"]["code"], "human_confirmation")

    def test_paused_group_sends_new_text_attachment_and_resumes_without_magic_words(self):
        paused = self.pause_at("backend")
        old = self.upload("old.md")
        self.send("旧的没发出去", attachment_ids=[old])
        new = self.upload("new.md")
        token = self.choices()["resume"]
        args = dict(text="增加分页", continuation=token, client_request_id="insert", attachment_ids=[new])
        sent = self.api("POST", "/messages", args)
        self.assertTrue(sent["resumed"])
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(self.api("POST", "/messages", args)["seq"], sent["seq"])
        writer, review = done["runs"][-2:]
        self.assertEqual((writer["role"], writer["retry_of"], review["role"]), ("backend", paused["runs"][-1]["id"], "review"))
        self.assertEqual(writer["supplement_ids"], [sent["seq"]])
        self.assertIn("增加分页", self.calls[-2][2])
        self.assertIn(new, self.calls[-2][2])
        self.assertNotIn(old, self.calls[-2][2])
        self.assertNotIn("旧的没发出去", self.calls[-2][2])
        self.assertEqual(done["room"]["contract_id"], paused["room"]["contract_id"])
        with self.assertRaises(HTTPError) as exc:
            self.send("错误停点", continuation=token)
        self.assertEqual(exc.exception.code, 409)

    def test_skip_review_delivery_then_pick_last_writer_without_rediscussion(self):
        paused = self.pause_at("review")
        advance = next(a for a in self.api("GET", "/stage-actions")["actions"] if a["target"] == "delivery")
        self.api("POST", "/advance", advance)
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        actions = self.choices()
        self.assertEqual(list(actions)[:2], ["resume", "write"])
        self.send("继续代码写入", continuation=actions["write"])
        result = self.wait(lambda s: len(s["runs"]) > len(done["runs"]) and s["room"]["phase"] == "done")
        self.assertEqual([r["role"] for r in result["runs"][len(done["runs"]):]], ["backend", "review"])
        self.assertEqual(result["room"]["contract_id"], paused["room"]["contract_id"])
        self.assertEqual(self.calls[-2][2].count("继续代码写入"), 1)
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])
        self.send("再验收一次", continuation=self.choices()["resume"])
        verified = self.wait(lambda s: len(s["runs"]) > len(result["runs"]) and s["room"]["phase"] == "done")
        self.assertEqual([r["role"] for r in verified["runs"][len(result["runs"]):]], ["review"])

    def test_discussion_pause_keeps_current_round(self):
        paused = self.pause_at("summary")
        self.send("补充一项要求", continuation=self.choices()["resume"])
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        fresh = done["runs"][len(paused["runs"]):]
        self.assertEqual([r["role"] for r in fresh], ["summary", "backend", "review"])
        self.assertIn("补充一项要求", self.calls[-3][2])

    def test_rejected_review_can_be_skipped_then_reopened_or_sent_to_writer(self):
        def reject(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "review":
                return "缺少参数检查\n[[CHANGES_REQUESTED]]", native or str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)
        self.api("PATCH", "/discussion", dict(steps=[
            {"role":"backend", "seat":"gpt"}, {"role":"review", "seat":"gemini"}]))
        self.service.runner = reject
        self.send("实现参数检查")
        paused = self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertTrue(paused["runs"][-1]["review_action_required"])
        self.assertEqual(list(self.choices()), ["write", "discuss"])
        action = next(a for a in self.api("GET", "/stage-actions")["actions"] if a["target"] == "delivery")
        self.api("POST", "/advance", action)
        self.assertEqual(list(self.choices()), ["resume", "write", "discuss"])
        self.service.runner = self.run_turn
        self.send("把参数检查补上", continuation=self.choices()["write"])
        done = self.wait(lambda s: s["room"]["phase"] == "done" and len(s["runs"]) > len(paused["runs"]))
        self.assertEqual([(r["role"],r["stage_no"]) for r in done["runs"][-2:]], [("backend",0),("review",1)])
        self.assertIn("把参数检查补上", self.calls[-2][2])
        self.assertEqual(done["room"]["contract_id"], paused["room"]["contract_id"])


class DeliveryInteractions(DeliveryFixture, unittest.TestCase):
    run_turn = DeliveryFixture.canvas_turn

    def setUp(self):
        super().setUp()
        revision = self.api("GET", "/workflow")["revision"]
        self.api("PUT", "/workflow", dict(graph=graph(), revision=revision))

    def test_group_message_starts_saved_canvas_once_with_its_own_attachment(self):
        self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=False, execution="serial"))
        self.send("仅留记录", mode="note")
        self.send("@gemini 单独问进度")
        self.wait(lambda s: len(self.calls) == 1 and not self.service.active)
        self.assertFalse(self.api("GET", "/workflow/runs")["runs"])
        self.assertEqual(self.api("GET", "/view")["stage_actions"]["start_workflow_revision"], 1)
        packet = dict(text="按附件增加分页", attachment_ids=[self.upload("brief.md")], client_request_id="start-once")
        sent = self.api("POST", "/messages", packet)
        wid = sent["workflow_run_id"]
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(self.api("POST", "/messages", packet)["workflow_run_id"], wid)
        self.assertEqual(len(self.api("GET", "/workflow/runs")["runs"]), 1)
        self.assertEqual([c[1] for c in self.calls], ["direct", "single", "review"])
        self.assertEqual(self.calls[1][2].count(packet["text"]), 1)
        self.assertIn("brief.md", self.calls[1][2])
        self.assertNotIn("单独问进度", self.calls[1][2])
        self.assertNotIn("start_workflow_revision", self.api("GET", "/stage-actions"))

    def test_new_saved_revision_wins_over_previous_completed_run(self):
        first = self.api("POST", "/workflow/runs", dict(request_id="first"))
        self.wait(lambda s: s["room"]["phase"] == "done")
        value = graph()
        value["nodes"][1]["agents"] = ["gemini"]
        self.api("PUT", "/workflow", dict(graph=value, revision=1))
        options = self.api("GET", "/stage-actions")
        self.assertEqual(options["continuations"], [])
        self.assertEqual(options["start_workflow_revision"], 2)
        sent = self.send("按新图实现")
        self.assertNotEqual(first["id"], sent["workflow_run_id"])
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([c[:2] for c in self.calls[-2:]], [("gemini", "single"), ("claude", "review")])

    def test_invalid_saved_canvas_rolls_back_message_instead_of_running_basic_flow(self):
        value = graph()
        value["edges"].pop()
        self.api("PUT", "/workflow", dict(graph=value, revision=1))
        packet = dict(text="不要跳过画布校验", client_request_id="fix-draft", attachment_ids=[self.upload("keep.md")])
        with self.assertRaises(HTTPError) as exc:
            self.api("POST", "/messages", packet)
        self.assertEqual(exc.exception.code, 400)
        self.assertFalse(self.calls)
        self.api("PUT", "/workflow", dict(graph=graph(), revision=2))
        self.assertIn("workflow_run_id", self.api("POST", "/messages", packet))
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(len(self.calls), 2)

    def test_ordinary_group_text_does_not_approve_manual_gate(self):
        value = graph()
        value["nodes"].insert(2, dict(id="gate", module="approval"))
        value["edges"][1]["target"] = "gate"
        value["edges"] += [dict(id="approve", source="gate", outcome="approved", target="review"),
                           dict(id="reject", source="gate", outcome="rejected", target="end")]
        revision = self.api("GET", "/workflow")["revision"]
        self.api("PUT", "/workflow", dict(graph=value, revision=revision))
        self.api("POST", "/workflow/runs", dict(request_id="gate"))
        self.wait(lambda s: s["room"]["phase"] == "paused")
        first = self.api("GET", "/stage-actions")
        self.assertEqual(first["continuations"], [])
        self.assertIsNone(first["resume_task_id"])
        self.send("修改按钮颜色")
        now = self.api("GET", "/stage-actions")
        self.assertEqual(now["current_entry_id"], first["current_entry_id"])
        self.assertEqual(now["workflow_status"], "waiting_human")
        self.assertEqual([c[1] for c in self.calls], ["single"])

    def test_completed_canvas_inserts_into_last_block_then_explicit_writer(self):
        self.api("POST", "/workflow/runs", dict(request_id="start"))
        self.wait(lambda s: s["room"]["phase"] == "done")
        choices = self.api("GET", "/view")["stage_actions"]["continuations"]
        self.assertEqual([c["target"] for c in choices][:2], ["resume", "write"])
        self.send("新增文字也不自动换块", continuation=choices[0]["token"])
        self.wait(lambda s: s["room"]["phase"] == "done" and len(self.calls) == 3)
        self.assertEqual(self.calls[-1][1], "review")
        self.assertIn("新增文字也不自动换块", self.calls[-1][2])
        with self.assertRaises(HTTPError) as exc:
            self.send("不能用旧位置", continuation=choices[1]["token"])
        self.assertEqual(exc.exception.code, 409)
        write = self.api("GET", "/stage-actions")["continuations"][1]
        self.send("改这段代码", continuation=write["token"])
        self.wait(lambda s: s["room"]["phase"] == "done" and len(self.calls) == 5)
        self.assertEqual([c[1] for c in self.calls[-2:]], ["single","review"])
        self.assertEqual(self.calls[-2][2].count("改这段代码"), 1)

    def test_paused_canvas_can_go_back_to_writer_without_recording_a_review_vote(self):
        def worker(actor, role, *args, **kw):
            if role == "review":
                raise RuntimeError("断开")
            return self.run_turn(actor, role, *args, **kw)
        self.service.runner = worker
        self.api("POST", "/workflow/runs", dict(request_id="start"))
        self.wait(lambda s: s["room"]["phase"] == "paused")
        state = self.api("GET", "/stage-actions")
        choice = next(c for c in state["continuations"] if c["target"] == "write")
        self.service.runner = self.run_turn
        self.send("实现再加一个按钮", continuation=choice["token"])
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([c[1] for c in self.calls], ["single","single","review"])
        with self.service.tx() as db:
            row = db.execute("SELECT status, outcome, edge_id FROM workflow_entries WHERE id=?",
                             (state["current_entry_id"],)).fetchone()
            self.assertEqual(tuple(row), ("cancelled", None, None))

    def test_live_liaison_reply_and_broadcast_file_get_separate_receipts(self):
        opened, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        inserts = []

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "single":
                with notify.steering() as window:
                    opened.set()
                    release.wait(6)
                    inserts.append(window.take())
                    if inserts[-1]:
                        window.settle("accepted", reply='进度答复\n[[WORKFLOW_RESULT {"outcome":"changes_requested"}]]')
                    inserts.append(window.take())
                    if inserts[-1]:
                        window.settle("accepted")
                    inserts.append(window.take())
                    if inserts[-1]:
                        window.settle("accepted")
                    inserts.append(window.take())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)

        self.service.runner = worker
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        fid = self.upload("new.md")
        self.api("POST", "/workflow/runs", dict(request_id="start"))
        self.assertTrue(opened.wait(3))
        question = self.send("对接人进度问题", task="liaison")["seq"]
        note = self.send("全群新要求", attachment_ids=[fid])["seq"]
        extra = self.send("顺手改下排序")["seq"]
        release.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIn(f"[user][#{question}] 对接人进度问题", inserts[0])
        self.assertNotIn(fid, inserts[0])
        self.assertIn(f"[user][#{note}] 全群新要求", inserts[1])
        self.assertIn(fid, inserts[1])
        self.assertNotIn("private bytes", inserts[1])
        self.assertEqual(inserts[2:], ["顺手改下排序", None])
        self.assertEqual([(r["actor"], r["role"]) for r in snap["runs"]], [("gpt", "single"), ("claude", "review")])
        self.assertEqual(snap["runs"][0]["supplement_ids"], [note, extra])
        reply, = [e for e in snap["events"] if e["event_type"] == "liaison_reply"]
        self.assertEqual((reply["refs"], reply["target_agents"]), ([question], ["gpt"]))
        review = self.calls[1][2]
        self.assertNotIn("对接人进度问题", review)
        self.assertNotIn("进度答复", review)
        self.assertIn("全群新要求", review)
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def pause_with_old_upload(self):
        def disconnected(*args, **kwargs):
            raise RuntimeError("模拟断开")

        self.service.runner = disconnected
        self.api("POST", "/workflow/runs", dict(request_id="start"))
        self.wait(lambda s: s["room"]["phase"] == "paused")
        task = self.api("GET", "/stage-actions")["resume_task_id"]
        old, new = self.upload("old.md"), self.upload("new.md")
        first = self.send("旧版全群要求", attachment_ids=[old])["seq"]
        self.service.runner = self.run_turn
        return task, first, old, new

    def test_mention_while_paused_does_not_resume_or_replace_latest_broadcast(self):
        task, first, old, new = self.pause_with_old_upload()
        mention = self.send("@gemini 单独问一下进度")["seq"]
        snap = self.wait(lambda s: any(e["event_type"] == "direct" for e in s["events"]))
        reply, = [e for e in snap["events"] if e["event_type"] == "direct"]
        self.assertEqual((reply["actor"], reply["refs"]), ("gemini", [mention]))
        stage = self.api("GET", "/stage-actions")
        self.assertEqual(stage["resume_task_id"], task)
        self.assertEqual([m["id"] for m in stage["pending_supplements"]], [first])
        sent = self.send("新版全群要求", attachment_ids=[new], resume_task_id=task)
        self.assertTrue(sent["resumed"])
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([(a, r) for a, r, *_ in self.calls],
                         [("gemini", "direct"), ("gpt", "single"), ("claude", "review")])
        for _, _, prompt, _ in self.calls[1:]:
            self.assertIn("新版全群要求", prompt)
            self.assertIn(new, prompt)
            self.assertNotIn("旧版全群要求", prompt)
            self.assertNotIn(old, prompt)
            self.assertNotIn("单独问一下进度", prompt)
        self.assertEqual([r["supplement_ids"] for r in snap["runs"][-2:]], [[sent["seq"]]] * 2)
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_withdrawing_paused_latest_does_not_reactivate_old_files(self):
        task, first, old, new = self.pause_with_old_upload()
        latest = self.send("新版全群要求", attachment_ids=[new])["seq"]
        # A paused pre-upgrade room may only have previewed the replacement.
        with self.service.tx() as db:
            db.execute("UPDATE events SET superseded_by=NULL WHERE id=?", (first,))
        state = self.api("GET", "/stage-actions")
        self.api("POST", f"/events/{latest}/withdraw", dict(workflow_run_id=state["workflow_run_id"]))
        state = self.api("GET", "/stage-actions")
        self.assertEqual(state["resume_task_id"], task)
        self.assertFalse(state["pending_supplements"])
        self.send("继续")
        self.wait(lambda s: s["room"]["phase"] == "done")
        for _, _, prompt, _ in self.calls:
            for excluded in ("新版全群要求", "旧版全群要求", old, new):
                self.assertNotIn(excluded, prompt)

    def test_liaison_file_does_not_pin_old_broadcast_or_drop_targeted_work(self):
        task, first, old, new = self.pause_with_old_upload()
        self.api("POST", "/coordination", dict(action="liaison", seat="gemini"))
        writer_file, liaison_file = self.upload("writer.md"), self.upload("question.md")
        note = self.send("只给写入席位", targets=["gpt"], visibility="directed", task="write",
                         attachment_ids=[writer_file])["seq"]
        self.send("请对接人看一下附件", task="liaison", attachment_ids=[liaison_file])
        self.wait(lambda s: any(e["event_type"] == "liaison_reply" for e in s["events"]))
        latest = self.send("新版全群要求", attachment_ids=[new], resume_task_id=task)["seq"]
        snap = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([(a, r) for a, r, *_ in self.calls],
                         [("gemini", "direct"), ("gpt", "single"), ("claude", "review")])
        contact, write, review = [c[2] for c in self.calls]
        self.assertIn(liaison_file, contact)
        self.assertIn(writer_file, write)
        for prompt in (contact, review):
            self.assertNotIn(writer_file, prompt)
            self.assertNotIn("只给写入席位", prompt)
        for prompt in (write, review):
            self.assertNotIn(liaison_file, prompt)
            self.assertNotIn(old, prompt)
            self.assertIn(new, prompt)
        self.assertEqual([r["supplement_ids"] for r in snap["runs"][-2:]], [[note, latest], [latest]])
        stage = self.api("GET", "/stage-actions")
        self.assertEqual([d["id"] for d in stage["supplement_deliveries"] if d.get("superseded")], [first])
        self.assertFalse(stage["pending_supplements"])


class PausedStageInteractions(DeliveryFixture, unittest.TestCase):
    def check_side_task(self, task, visibility):
        self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=True))
        self.send("实现后端")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")

        def disconnect(*args, **kwargs):
            raise RuntimeError("模拟后端断开")

        self.service.runner = disconnect
        self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        main = self.wait(lambda s: s["room"]["phase"] == "paused")["runs"][-1]
        self.assertEqual((main["actor"], main["role"], main["status"]), ("gpt", "backend", "failed"))
        old, new = self.upload("old.md"), self.upload("new.md")
        first = self.send("旧版要求", attachment_ids=[old])["seq"]

        def side_task(actor, role, prompt, native, *args, **kw):
            marker = {"single": "[[IMPLEMENTED]]", "direct_review": "[[APPROVED]]"}[role]
            return "单独核对完毕\n" + marker, native or str(uuid.uuid4())

        self.service.runner = side_task
        side = self.send("单独核对", targets=["gemini"], task=task, visibility=visibility)["seq"]
        snap = self.wait(lambda s: s["runs"][-1]["source_id"] == side and s["runs"][-1]["status"] == "completed")
        self.assertEqual(snap["room"]["phase"], "paused")
        latest = self.send("新版要求", attachment_ids=[new])["seq"]
        stage = self.api("GET", "/stage-actions")
        self.service.runner = self.run_turn
        self.api("POST", "/participants/gpt/retry", {"run_id": main["id"]})
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([r["role"] for r in done["runs"][-2:]], ["backend", "review"])
        self.assertEqual([r["supplement_ids"] for r in done["runs"][-2:]], [[latest], [latest]])
        for _, _, prompt, _ in self.calls[-2:]:
            self.assertNotIn("旧版要求", prompt)
            self.assertNotIn(old, prompt)
            self.assertIn("新版要求", prompt)
            self.assertIn(new, prompt)
        self.assertEqual([m["id"] for m in stage["pending_supplements"]], [latest])
        retired, = [d for d in stage["supplement_deliveries"] if d["id"] == first]
        self.assertTrue(retired.get("superseded"))
        self.assertNotIn("gemini", [r["seat"] for r in retired["recipients"]])
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_side_write_does_not_claim_the_paused_backend_upload(self):
        self.check_side_task("write", "directed")

    def test_side_review_does_not_claim_the_paused_backend_upload(self):
        self.check_side_task("review", "public")
