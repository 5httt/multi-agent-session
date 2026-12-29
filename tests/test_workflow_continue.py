"""Follow-up actions use the last completed snapshot, not the open editor draft."""

import json
import threading
import unittest
import uuid
from urllib.error import HTTPError

from tests import test_workflows as canvas
from tests.test_framework import FrameworkFixture
from tests.test_workflow_route_tools import exchange, select, unpack


class ContinueTests(FrameworkFixture, unittest.TestCase):
    def run_turn(self, actor, role, prompt, native, *args, **kwargs):
        if role != "direct":
            return canvas.WorkflowTests.run_turn(self, actor, role, prompt, native, *args, **kwargs)
        self.calls.append((actor, role, prompt, native))
        if self.join:
            self.join.wait(5)
        return self.selection, native or str(uuid.uuid4())

    def choose(self, node):
        self.selection = '选好接续步骤。\n[[WORKFLOW_RESULT ' + json.dumps(
            dict(edge_id=node, reason="根据本次交付判断"), ensure_ascii=False) + ']]'

    def resumed(self, response):
        self.wait(lambda s: any(r["id"] == response["selection_run_id"] and r["status"] == "completed"
                                for r in s["runs"]))
        return self.done(self.flow)
    result = canvas.WorkflowTests.result
    save = canvas.WorkflowTests.save
    start = canvas.WorkflowTests.start
    state = canvas.WorkflowTests.state
    done = canvas.WorkflowTests.done

    def setUp(self):
        super().setUp()
        self.use_http()
        self.save(canvas.graph())
        self.flow = self.done(self.start())
        self.path = f"/workflow/runs/{self.flow['id']}/actions"
        self.action = dict(request_id="once", action="followup", entry_id=self.flow["current_entry_id"])

    def test_one_click_reenters_last_node_once_without_a_composer_message(self):
        payload = dict(self.action, target="current")
        answer = self.api("POST", self.path, payload)
        self.assertEqual(self.api("POST", self.path, payload), answer)
        after = self.done(self.flow)
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "review"])
        self.assertEqual(after["current_entry_id"], answer["current_entry_id"])
        self.assertEqual(answer["node_id"], "review")
        self.assertEqual(self.calls[-1][1], "review")
        self.assertIn("接续任务", self.calls[-1][2])
        for body in (dict(payload, request_id="stale"), dict(payload, note="换内容")):
            with self.assertRaises(HTTPError) as error:
                self.api("POST", self.path, body)
            self.assertEqual(error.exception.code, 409)
        self.assertEqual(len(self.calls), 3)

    def test_select_frozen_block_with_new_instruction_and_keep_handoffs(self):
        edited = canvas.graph()
        edited["nodes"][1]["task"] = "草稿中尚未生效的任务"
        self.save(edited)
        result = self.api("POST", self.path, dict(self.action, target="node", node_id="write", note="继续检查交付"))
        after = self.done(self.flow)
        self.assertEqual(result["node_id"], "write")
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "write", "review"])
        self.assertEqual(after["workflow_id"], self.flow["workflow_id"])
        self.assertEqual(len(after["entries"][2]["inputs"]), 2)
        self.assertIn("继续检查交付", self.calls[2][2])
        self.assertNotIn("草稿中尚未生效的任务", self.calls[2][2])

    def test_smart_followup_routes_a_change_to_implementation_and_a_check_to_review(self):
        self.choose("write")
        finished = self.resumed(self.send("继续修改页面，增加深色模式"))
        self.choose("review")
        check = dict(self.action, target="smart", entry_id=finished["current_entry_id"], note="只复查修改，不要再写代码")
        after = self.resumed(self.api("POST", self.path, check))
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "write", "review", "review"])

    def test_liaison_chooses_once_using_frozen_graph_and_delivery_not_keywords(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="claude"))
        draft = canvas.graph()
        draft["nodes"][1]["task"] = "DRAFT ONLY"
        self.save(draft)
        self.choose("write")
        payload = dict(self.action, target="smart", note="不要再讨论了，按刚才的约定做")
        self.join = threading.Event()
        try:
            queued = self.api("POST", self.path, payload)
            self.assertEqual(queued, self.api("POST", self.path, payload))
            self.assertEqual(queued["liaison"], "claude")
            self.assertEqual(self.state(self.flow)["smart_followup"]["participant_id"], "claude")
            for target in ("smart", "current", "node"):
                with self.assertRaises(HTTPError) as err:
                    self.api("POST", self.path, dict(payload, request_id=target, target=target,
                                                    **({"node_id":"write"} if target == "node" else {})))
                self.assertEqual(err.exception.code, 409)
        finally:
            self.join.set()
        after = self.resumed(queued)
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "write", "review"])
        actor, role, prompt, native = self.calls[2]
        self.assertEqual((actor, role), ("claude", "direct"))
        self.assertTrue(native)
        for text in ("实现页面", "workflow_select_route", "已核对交付范围", "回归通过", payload["note"]):
            self.assertIn(text, prompt)
        self.assertNotIn("DRAFT ONLY", prompt)
        self.assertIn(payload["note"], self.calls[3][2])
        self.assertTrue(any("根据本次交付判断" in e["text"] for e in self.service.snapshot(self.rid)["events"]))

    def test_bad_selection_leaves_delivery_intact_and_cannot_leak_into_next_step(self):
        self.choose("end")
        response = self.api("POST", self.path, dict(self.action, target="smart", note="不要传入下一次"))
        self.wait(lambda s: any(r["id"] == response["selection_run_id"] and r["status"] == "failed"
                                for r in s["runs"]))
        self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])
        self.api("POST", self.path, dict(self.action, request_id="manual", target="current"))
        self.done(self.flow)
        self.assertNotIn("不要传入下一次", self.calls[-1][2])

    def test_real_route_tool_sees_only_completed_blocks_and_never_claims_an_attachment(self):
        def respond(actor, role, prompt, native, *args, **options):
            if role != "direct":
                return self.run_turn(actor, role, prompt, native, *args, **options)
            self.calls.append((actor, role, prompt, native))
            available, invalid, picked, repeated = exchange(options["settings"]["workflow_server"],
                ("tools/call", dict(name="workflow_list_routes")), select(edge_id="end", reason="退出"),
                select(edge_id="write", reason="页面需要修改"), select(edge_id="review", reason="又改主意"))
            self.assertEqual({r["edge_id"] for r in unpack(available)["routes"]}, {"write", "review"})
            self.assertEqual([v["isError"] for v in (invalid, picked, repeated)], [True, False, True])
            return "我选择从实现继续。", native or str(uuid.uuid4())

        self.service.runner = respond
        fid = self.api("POST", "/attachments?name=design.md", b"private bytes", content_type="text/markdown")["id"]
        seq = self.send("将入口改为按钮", mode="note")["seq"]
        queued = self.send("按这条和附件做", refs=[seq], attachment_ids=[fid])
        self.resumed(queued)
        self.assertEqual(sum(call[1] == "direct" for call in self.calls), 1)
        prompt = self.calls[2][2]
        self.assertIn("将入口改为按钮", prompt)
        self.assertIn("design.md", prompt)
        self.assertNotIn(fid, prompt)
        self.assertIn(fid, self.calls[3][2])
        with self.service.condition:
            self.assertIsNone(self.service.db.execute("SELECT 1 FROM attachment_deliveries WHERE run_id=?",
                                                     (queued["selection_run_id"],)).fetchone())

    def test_stop_selection_discards_late_decision_and_allows_manual_followup(self):
        self.choose("write")
        self.join = threading.Event()
        try:
            queued = self.api("POST", self.path, dict(self.action, target="smart", note="停掉这次选块"))
            job = queued["selection_run_id"]
            self.wait(lambda s: len(self.calls) > 2)
            self.api("POST", f"/participants/{queued['liaison']}/stop", {"run_id": job})
        finally:
            self.join.set()
        self.wait(lambda s: any(r["id"] == job and r["status"] == "interrupted" for r in s["runs"]))
        self.assertEqual(len(self.calls), 3)
        current = self.state(self.flow)
        self.assertNotIn("smart_followup", current)
        self.assertEqual(current["entries"], self.flow["entries"])
        self.api("POST", self.path, dict(self.action, request_id="manual", target="current"))
        self.assertEqual(self.done(self.flow)["entries"][-1]["node_id"], "review")

    def test_replaced_liaison_cannot_resume_or_retry_the_old_selection(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.selection = "已选择从实现继续。"
        self.join = threading.Event()
        try:
            queued = self.api("POST", self.path, dict(self.action, target="smart", note="交给对接人"))
            job = queued["selection_run_id"]
            self.wait(lambda s: len(self.calls) > 2)
            self.api("POST", "/coordination", dict(action="liaison", seat="claude"))
        finally:
            self.join.set()
        self.wait(lambda s: any(r["id"] == job and r["status"] == "failed" for r in s["runs"]))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])
        with self.assertRaises(HTTPError) as error:
            self.api("POST", "/participants/gpt/retry", dict(run_id=job))
        self.assertEqual(error.exception.code, 409)

    def test_cancelled_tool_choice_is_not_reused_when_same_thread_only_explains_the_new_choice(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        picked, release = threading.Event(), threading.Event()

        def respond(actor, role, prompt, native, *args, **options):
            if role != "direct":
                return self.run_turn(actor, role, prompt, native, *args, **options)
            self.calls.append((actor, role, prompt, native))
            if len(self.calls) == 3:
                result, = exchange(options["settings"]["workflow_server"], select(edge_id="write", reason="已取消"))
                self.assertFalse(result["isError"])
                picked.set()
                release.wait(5)
            if len(self.calls) <= 4:
                return "已选择「讨论方案」作为接续起点。", native
            return '[[WORKFLOW_RESULT {"edge_id":"review","reason":"补交本次选择"}]]', native

        self.service.runner = respond
        note = "独立的业务要求"
        try:
            old = self.send(note)["selection_run_id"]
            self.assertTrue(picked.wait(5))
            self.api("POST", "/participants/gpt/stop", {"run_id": old})
        finally:
            release.set()
        self.wait(lambda s: any(r["id"] == old and r["status"] == "interrupted" for r in s["runs"]))
        job = self.send(note)["selection_run_id"]
        snap = self.wait(lambda s: any(r["id"] == job and r["status"] in ("completed", "failed") for r in s["runs"]))
        run = next(r for r in snap["runs"] if r["id"] == job)
        self.assertEqual(run["status"], "completed", run.get("error"))
        self.assertEqual([e["node_id"] for e in self.done(self.flow)["entries"]], ["write", "review", "review"])
        original, again, correction = self.calls[2:5]
        self.assertIn(f"#{old}", original[2])
        self.assertIn(f"#{job}", again[2])
        self.assertIn("重新提交", again[2])
        self.assertTrue(original[3])
        self.assertEqual(original[3], again[3])
        self.assertEqual(again[3], correction[3])
        self.assertEqual(correction[1], "direct")
        for part in (f"#{job}", "review", "write", "[[WORKFLOW_RESULT"):
            self.assertIn(part, correction[2])
        for part in (note, "已核对交付范围", "实现页面", "讨论方案"):
            self.assertNotIn(part, correction[2])
        notices = [e for e in snap["events"] if e["run_id"] == job and e["event_type"] == "workflow_followup_correction"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["kind"], "system")
        self.assertIn("补交", notices[0]["text"])
        self.assertEqual(sum(r["role"] == "direct" for r in snap["runs"]), 2)

    def test_no_correction_without_confirmation_of_the_same_session(self):
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))

        def respond(actor, role, prompt, native, *args, **options):
            self.calls.append((actor, role, prompt, native))
            if len(self.calls) > before + 1:
                return '[[WORKFLOW_RESULT {"edge_id":"review","reason":"来自其他会话"}]]', str(uuid.uuid4())
            return "从实现继续。", native if changed_late else session

        self.service.runner = respond
        for session, changed_late in ((None, False), (str(uuid.uuid4()), False), (None, True)):
            with self.subTest(session=session, changed_late=changed_late):
                before = len(self.calls)
                job = self.send("重新选块")["selection_run_id"]
                snap = self.wait(lambda s: any(r["id"] == job and r["status"] in ("failed", "completed") for r in s["runs"]))
                self.assertEqual(next(r["status"] for r in snap["runs"] if r["id"] == job), "failed")
                self.assertEqual(len(self.calls), before + (2 if changed_late else 1))
                self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])

    def test_manual_retry_of_failed_selection_reuses_the_original_request(self):
        self.selection = "缺少选块回执"
        queued = self.api("POST", self.path, dict(self.action, target="smart", note="继续修复样式"))
        job = queued["selection_run_id"]
        failed = self.wait(lambda s: any(r["id"] == job and r["status"] == "failed" for r in s["runs"]))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])
        error = next(e["text"] for e in failed["events"] if e["event_type"] == "workflow_followup_error")
        self.assertIn("原交付保留", error)
        self.assertNotIn("WORKFLOW_RESULT", error)
        self.choose("write")
        self.api("POST", f"/participants/{queued['liaison']}/retry", dict(run_id=job))
        self.wait(lambda s: len(self.calls) >= 6)
        after = self.done(self.flow)
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "write", "review"])
        self.assertNotEqual(self.calls[2][2], self.calls[4][2])
        self.assertEqual([c[2].count("继续修复样式") for c in self.calls[2:6]], [1, 0, 1, 1])

    def test_ambiguous_or_incomplete_selections_do_not_advance(self):
        marker = '[[WORKFLOW_RESULT {"edge_id":"write","reason":"继续实现"}]]'
        for i, reply in enumerate((marker + "\n" + marker, '[[ASK_USER {}]]\n' + marker, '[[ASK_USER]]',
                                   marker + "\n已选择", '[[COORDINATE {"action":"resume_workflow"}]]',
                                   '[[WORKFLOW_RESULT {"edge_id":"write","reason":" "}]]',
                                   '[[WORKFLOW_RESULT {"edge_id":"write","edge_id":"review","reason":"冲突"}]]')):
            with self.subTest(reply=reply):
                before = len(self.calls)
                self.selection = reply
                queued = self.api("POST", self.path, dict(self.action, request_id=f"bad-{i}", target="smart", note="修正"))
                job = queued["selection_run_id"]
                self.wait(lambda s: any(r["id"] == job and r["status"] in ("failed", "completed") for r in s["runs"]))
                self.assertEqual(len(self.calls), before + 1)
                self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])

    def test_exact_stage_command_in_a_completed_canvas_respects_the_locked_graph(self):
        backend = canvas.graph()
        backend["nodes"][1].update(module="write_backend", task="写入接口")
        self.save(backend)
        run = self.done(self.start())
        self.choose("write")
        message = self.send("修改后端")
        self.assertEqual(message["workflow_run_id"], run["id"])
        self.wait(lambda s: any(r["id"] == message["selection_run_id"] and r["status"] == "completed" for r in s["runs"]))
        self.assertEqual([e["node_id"] for e in self.done(run)["entries"]], ["write", "review", "write", "review"])

    def test_invalid_or_stale_action_cannot_change_the_run(self):
        for params in (dict(target="node", node_id="start"), dict(target="node", node_id="end"),
                       dict(target="node", node_id="other"), dict(target="node", node_id=[]),
                       dict(target="current", node_id="write"), dict(target="unknown"),
                       dict(target="smart", note=[]), dict(target="smart", note=" ")):
            with self.subTest(params=params), self.assertRaises(HTTPError) as error:
                self.api("POST", self.path, dict(self.action, **params))
            self.assertEqual(error.exception.code, 400)
        self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])
        self.done(self.start())
        with self.assertRaises(HTTPError) as error:
            self.api("POST", self.path, dict(self.action, target="current"))
        self.assertEqual(error.exception.code, 409)
