"""Review rejection returns to the writing step of the frozen execution plan."""

import threading
import unittest
from urllib.error import HTTPError

from backend import framework
from backend.agents import drivers
from tests.test_framework import FrameworkFixture


class ReviewReworkTests(FrameworkFixture, unittest.TestCase):
    def test_serial_reviewer_checks_new_evidence_without_rerunning_the_task(self):
        from backend.projects.worktree_runs import git

        self.use_http()
        root = self.service.workspace(self.rid)
        git(root, "init", "-q")
        (root / ".gitignore").write_text(".logs/\n", "utf8")
        prompts = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            report = cwd / "reports" / "metrics.json"
            log = cwd / ".logs" / "case.csv"
            if role == "backend":
                for output in (report, log):
                    output.parent.mkdir()
                    output.write_text("1", "utf8")
            if role == "review":
                prompts.append((prompt, native))
                if len(prompts) == 1:
                    report.write_text("2", "utf8")
                    log.write_text("2", "utf8")
                    return "初次检查通过\n[[APPROVED]]", native or "review-session"
                return "已复核新报告\n[[APPROVED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(max_rounds=1, execution="serial", manual_approval=True))
        self.send("实现后端并复测。")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope":"backend"})
        snap = self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))
        self.assertEqual(snap["room"]["phase"], "done", snap["runs"][-1]["error"])
        first, second = prompts
        self.assertNotIn(".logs/case.csv", first[0])
        self.assertEqual(second[1], first[1] or "review-session")
        self.assertIn("reports/metrics.json", second[0])
        self.assertNotIn("实现后端并复测", second[0])
        self.assertEqual([r["role"] for r in snap["runs"] if r["role"] in ("backend", "review")],
                         ["backend", "review"])
        self.assertTrue(any(e["text"] == "已复核新报告" for e in snap["events"]))

    def rejected_plan(self, steps, scope):
        feedback = "开头证据。" * 700 + "第二项必须修复" + "结尾证据。" * 700
        reviewed = False

        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            nonlocal reviewed
            if role == "review" and not reviewed:
                reviewed = True
                return feedback + "\n[[CHANGES_REQUESTED]]", native
            if role in ("frontend", "single"):
                self.calls.append((actor, role, prompt, native))
                return "已核对\n[[IMPLEMENTED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)

        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1, steps=steps))
        self.send("按指定的实现与审查阶段交付")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        version = next(p["version"] for p in self.api("GET", "/proposals")["proposals"] if p["status"] == "pending")
        self.api("POST", f"/proposals/{version}/approve", {"scope": scope, "text": "已确认的原始方案"})
        snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertEqual(snap["runs"][-1]["role"], "review")
        self.assertTrue(snap["runs"][-1]["review_action_required"])
        return snap, feedback

    def test_rework_turn_overrides_survive_submission_and_are_scoped_and_idempotent(self):
        self.use_http()
        steps = [{"role": "backend", "seat": "gpt"}, {"role": "review", "seat": "claude"}]
        paused, _ = self.rejected_plan(steps, "backend")
        packet = dict(text="继续修改", client_request_id="rework-options", overrides={"model": "fixture", "effort": "high"})
        first = self.api("POST", "/messages", packet)
        self.assertEqual(first["seq"], self.api("POST", "/messages", packet)["seq"])
        with self.assertRaises(HTTPError) as changed:
            self.api("POST", "/messages", dict(packet, overrides={"model": "fixture", "effort": "low"}))
        self.assertEqual(changed.exception.code, 409)
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        writer, review = done["runs"][len(paused["runs"]):]
        self.assertEqual((writer["role"], writer["effort_requested"]), ("backend", "high"))
        self.assertNotEqual(review["effort_requested"], "high")

    def test_notes_and_direct_write_leave_the_pending_review_actionable(self):
        self.use_http()
        steps = [{"role": "backend", "seat": "gpt"}, {"role": "review", "seat": "claude"}]
        paused, _ = self.rejected_plan(steps, "backend")
        for text in ("修改后端", "重新讨论", "暂停", "@gpt 这只是记录"):
            receipt = self.send(text, mode="note")
            snap = self.service.snapshot(self.rid)
            e = next(e for e in snap["events"] if e["id"] == receipt["seq"])
            self.assertEqual(e["event_type"], "user_note")
            self.assertEqual(snap["room"]["review_decision"], paused["room"]["review_decision"])
        self.assertEqual(len(snap["runs"]), len(paused["runs"]))
        for visibility in ("directed", "public"):
            seq = self.send("单独核对文件", targets=["gpt"], task="write", visibility=visibility)["seq"]
            snap = self.wait(lambda s: any(r["source_id"] == seq and r["status"] == "completed" for r in s["runs"]))
            self.assertEqual(snap["room"]["phase"], "paused")
            self.assertEqual(snap["room"]["review_decision"], paused["room"]["review_decision"])
        # Reopen an older paused room whose directed run predates the scope marker.
        from backend import framework
        with self.service.tx() as db:
            db.execute("UPDATE runs SET params='{}' WHERE room_id=? AND role='single'", (self.rid,))
            framework.migrate(db)
        self.assertEqual(self.service.snapshot(self.rid)["room"]["review_decision"], paused["room"]["review_decision"])
        writer = self.service.runner
        self.service.runner = lambda *args, **kwargs: ("定向任务缺少完成标记", None)
        seq = self.send("单独再检查", targets=["gpt"], task="write")["seq"]
        failed = self.wait(lambda s: any(r["source_id"] == seq and r["status"] == "failed" for r in s["runs"]))
        self.service.runner = writer
        turn = failed["runs"][-1]
        self.api("POST", "/participants/gpt/retry", dict(run_id=turn["id"]))
        retried = self.wait(lambda s: any(r["retry_of"] == turn["id"] and r["status"] == "completed" for r in s["runs"]))
        self.assertEqual(retried["room"]["review_decision"], paused["room"]["review_decision"])
        self.send("继续修改")
        self.wait(lambda s: s["room"]["phase"] == "done")

    def test_rework_uses_reassigned_writer_even_after_original_seat_removed(self):
        self.use_http()
        self.api("POST", "/participants", dict(id="first-writer", agent_id="gpt"))
        steps = [{"role": "backend", "seat": "first-writer"}, {"role": "review", "seat": "claude"}]
        paused, _ = self.rejected_plan(steps, "backend")
        steps[0]["seat"] = "gemini"
        self.api("PATCH", "/discussion", dict(steps=steps))
        self.api("DELETE", "/participants/first-writer")
        self.send("继续修改")
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([r["participant_id"] for r in done["runs"][len(paused["runs"]):]], ["gemini", "claude"])

    def test_version_rejection_then_zero_change_rework_reviews_current_digest(self):
        self.use_http()
        review_count = 0
        prompts = []

        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            nonlocal review_count
            if role == "backend":
                prompts.append(prompt)
                if len(prompts) == 1:
                    (cwd / "result.txt").write_text("A", encoding="utf-8")
                return "已核对当前实现\n[[IMPLEMENTED]]", native
            if role == "review":
                review_count += 1
                if review_count <= 2:
                    (cwd / "result.txt").write_text(str(review_count), encoding="utf-8")
                return "审查席位同意\n[[APPROVED]]", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)

        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(max_rounds=1, steps=[
            dict(role="backend", seat="gpt"), dict(role="review", seat="claude")]))
        self.send("实现并检查结果文件")
        for size in (1, 2):
            self.wait(lambda s: s["room"]["phase"] == "paused" and review_count == size)
            self.send("继续修改")
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(len(prompts), 3)
        for prompt in prompts[1:]:
            self.assertIn("审查时工作目录版本已改变", prompt)
            self.assertIn("result.txt", prompt)
            self.assertIn("审查席位同意", prompt)

    def test_replacement_of_failed_rework_writer_keeps_its_review_reason(self):
        self.use_http()
        steps = [dict(role="backend", seat="gpt"), dict(role="review", seat="claude")]
        paused, _ = self.rejected_plan(steps, "backend")
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "backend" and actor == "gpt":
                raise RuntimeError("原席位运行失败")
            if role == "backend":
                prompts.append(prompt)
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        self.send("继续修改")
        failed = self.wait(lambda s: s["room"]["phase"] == "paused" and s["runs"][-1]["role"] == "backend")
        steps[0]["seat"] = "gemini"
        self.api("PATCH", "/discussion", dict(steps=steps))
        self.api("POST", "/participants/gpt/retry", {"run_id": failed["runs"][-1]["id"], "to": "gemini"})
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIn("工作台退回原因：" + paused["runs"][-1]["error"], prompts[0])

    def test_fullstack_drift_survives_manual_resume_and_intermediate_review(self):
        self.check_fullstack_drift(legacy=False)

    def test_saved_fullstack_version_rejection_resumes_after_upgrade(self):
        self.check_fullstack_drift(legacy=True)

    def check_fullstack_drift(self, *, legacy):
        self.use_http()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        stages = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role not in ("backend", "review", "frontend"):
                return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
            stages.append((actor, role, prompt))
            if role in ("backend", "frontend"):
                path = cwd / (role + ".txt")
                if not path.exists():
                    path.write_text("initial", encoding="utf8")
                elif role == "backend":
                    entered.set()
                    release.wait(5)
                return "核对实现\n[[IMPLEMENTED]]", native
            callback("read", "backend.txt")
            if actor == "gemini":
                callback("read", "frontend.txt")
                if len(stages) == 4:
                    for layer in ("backend", "frontend"):
                        (cwd / (layer + ".txt")).write_text("external", encoding="utf8")
            return "已核验\n[[APPROVED]]", native
        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=True, steps=[
            dict(role="backend", seat="gpt"), dict(role="review", seat="claude"),
            dict(role="frontend", seat="gpt"), dict(role="review", seat="gemini")]))
        self.send("分段实现和审查前后端")
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.api("POST", "/proposals/1/approve", {"scope": "fullstack"})
        snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        if legacy:
            with self.service.tx() as db:
                db.execute("UPDATE runs SET error='审查时工作目录版本已改变',params='{}' WHERE id=?",
                           (snap["runs"][-1]["id"],))
                db.execute("ALTER TABLE stage_files DROP COLUMN stage_no")
                framework.migrate(db)
        decision = self.service.snapshot(self.rid)["room"]["review_decision"]
        self.assertEqual(decision["actions"][0]["command"], "修改后端")
        self.send("继续修改")
        self.assertTrue(entered.wait(3))
        self.send("只讨论")
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "ready")
        self.send("开始开发")
        done = self.wait(lambda s: s["room"]["phase"] in ("done", "paused"))
        self.assertEqual(done["room"]["phase"], "done", done["runs"][-1]["error"])
        self.assertEqual([r for _, r, _ in stages], ["backend", "review", "frontend", "review"] * 2)
        self.assertIn("审查时工作目录版本已改变", stages[-2][2])

    def test_unconfirmed_writer_exit_blocks_rework_retry_and_direct_write(self):
        self.use_http()
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "backend":
                raise drivers.ProcessExitUnknown("无法核实旧任务已经退出")
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **opts)
        self.service.runner = runner
        self.api("PATCH", "/discussion", dict(max_rounds=1))
        self.send("实现后端接口")
        paused = self.wait(lambda s: any(r["status"] == "needs_review" for r in s["runs"]))
        run = paused["runs"][-1]
        for path, packet in [
            ("/messages", dict(text="修改后端", client_id="exit-rework")),
            ("/participants/" + run["participant_id"] + "/retry", dict(run_id=run["id"])),
            ("/messages", dict(text="核对并写入", client_id="exit-directed", task="write", targets=["gpt"])),
        ]:
            with self.subTest(path=path):
                with self.assertRaises(HTTPError) as err:
                    self.api("POST", path, packet)
                self.assertEqual(err.exception.code, 409)
        self.assertEqual(len(self.service.snapshot(self.rid)["runs"]), len(paused["runs"]))

    def test_fullstack_review_returns_to_nearest_writer_with_complete_feedback(self):
        self.use_http()
        steps = [{"role": "backend", "seat": "gemini"}, {"role": "frontend", "seat": "claude"},
                 {"role": "review", "seat": "gpt"}]
        paused, feedback = self.rejected_plan(steps, "fullstack")
        note = self.send("前端保留键盘操作")["seq"]
        self.send("继续修改")
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        rework, review = done["runs"][len(paused["runs"]):]
        self.assertEqual((rework["role"], rework["stage_no"], rework["participant_id"]), ("frontend", 1, "claude"))
        self.assertEqual((review["role"], review["stage_no"]), ("review", 2))
        self.assertEqual(done["room"]["contract_id"], paused["room"]["contract_id"])
        prompt = [p for _, role, p, _ in self.calls if role == "frontend"][-1]
        self.assertIn(feedback, prompt)
        self.assertIn("已确认的原始方案", prompt)
        self.assertIn("前端保留键盘操作", prompt)
        self.assertIn(note, rework["supplement_ids"])

    def test_explicit_backend_rework_keeps_full_review(self):
        steps = [{"role": "backend", "seat": "gemini"}, {"role": "review", "seat": "gpt"}]
        self.use_http()
        self.rejected_plan(steps, "backend")
        self.send("修改后端")
        self.wait(lambda s: s["room"]["phase"] == "done")
        prompt = [p for _, role, p, _ in self.calls if role == "backend"][-1]
        self.assertIn("第二项必须修复", prompt)

    def test_frontend_only_single_writer_can_rework_and_review_first_cannot(self):
        self.use_http()
        steps = [{"role": "single", "seat": "gpt"}, {"role": "review", "seat": "gemini"}]
        paused, _ = self.rejected_plan(steps, "frontend")
        self.send("继续修改")
        done = self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual([(r["role"], r["stage_no"]) for r in done["runs"][len(paused["runs"]):]],
                         [("single", 0), ("review", 1)])

        paused, _ = self.rejected_plan([steps[1], steps[0]], "frontend")
        run = paused["runs"][-1]
        actions = paused["room"]["review_decision"]["actions"]
        self.assertEqual([a["command"] for a in actions], ["重新讨论"])
        self.assertEqual((run["role"], run["stage_no"]), ("review", 0))
