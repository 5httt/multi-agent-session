"""Exercise model-chosen contact actions through the workbench worker loop, offline."""

import json
import threading
import unittest

from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


class DispatchTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.commands, self.prompts, self.receipts = [], [], []

    def save(self, value=None):
        rev = self.api("GET", "/workflow")["revision"]
        return self.api("PUT", "/workflow", dict(graph=value or graph(), revision=rev))

    def run_turn(self, actor, role, prompt, native, *args, **kwargs):
        if actor == "gpt" and role == "direct":
            self.prompts.append(prompt)
            if "本次工具回执\n" in prompt:
                self.receipts.append(json.loads(prompt.split("本次工具回执\n")[-1].splitlines()[-1]))
            decision = self.commands.pop(0) if self.commands else None
            if callable(decision):
                decision = decision()
            result = "[[COORDINATE " + json.dumps(decision) + "]]" if decision else "已核对回执"
            return result, native or "contact"
        if role in ("single", "review"):
            self.calls.append((actor, role, prompt, native))
            if role == "single" and "指定写入样例" in prompt:
                return "指定写入完成\n[[IMPLEMENTED]]", native or "assigned"
            vote = (
                dict(outcome="completed") if role == "single" else dict(outcome="approved", completion=review_details())
            )
            return "完成\n[[WORKFLOW_RESULT " + json.dumps(vote) + "]]", native or "worker"
        return super().run_turn(actor, role, prompt, native, *args, **kwargs)

    def contact(self, text, *commands, **extra):
        self.commands.extend(commands)
        seq = self.send(text, task="liaison", **extra)["seq"]
        self.wait(lambda s: any(r["source_id"] == seq and r["status"] == "completed" for r in s["runs"]))
        return seq

    def test_model_selects_start_not_text_and_repeated_receipt_is_idempotent(self):
        self.save()
        self.contact("举例说明‘派发下’，不用执行")
        self.assertEqual(self.prompts[0].count("你是本群对接人"), 1)
        self.assertIn("不凭空估算进度", self.prompts[0])
        self.assertFalse(self.api("GET", "/workflow/runs")["runs"])
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gpt", enabled=True))
        cmd = dict(action="start_workflow")
        seq = self.contact("照刚才商量的办，沿用本地副本并保留离线选项", cmd, cmd)
        self.assertIn("start_workflow", self.prompts[1])
        self.assertIn("本轮允许你直接修改代码", self.prompts[1])
        self.assertNotIn("不转派、写入", self.prompts[1])
        self.assertTrue(self.receipts[0]["ok"])
        self.assertEqual(self.receipts[0]["question_id"], seq)
        self.assertEqual(self.receipts[0]["jobs"][0]["seat"], "gpt")
        self.assertEqual(self.receipts[0]["jobs"][0]["status"], "queued")
        self.assertTrue(self.receipts[1]["replayed"])
        self.assertEqual(self.receipts[1]["workflow_run_id"], self.receipts[0]["workflow_run_id"])
        runs = self.api("GET", "/workflow/runs")["runs"]
        self.assertEqual(len(runs), 1)
        self.wait(lambda _: self.api("GET", "/workflow/runs")["runs"][0]["status"] == "completed")
        self.assertIn("保留离线选项", self.calls[0][2])
        self.assertNotIn("举例说明", self.calls[0][2])
        self.assertEqual([r[1] for r in self.calls], ["single", "review"])

    def test_edit_and_dispatch_cannot_both_handle_the_same_message(self):
        self.save()
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gpt", enabled=True))
        def edited():
            (self.service.workspace(self.rid) / "label.py").write_text("title = 'new'", encoding="utf8")
            return dict(action="start_workflow")
        self.contact("改个标题", edited)
        self.assertIn("本轮已有文件变更", self.receipts[0]["error"])
        self.assertEqual(self.api("GET", "/workflow/runs")["runs"], [])

    def test_read_only_and_explicit_direct_assignment_without_coordination_enabled(self):
        self.contact("先了解情况", dict(action="get_status"), dict(action="list_tasks"))
        self.assertTrue(self.receipts[0]["ok"])
        self.assertEqual(self.receipts[0]["seats"]["gemini"]["agent"], "gemini")
        self.assertIn("tasks", self.receipts[1])
        self.assertFalse(self.calls)
        self.contact("帮我安排核实", dict(action="assign_task", target="gemini", text="核对版本"))
        self.assertTrue(self.receipts[-1]["ok"])
        self.wait(lambda _: self.calls)
        self.assertEqual(self.calls[0][:2], ("gemini", "direct"))
        self.assertIn("核对版本", self.calls[0][2])
        self.assertEqual(self.receipts[-1]["status"], "queued")

    def test_bad_seat_fake_question_and_no_permission_do_not_dispatch(self):
        self.save()
        self.contact(
            "试试",
            dict(action="assign_task", target="missing"),
            dict(action="start_workflow", question_id=543210),
            dict(action="assign_task", target="gemini", task="write"),
        )
        self.assertEqual(len(self.receipts), 3)
        self.assertTrue(all("error" in result for result in self.receipts))
        self.assertFalse(self.calls)
        self.assertFalse(self.api("GET", "/workflow/runs")["runs"])

    def test_retry_after_lost_final_reply_does_not_create_another_job(self):
        call = dict(action="assign_task", target="gemini", text="只核对一次")

        def drop_reply():
            raise RuntimeError("模拟回执后掉线")

        self.commands.extend([call, drop_reply])
        seq = self.send("请安排核对", task="liaison")["seq"]
        snap = self.wait(lambda s: any(r["source_id"] == seq and r["status"] == "failed" for r in s["runs"]))
        first = next(r for r in snap["runs"] if r["source_id"] == seq)
        self.commands.extend([call, dict(action="send_message", target="claude", text="不应转发")])
        self.api("POST", "/participants/gpt/retry", {"run_id": first["id"]})
        self.wait(lambda s: any(r["retry_of"] == first["id"] and r["status"] == "completed" for r in s["runs"]))
        self.assertEqual(self.receipts[0]["run_id"], self.receipts[1]["run_id"])
        self.assertTrue(self.receipts[1]["replayed"])
        self.assertIn("已处理", self.receipts[2]["error"])
        self.assertEqual(len(self.api("GET", "/coordination")["requests"]), 1)
        self.assertIn("此前已派发", self.prompts[2])

    def test_stuck_contact_returns_original_receipt_without_a_new_task(self):
        repeated = dict(action="assign_task", target="gemini", text="核对一次")
        seq = self.contact("交给另一位", *([repeated] * 5))
        snap = self.service.snapshot(self.rid)
        reply = next(e for e in snap["events"] if e["event_type"] == "liaison_reply")
        self.assertEqual(reply["text"], self.receipts[0]["summary"])
        self.assertEqual(self.receipts[0]["question_id"], seq)
        self.assertEqual(len(self.api("GET", "/coordination")["requests"]), 1)
        self.assertLess(len(self.prompts), 5)

    def test_private_or_ordinary_direct_turn_cannot_forge_a_contact_call(self):
        self.save()
        for visibility in ("private", "directed"):
            self.commands.append(dict(action="start_workflow", question_id=1))
            count = len(self.receipts)
            self.send("只问不做", targets=["gpt"], visibility=visibility)
            self.wait(lambda _: len(self.receipts) > count)
            self.assertIn("error", self.receipts[-1])
        self.assertFalse(self.api("GET", "/workflow/runs")["runs"])

    def save_approval(self):
        value = graph()
        value["nodes"][1] = dict(id="write", module="approval")
        value["edges"][1]["outcome"] = "approved"
        value["edges"].append(dict(id="stop", source="write", target="end", outcome="rejected"))
        self.save(value)

    def test_human_gate_cannot_be_skipped_by_resume(self):
        self.save_approval()
        self.contact("开始", dict(action="start_workflow"))
        self.assertEqual(self.receipts[0]["status"], "waiting_human")
        self.contact("继续", dict(action="resume_workflow"), dict(action="start_workflow"), dict(action="supplement"))
        self.assertTrue(all("error" in r for r in self.receipts[1:]))
        self.assertEqual(self.api("GET", "/workflow/runs")["runs"][0]["status"], "waiting_human")
        self.assertFalse(self.calls)

    def wait_for_preview(self):
        self.save()
        def preview(actor, role, prompt, native, *args, **kwargs):
            if role == "single":
                self.calls.append((actor, role, prompt, native))
                return "已生成样片，可以做整集吗？\n[[ASK_USER]]", native or "preview"
            return self.run_turn(actor, role, prompt, native, *args, **kwargs)

        self.service.runner = preview
        flow = self.api("POST", "/workflow/runs", dict(request_id="preview"))
        url = f"/workflow/runs/{flow['id']}"
        self.wait(lambda _: self.api("GET", url)["status"] == "waiting_human")
        return flow, url

    def test_rework_after_workflow_question_resumes_only_the_asking_step(self):
        self.use_http()
        ref = self.api("POST", "/attachments?name=script.md", b"reference", content_type="text/markdown")
        note = self.send("旧分镜第七段", mode="note", attachment_ids=[ref["id"]])["seq"]
        flow, url = self.wait_for_preview()
        self.contact("进度如何，先不做", dict(action="get_status"))
        state = self.receipts[-1]
        self.assertIn("可以做整集吗", state["workflow_question"]["text"])
        self.assertIn("resume", state["resume_targets"])
        self.assertEqual(state["route_targets"], {})
        self.assertEqual(len(self.calls), 1)
        file = self.api("POST", "/attachments?name=preview.md", b"changes", content_type="text/markdown")
        answer = "开场换个例子。只重做样片，确认后再做整集。"
        cmd = dict(action="supplement", text="根据反馈返工")
        source = self.contact(answer, cmd, cmd, refs=[note], attachment_ids=[file["id"]])
        receipt = self.receipts[-2]
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(self.receipts[-1]["replayed"])
        self.assertEqual(receipt["entry_id"], flow["current_entry_id"])
        self.assertEqual(receipt["jobs"][0]["seat"], "gpt")
        self.assertIn("答复", receipt["summary"])
        self.wait(lambda _: len(self.calls) == 2 and self.api("GET", url)["status"] == "waiting_human")
        self.assertEqual(self.calls[1][2].count(answer), 1)
        self.assertIn("preview.md", self.calls[1][2])
        self.assertIn("旧分镜第七段", self.calls[1][2])
        self.assertIn("script.md", self.calls[1][2])
        with self.service.condition:
            event = self.service.db.execute("SELECT forwarded_from,refs FROM events WHERE id=?", (receipt["seq"],)).fetchone()
            self.assertEqual(event[0], source)
            self.assertEqual(json.loads(event[1]), [note])
            self.assertEqual(self.service.db.execute("SELECT marker FROM runs WHERE id=?", (receipt["jobs"][0]["id"],)).fetchone()[0],
                             "workflow_question")
        self.service.runner = self.run_turn
        self.contact("这版可以，继续制作", dict(action="resume_workflow", target="resume"))
        self.assertTrue(self.receipts[-1]["ok"], self.receipts[-1])
        self.wait(lambda _: self.api("GET", url)["status"] == "completed")
        self.assertIn("这版可以，继续制作", self.calls[2][2])
        self.assertEqual([c[1] for c in self.calls], ["single", "single", "single", "review"])

    def test_old_answer_cannot_resume_a_new_question_on_the_same_entry(self):
        from backend import liaison_dispatch

        flow, url = self.wait_for_preview()
        def pin():
            with self.service.condition:
                db = self.service.db
                return liaison_dispatch.context(self.service, db, self.service.find(db, self.rid))[1]
        previous = pin()
        self.api("POST", url + "/actions", dict(action="resume", request_id="again", entry_id=flow["current_entry_id"]))
        self.wait(lambda _: len(self.calls) == 2 and self.api("GET", url)["status"] == "waiting_human")
        self.assertNotEqual(previous, pin())
        self.assertEqual(len(self.calls), 2)

    def test_old_workflow_question_with_invalid_marker_can_still_be_answered(self):
        flow, url = self.wait_for_preview()
        with self.service.tx() as db:
            db.execute("UPDATE runs SET marker='invalid_result' WHERE workflow_entry_id=?", (flow["current_entry_id"],))
            db.execute("UPDATE workflow_runs SET error='成员提出问题；用户补充后可重试当前步骤' WHERE id=?", (flow["id"],))
        self.service.runner = self.run_turn
        self.contact("请按同一版继续", dict(action="resume_workflow"))
        self.assertTrue(self.receipts[0].get("answered_seq"), self.receipts)
        self.wait(lambda _: self.api("GET", url)["status"] == "completed")
        self.assertIn("请按同一版继续", self.calls[1][2])

    def test_queued_message_cannot_answer_a_question_asked_after_it_was_sent(self):
        self.save()
        busy, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def delayed_question(actor, role, prompt, native, *args, **kwargs):
            if role == "single":
                busy.set()
                release.wait(5)
                return "能发布吗？\n[[ASK_USER]]", native or "waiting"
            return self.run_turn(actor, role, prompt, native, *args, **kwargs)

        self.service.runner = delayed_question
        flow = self.api("POST", "/workflow/runs", dict(request_id="delayed-question"))
        self.assertTrue(busy.wait(3))
        self.commands.append(dict(action="resume_workflow"))
        self.send("继续之前的剪辑", task="liaison")
        release.set()
        self.wait(lambda _: self.receipts)
        self.assertIn("停点已变化", self.receipts[0]["error"])
        self.assertEqual(self.api("GET", f"/workflow/runs/{flow['id']}")["status"], "waiting_human")

    def test_needs_human_can_receive_more_evidence_without_approving_the_review(self):
        value = graph()
        value["nodes"][2].update(outputs=["approved", "changes_requested", "needs_human"], pause_outputs=["needs_human"])
        value["edges"].append(dict(id="wait", source="review", target=None, outcome="needs_human"))
        self.save(value)
        def held(actor, role, prompt, native, *args, **kwargs):
            if role == "review":
                self.calls.append((actor, role, prompt, native))
                return '缺少证据\n[[WORKFLOW_RESULT {"outcome":"needs_human","reason":"请补充结果"}]]', native or "critic"
            return self.run_turn(actor, role, prompt, native, *args, **kwargs)
        self.service.runner = held
        flow = self.api("POST", "/workflow/runs", dict(request_id="hold-review"))
        url = f"/workflow/runs/{flow['id']}"
        self.wait(lambda _: self.api("GET", url)["status"] == "waiting_human")
        self.contact("请复核新版证据", dict(action="get_status"), dict(action="resume_workflow"))
        self.assertEqual(set(self.receipts[0]["route_targets"]), {"c", "d"}, self.receipts)
        self.assertTrue(self.receipts[1]["ok"], self.receipts)
        self.wait(lambda _: self.api("GET", url)["status"] == "waiting_human")
        self.assertEqual([c[1] for c in self.calls], ["single", "review", "review"])
        self.assertIn("请复核新版证据", self.calls[2][2])

    def test_contact_returns_classic_rejection_to_writer_then_review(self):
        rejected = False
        def runner(actor, role, prompt, native, *args, **kwargs):
            nonlocal rejected
            if role == "review":
                if not rejected:
                    rejected = True
                    return "缺回归验证\n[[CHANGES_REQUESTED]]", native or "critic"
                return super(DispatchTests, self).run_turn(actor, role, prompt, native, *args, **kwargs)
            return self.run_turn(actor, role, prompt, native, *args, **kwargs)
        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1,
                                            steps=[dict(role="backend", seat="gpt"), dict(role="review", seat="claude")]))
        self.send("实现接口")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", dict(scope="backend"))
        self.wait(lambda s: s["room"]["phase"] == "paused")
        self.contact("按审查意见补齐空输入用例", dict(action="get_status"),
                     dict(action="resume_workflow", target="write", text="请返工"))
        self.assertIn("write", self.receipts[0]["resume_targets"])
        self.assertTrue(self.receipts[1]["ok"], self.receipts)
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([c[1] for c in self.calls[-2:]], ["backend", "review"])
        self.assertIn("补齐空输入用例", self.calls[-2][2])

    def test_cancelled_flow_in_paused_room_can_only_start_a_new_run(self):
        self.save_approval()
        old = self.api("POST", "/workflow/runs", dict(request_id="old"))
        self.api(
            "POST",
            f"/workflow/runs/{old['id']}/actions",
            dict(action="cancel", request_id="cancel", entry_id=old["current_entry_id"]),
        )
        self.contact("按刚才的安排办理", dict(action="get_status"), dict(action="start_workflow"))
        self.assertEqual(self.receipts[0]["phase"], "paused")
        self.assertEqual(self.receipts[0]["workflow_status"], "cancelled")
        self.assertFalse(self.receipts[0]["resume_targets"])
        self.assertEqual(self.receipts[1]["status"], "waiting_human")
        self.assertNotEqual(self.receipts[1]["workflow_run_id"], old["id"])
        self.assertEqual(self.api("GET", f"/workflow/runs/{old['id']}")["status"], "cancelled")

    def test_change_of_seat_or_draft_invalidates_dispatch(self):
        self.save()

        def change():
            self.save()
            return dict(action="start_workflow")

        def switch():
            self.api("POST", "/coordination", dict(action="liaison", seat="gemini"))
            return dict(action="start_workflow")

        self.contact("把安排落实一下", change, switch)
        self.assertIn("变化", self.receipts[0]["error"])
        self.assertIn("对接人", self.receipts[1]["error"])
        self.assertFalse(self.api("GET", "/workflow/runs")["runs"])

    def test_complete_then_resume_write_or_start_new_without_interpreting_task_as_command(self):
        self.save()
        first = self.api("POST", "/workflow/runs", dict(request_id="first"))
        self.wait(lambda _: self.api("GET", "/workflow/runs")["runs"][0]["status"] == "completed")
        self.contact("按进度处理", dict(action="resume_workflow", target="write", text="把页面标题补上"))
        self.assertTrue(self.receipts[-1]["ok"])
        self.wait(lambda _: len(self.calls) == 4)
        self.assertIn("把页面标题补上", self.calls[2][2])
        self.assertEqual(self.receipts[-1]["workflow_run_id"], first["id"])
        self.wait(lambda _: self.api("GET", "/workflow/runs")["runs"][0]["status"] == "completed")
        self.contact("另一个需求", dict(action="start_workflow", text="/权限 列出说明"))
        self.assertNotEqual(self.receipts[-1]["workflow_run_id"], first["id"])
        self.wait(lambda _: len(self.calls) >= 5)
        self.assertIn("/权限 列出说明", self.calls[4][2])

    def test_paused_flow_resumes_with_new_request_and_attached_file(self):
        self.pause_and_resume(native="interrupted-writer")

    def test_pause_before_native_session_exists_keeps_exact_workflow_binding(self):
        self.pause_and_resume(native=None)

    def pause_and_resume(self, native):
        self.use_http()
        self.save()
        started = threading.Event()

        def paused(*args, **kw):
            if native:
                args[5]("session", native)
            started.set()
            args[6].wait(5)
            raise InterruptedError("取消")

        self.service.runner = paused
        flow = self.api("POST", "/workflow/runs", dict(request_id="before"))
        self.assertTrue(started.wait(3))
        url = "/workflow/runs/" + str(flow["id"])
        self.api("POST", url + "/actions", dict(action="pause", request_id="pause", entry_id=flow["current_entry_id"]))
        self.wait(lambda _: self.api("GET", url)["status"] == "waiting_human")
        self.service.runner = self.run_turn
        file = self.api("POST", "/attachments?name=scope.md", b"notes", content_type="text/markdown")
        self.contact("兼容新格式", dict(action="resume_workflow"), attachment_ids=[file["id"]])
        self.assertTrue(self.receipts[-1]["ok"])
        self.wait(lambda _: self.api("GET", url)["status"] == "completed")
        self.assertEqual(self.receipts[-1]["entry_id"], flow["current_entry_id"])
        self.assertIn("兼容新格式", self.calls[0][2])
        self.assertIn("scope.md", self.calls[0][2])
        with self.service.condition:
            ids = [r[0] for r in self.service.db.execute("SELECT chat_id FROM runs WHERE participant_id='gpt'")]
        self.assertEqual(len(set(ids)), 1)

    def test_live_contact_can_supplement_without_becoming_the_workflow_vote(self):
        self.save()
        self.api("POST", "/coordination", dict(action="liaison_edit", seat="gpt", enabled=True))
        ready, proceed = threading.Event(), threading.Event()
        self.addCleanup(proceed.set)
        inserted = []

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kwargs):
            if role == "single" and not inserted:
                with notify.steering() as window:
                    ready.set()
                    proceed.wait(5)
                    inserted.append(window.take())
                    window.settle("accepted")
                cmd = dict(action="supplement", question_id=seq, text="保留分页")
                return "[[COORDINATE " + json.dumps(cmd) + "]]", "same-writer"
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kwargs)

        self.service.runner = worker
        flow = self.api("POST", "/workflow/runs", dict(request_id="before"))
        self.assertTrue(ready.wait(3))
        seq = self.send("团队也要保留这个", task="liaison")["seq"]
        proceed.set()
        snap = self.wait(lambda s: any(e["event_type"] == "liaison_dispatch" for e in s["events"]))
        self.assertIn("supplement", inserted[0])
        self.assertNotIn("本轮允许你直接修改代码", inserted[0])
        self.assertIn(f'"question_id":{seq}', inserted[0])
        self.wait(lambda _: self.api("GET", "/workflow/runs")["runs"][0]["status"] == "completed")
        self.assertEqual(len(self.api("GET", "/workflow/runs")["runs"]), 1)
        self.assertEqual(
            [e["text"] for e in snap["events"] if e["event_type"] == "user_interjection"][0].count("保留分页"), 1
        )
        self.assertEqual(self.api("GET", f"/workflow/runs/{flow['id']}")["entries"][0]["outcome"], "completed")

    def test_inbox_review_and_task_have_different_receipts(self):
        self.contact("提醒一下", dict(action="send_message", target="claude", text="后续核对变更"))
        self.assertEqual(self.receipts[-1]["status"], "pending")
        self.assertFalse(self.calls)
        self.contact("请他复核", dict(action="request_review", target="claude", text="核对兼容性"))
        self.wait(lambda _: self.calls)
        self.assertIn("请审查并说明依据", self.calls[0][2])
        self.assertEqual(self.receipts[-1]["status"], "queued")
        self.contact("看下任务清单", dict(action="list_tasks"))
        self.assertIn(self.receipts[-2]["run_id"], [r["id"] for r in self.receipts[-1]["runs"]])

    def test_separate_steered_reply_can_leave_a_note_without_replacing_vote(self):
        self.save()
        ready, proceed = threading.Event(), threading.Event()
        self.addCleanup(proceed.set)

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kwargs):
            if role == "single":
                with notify.steering() as window:
                    ready.set()
                    proceed.wait(5)
                    self.assertIn("question_id", window.take())
                    cmd = dict(action="send_message", target="gemini", question_id=seq, text="说明兼容性")
                    window.settle("accepted", "[[COORDINATE " + json.dumps(cmd) + "]]")
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kwargs)

        self.service.runner = worker
        self.api("POST", "/workflow/runs", dict(request_id="live"))
        self.assertTrue(ready.wait(3))
        seq = self.send("也把要求告诉另一位", task="liaison")["seq"]
        proceed.set()
        snap = self.wait(lambda _: self.api("GET", "/workflow/runs")["runs"][0]["status"] == "completed")
        replies = [e for e in snap["events"] if e["event_type"] == "liaison_reply"]
        self.assertIn("传递消息 @gemini", replies[0]["text"])
        self.assertEqual(len([e for e in snap["events"] if e["event_type"] == "agent_request"]), 1)
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])

    def test_explicit_assignment_can_write_on_approved_basic_task_without_advancing_it(self):
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.send("定稿任务")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", dict(scope="backend", start=False))
        self.wait(lambda s: s["room"]["phase"] == "ready")
        self.contact("安排单独处理", dict(action="assign_task", target="gemini", task="write", text="指定写入样例"))
        self.assertTrue(self.receipts[-1]["ok"])
        job = self.receipts[-1]["run_id"]
        snap = self.wait(lambda s: any(r["id"] == job and r["status"] == "completed" for r in s["runs"]))
        self.assertEqual(snap["room"]["phase"], "ready")
        self.assertEqual(self.calls[-1][:2], ("gemini", "single"))

    def test_basic_group_without_canvas_uses_configured_members(self):
        self.api("PATCH", "/discussion", dict(order=["gemini", "gpt"], mode="parallel", manual_approval=True))
        self.contact("着手落实", dict(action="start_workflow"))
        self.assertEqual(self.receipts[0]["status"], "discussing")
        self.wait(lambda _: sum(r[1] == "idea" for r in self.calls) == 2)
        self.assertEqual({r[0] for r in self.calls if r[1] == "idea"}, {"gpt", "gemini"})

    def test_failed_launch_rolls_back_new_public_event(self):
        broken = graph()
        broken["edges"].pop(0)
        self.save(broken)
        self.contact("检查失败回滚", dict(action="start_workflow"))
        self.assertIn("error", self.receipts[0])
        snap = self.service.snapshot(self.rid)
        self.assertFalse(any(e["event_type"] in ("user_prompt", "liaison_dispatch") for e in snap["events"]))
