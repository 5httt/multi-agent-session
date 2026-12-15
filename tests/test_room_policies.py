import threading
import unittest

from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture
from tests.test_workbench_media import GIF


class RoomPoliciesTests(FrameworkFixture, unittest.TestCase):
    def test_round_limit_contract_and_finite_bounds(self):
        self.assertIsNone(self.api("GET", "/discussion")["max_rounds"])
        for limit in (10, None, 1):
            self.api("PATCH", "/discussion", dict(max_rounds=limit))
            self.api("PATCH", "/discussion", dict(manual_approval=True))
            self.assertEqual(self.api("GET", "/discussion")["max_rounds"], limit)
        for invalid in (0, -1, 11, 999, True, "3", 1.5):
            with self.subTest(invalid=invalid), self.assertRaises(ApiError):
                self.api("PATCH", "/discussion", dict(max_rounds=invalid))
        self.assertEqual(self.api("GET", "/discussion")["max_rounds"], 1)

    def test_remove_limit_during_last_round_then_judge_reaches_consensus(self):
        self.api("PATCH", "/discussion", dict(order=["gpt"], max_rounds=1,
                 consensus_policy="synthesizer_decides", manual_approval=True))
        entered, resume = threading.Event(), threading.Event()
        decisions = []

        def runner(actor, role, prompt, *args, **options):
            if role == "idea":
                entered.set()
                resume.wait(5)
            if role == "judge":
                decisions.append(role)
                return ("裁判意见\n[[STANCE:agree]]" if len(decisions) == 11 else "请修订\n[[STANCE:refine]]"), None
            return self.run_turn(actor, role, prompt, *args, **options)

        self.service.runner = runner
        self.send("讨论到裁判同意为止")
        try:
            self.assertTrue(entered.wait(3))
            self.api("PATCH", "/discussion", dict(max_rounds=None))
        finally:
            resume.set()
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertEqual([e["round_no"] for e in snap["events"] if e["event_type"] == "round_started"],
                         list(range(1, 12)))
        self.assertEqual(len(decisions), 11)
        self.assertEqual(sum(r["role"] == "summary" for r in snap["runs"]), 1)

    def test_disabled_question_during_summary_still_yields_the_real_proposal(self):
        self.api("PATCH", "/discussion", {"manual_approval":True, "max_rounds":1})
        attempts = []
        def runner(actor, role, prompt, *args, **kw):
            if role == "summary":
                attempts.append(prompt)
                if len(attempts) == 1:
                    return "输出尺寸由谁确定？\n[[ASK_USER]]", None
            return self.run_turn(actor, role, prompt, *args, **kw)
        self.service.runner = runner
        self.send("生成服务端接口方案")
        self.wait(lambda s:s["room"]["phase"] == "awaiting_approval")
        prop, = self.api("GET", "/proposals")["proposals"]
        self.assertEqual(len(attempts), 2)
        self.assertIn("完整汇总", attempts[1])
        self.assertIn("实现接口", str(prop["sections"]["consensus"]))
        self.assertIn("输出尺寸", str(prop["sections"]["questions"]))

    def test_shared_question_answer_reaches_both_original_participants_once(self):
        self.api("PATCH", "/discussion", dict(allow_discussion_questions=True, mode="parallel",
                 order=["gemini","gpt"], manual_approval=True, max_rounds=1))
        resumed = []
        def runner(actor, role, prompt, *args, **options):
            if role == "idea":
                if "选用蓝色" not in prompt:
                    return "采用哪种颜色？\n[[ASK_USER]]", None
                resumed.append(actor)
            return self.run_turn(actor, role, prompt, *args, **options)
        self.service.runner = runner
        self.send("设计配色")
        snap = self.wait(lambda s: sum(r["status"] == "waiting_user" for r in s["runs"]) == 2)
        q = next(e for e in snap["events"] if e["event_type"] == "agent_question")
        url = f"/participants/{q['actor']}/questions/{q['id']}/answer"
        result = self.api("POST", url, {"text":"选用蓝色"})
        self.assertEqual(len(result["run_ids"]), 2)
        self.assertEqual(self.api("POST", url, {"text":"选用蓝色"})["seq"], result["seq"])
        self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.assertCountEqual(resumed, ["gemini","gpt"])

    def test_classic_discussion_replacement_continues_in_the_original_role(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"discussion":["claude","gpt"]}))
        project = self.root / "legacy_workspace"
        project.mkdir()
        with self.service.tx() as db:
            db.execute("UPDATE chats SET legacy_dir=? WHERE room_id=? AND actor='gemini'", (str(project), self.rid))
        seen = []
        def runner(actor, role, *args, **options):
            seen.append((actor, role))
            if role == "intake":
                self.assertEqual(args[2], project)
                if actor != "gpt":
                    raise RuntimeError("HTTP 503 Service Unavailable")
                return "草案\n[[PLAN_READY]]", None
            if role == "debate":
                return "评议", None
            if role == "synthesis":
                return "定稿\n[[SCOPE:BACKEND]]\n[[CONSENSUS]]", None
            return self.run_turn(actor, role, *args, **options)
        self.service.runner = runner
        self.service.post(self.rid, {"text":"实现后台", "client_request_id":"classic-takeover"})
        done = self.wait(lambda s:s["room"]["phase"] == "done")
        self.assertFalse(done["room"]["discussion_configured"])
        self.assertEqual(seen[:4], [("gemini","intake"),("claude","intake"),("gpt","intake"),("claude","debate")])
        self.assertEqual(sum(e["event_type"] == "member_takeover" for e in done["events"]), 2)

    def test_exhausted_classic_candidates_wait_and_continue_the_last_actual_seat(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"discussion":["claude"]}))
        attempts = []
        def runner(actor, role, *args, **options):
            attempts.append((actor, role))
            if len(attempts) <= 2:
                raise RuntimeError("HTTP 429")
            return "收到补充", None
        self.service.runner = runner
        self.service.post(self.rid, {"text":"讨论接口","client_id":"start"})
        stopped = self.wait(lambda s:len(s["runs"]) == 2 and s["runs"][-1]["status"] == "failed")
        self.assertEqual(stopped["room"]["phase"], "paused")
        self.service.post(self.rid, {"text":"先补充条件","client_id":"extra"})
        self.assertEqual(len(self.service.snapshot(self.rid)["runs"]), 2)
        self.service.post(self.rid, {"text":"继续","client_id":"continue"})
        self.wait(lambda s:len(s["runs"]) == 3 and s["runs"][-1]["status"] == "completed")
        self.assertEqual(attempts, [("gemini","intake"),("claude","intake"),("claude","intake")])

    def test_trace_auto_contract_and_global_pause_waits_for_writer_exit(self):
        self.api("PATCH", "/discussion", dict(max_rounds=1, auto_takeover=True, fallback_seats={"backend":["gemini"]}))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(actor, role, *args, **kw):
            if role == "backend":
                entered.set()
                release.wait(3)
                raise RuntimeError("HTTP 429")
            return self.run_turn(actor, role, *args, **kw)
        self.service.runner = runner
        self.send("做后端")
        self.assertTrue(entered.wait(3))
        try:
            self.assertEqual(self.api("POST", "/pause")["pause_state"], "stopping")
            trace = self.api("GET", "/execution/trace")
            self.assertEqual([n["kind"] for n in trace["nodes"]], ["proposal","contract","run","delivery"])
            self.assertEqual(trace["nodes"][1]["decision_mode"], "automatic")
            self.assertEqual(trace["nodes"][-1]["status"], "pending")
        finally:
            release.set()
        self.wait(lambda s:s["room"]["phase"] == "paused")
        self.assertEqual(self.api("GET", "/execution/trace")["pause_state"], "paused")
        self.assertFalse(any(e["event_type"] == "member_takeover" for e in self.service.snapshot(self.rid)["events"]))
    def test_quota_handoff_keeps_partial_work_and_security_denial_stops_chain(self):
        self.use_http()
        aid = self.api("POST", "/attachments?name=a.gif", GIF, content_type="image/gif")["id"]
        self.api("PATCH", "/participants/gemini", {"overrides":{"permissions":"workspace_terminal"}})
        self.api("PATCH", "/discussion", dict(max_rounds=1, auto_takeover=True,
                 fallback_seats={"backend":["gemini","claude"]}))
        exited = threading.Event()
        attempts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            if role != "backend":
                return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)
            attempts.append(actor)
            self.assertFalse(options["settings"].get("input_images"))
            self.assertIn(aid, prompt)
            if actor == "gpt":
                try:
                    (cwd / "part.txt").write_text("partial", "utf8")
                    raise RuntimeError("HTTP 429 quota exhausted")
                finally:
                    exited.set()
            self.assertTrue(exited.is_set())
            self.assertEqual((cwd / "part.txt").read_text("utf8"), "partial")
            self.assertNotIn("permission", options["settings"])
            self.assertIn("接替 @gpt", prompt)
            raise RuntimeError("安全策略拒绝；HTTP 429")
        self.service.runner = runner
        self.send("实现接口", attachment_ids=[aid])
        snap = self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertEqual(attempts, ["gpt","gemini"])
        first, second = [r for r in snap["runs"] if r["role"] == "backend"]
        self.assertEqual((second["source_id"],second["retry_of"]), (first["source_id"],first["id"]))
    def test_disabling_questions_defers_one_shared_question_and_finishes_same_round(self):
        self.assertFalse(self.api("GET", "/discussion")["allow_discussion_questions"])
        self.api("PATCH", "/discussion", dict(allow_discussion_questions=True, order=["gemini","gpt"],
                 mode="parallel", max_rounds=1, manual_approval=True))
        def runner(actor, role, *args, **opts):
            if role == "idea":
                return "交付 PNG 还是 SVG？\n[[ASK_USER]]", None
            return self.run_turn(actor, role, *args, **opts)
        self.service.runner = runner
        self.send("图像导出")
        snap = self.wait(lambda s: sum(r["status"] == "waiting_user" for r in s["runs"]) == 2)
        self.assertEqual(sum(e["event_type"] == "agent_question" for e in snap["events"]), 1)
        self.api("PATCH", "/discussion", {"allow_discussion_questions":False})
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        proposal, = self.api("GET", "/proposals")["proposals"]
        self.assertIn("交付 PNG 还是 SVG", str(proposal["sections"]["questions"]))
        self.assertFalse(any(e["event_type"] == "question_answer" for e in snap["events"]))
