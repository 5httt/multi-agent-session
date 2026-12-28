"""Run the shipped presets through the normal chat API with deterministic local replies."""

import json
import unittest
import uuid

from backend.framework import DEFAULT
from backend.projects import worktree_runs
from backend.workbench import ApiError
from backend.workflow_presets import bind_seats, builtin_templates
from tests.test_framework import FrameworkFixture
from tests.test_workflows import review_details


AGREE = dict(outcome="agree", proposal_version=1)
DONE = dict(outcome="completed")
PASS = dict(outcome="approved", completion=review_details())
REVISE = dict(outcome="changes_requested", handoff="补测空值")


class PresetTests(FrameworkFixture, unittest.TestCase):
    def test_preset_tasks_are_explicit_and_old_previews_cannot_overwrite_the_room(self):
        before = self.api("GET", "/workflow")
        for key, item in builtin_templates().items():
            with self.subTest(key=key):
                previous = 2 if key in (
                    "discussion_implement", "quick_rework", "approved_delivery", "fullstack_delivery",
                    "parallel_delivery", "release_check", "debate_verdict", "paper_revision",
                    "source_check", "data_analysis", "meeting_minutes",
                ) else 1
                self.assertGreater(item["revision"], previous)
                with self.assertRaises(ApiError) as rejected:
                    self.api("POST", "/workflow/apply",
                             dict(workflow_id=key, workflow_revision=previous, revision=before["revision"]))
                self.assertEqual(rejected.exception.code, 409)
                for node in item["graph"]["nodes"]:
                    if "module" in node:
                        self.assertTrue(node.get("task", "").strip(), (key, node["id"]))
                        self.assertNotRegex(node["task"] + node.get("prompt", ""), r"(?i)@[\w-]+|gpt|claude|gemini|codex")
        self.assertEqual(self.api("GET", "/workflow"), before)

    def test_every_review_can_return_to_an_upstream_step(self):
        for key, item in builtin_templates().items():
            with self.subTest(key=key):
                graph = item["graph"]
                for node in graph["nodes"]:
                    if node.get("mode") == "review_panel" or node.get("module") in ("review", "quick_review"):
                        self.assertEqual(node.get("route_policy", "reviewer"), "reviewer")
                        self.assertIsNone(node.get("route_agent"))
                if key == "direct_edit":
                    self.assertEqual(len(graph["nodes"]), 3)
                    continue
                returns = [e for e in graph["edges"] if e.get("loop") and e["outcome"] != "stage_passed"]
                self.assertTrue(returns)
                for edge in returns:
                    self.assertNotIn(edge["target"], (None, "start", "end", edge["source"]))
                if key != "plan_decision":
                    self.assertTrue(any(e["outcome"] == "changes_requested" for e in returns))

    def test_implementation_and_review_receive_distinct_acceptance_instructions(self):
        run = self.start("implement_review", DONE, PASS)
        self.check(run, "implement review")
        self.assertIn("实际结果", self.calls[0][2])
        self.assertIn("工作汇报", self.calls[0][2])
        self.assertEqual(len(self.calls), 2)
        self.assertIn("非阻塞建议", self.calls[1][2])
        self.assertIn("实现与验证", self.calls[0][2])
        self.assertIn("独立审查", self.calls[1][2])
        self.assertNotIn("实现与验证", self.calls[1][2])
        self.assertNotIn("阶段通过", self.nodes["review"]["task"])

    def test_single_seat_parallel_fallback_also_works_before_saving_the_draft(self):
        graph = builtin_templates()["parallel_delivery"]["graph"]
        bind_seats(graph, ["gpt"], DEFAULT)
        step = next(n for n in graph["nodes"] if n["id"] == "parallel")
        self.assertEqual((step["module"], step["agents"]), ("implement", ["gpt"]))
        self.assertNotIn("agent_overrides", step)

    def group(self, *seats):
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        self.rid = self.service.workbench.group_chats(pid, dict(agent_ids=list(seats)))["id"]
        self.base = "/api/chats/" + self.rid

    def apply(self, key, revision=0):
        result = self.api("POST", "/workflow/apply", dict(workflow_id=key, revision=revision))
        self.assertFalse(result["unbound_nodes"])
        checked = self.api("POST", "/workflow/validate")
        self.assertTrue(checked["valid"], checked["errors"])
        return {node["id"]: node for node in result["graph"]["nodes"]}

    def test_catalog_binds_every_preset_without_mutating_saved_graphs(self):
        catalog = self.service.framework.route("GET", "/api/workflows", {})[1]["workflows"]
        self.assertEqual(len(catalog), 18)
        self.assertEqual({p["category"] for p in catalog}, {"开发", "修复", "决策", "优化", "交付", "测试", "写作", "调研", "分析"})
        for seats in (["gpt"], ["gemini", "gpt"], ["claude", "gemini", "gpt"]):
            self.group(*seats)
            for revision, item in enumerate(catalog):
                with self.subTest(seats=seats, key=item["id"]):
                    nodes = self.apply(item["id"], revision)
                    self.assertEqual(len(nodes), item["node_count"])
                    for node in nodes.values():
                        self.assertLessEqual(set(node.get("agents", [])), set(seats))
                    if "parallel" in nodes:
                        parallel = nodes["parallel"]
                        self.assertEqual(len(parallel["agents"]), min(2, len(seats)))
                        self.assertEqual(parallel["module"], "implement" if len(seats) == 1 else "parallel_implement")
                    saved = self.service.framework.route("GET", "/api/workflows/" + item["id"], {})[1]["graph"]
                    self.assertFalse(any(n.get("agents") for n in saved["nodes"]))

    def start(self, key, *votes, seats=("gpt",)):
        self.group(*seats)
        self.nodes = self.apply(key)
        script = iter(votes)

        def reply(actor, role, prompt, native, cwd, *args, **options):
            self.calls.append((actor, role, prompt, cwd))
            result = next(script)
            if role == "worktree":
                (cwd / f"{actor}.txt").write_text(result.get("reason", "实现或补测"), "utf8")
            if key == "direct_edit" and role == "single" and result == DONE:
                (cwd / "main.py").write_text("print(42)\n", "utf8")
            return "核查记录\n[[WORKFLOW_RESULT " + json.dumps(result) + "]]", native or str(uuid.uuid4())

        self.service.runner = reply
        run = self.api("POST", "/workflow/runs", dict(request_id=key, revision=1, input="导出 CSV"))
        self.path = f'/workflow/runs/{run["id"]}'
        return self.settled()

    def settled(self):
        self.wait(lambda _: self.api("GET", self.path)["status"] not in ("running", "stopping"))
        return self.api("GET", self.path)

    def action(self, state, name="select", **kwargs):
        self.api("POST", self.path + "/actions", dict(action=name, request_id=uuid.uuid4().hex,
                 entry_id=state["current_entry_id"], **kwargs))
        return self.settled()

    def check(self, state, expected, status="completed"):
        self.assertEqual(state["status"], status, state["error"])
        self.assertEqual([entry["node_id"] for entry in state["entries"]], expected.split())
        if status == "completed":
            self.assertTrue(state["completion"])

    def test_decision_rejection_reopens_discussion_with_note_and_never_writes(self):
        run = self.start("plan_decision", AGREE, AGREE)
        self.check(run, "discussion approval", "waiting_human")
        run = self.action(run, outcome="rejected", note="需要支持分号")
        self.check(run, "discussion approval discussion approval", "waiting_human")
        self.assertIn("需要支持分号", self.calls[1][2])
        self.check(self.action(run, outcome="approved"), "discussion approval discussion approval")
        self.assertEqual(len(self.calls), 2)

    def test_stage_passes_route_to_meeting_or_implementation_before_final_approval(self):
        run = self.start("discussion_implement", AGREE, AGREE, DONE,
                         dict(outcome="stage_passed", edge_id="next_stage", handoff="讨论第二阶段数据格式"),
                         AGREE, AGREE, DONE, dict(edge_id="next_implement", handoff="按已定格式导出第三阶段"),
                         DONE, PASS, seats=("gemini", "gpt"))
        self.check(run, "discussion implement review discussion_2 implement review implement review")
        self.assertEqual([e["outcome"] for e in run["entries"] if e["node_id"] == "review"],
                         ["stage_passed", "stage_passed", "approved"])
        for entry in run["entries"]:
            if entry["node_id"] == "review":
                self.assertEqual([i["node_id"] for i in entry["inputs"]], ["discussion", "implement"])
                self.assertEqual(entry["inputs"][0]["entry_id"], run["entries"][0]["id"])
        self.assertEqual(run["entries"][3]["members"], ["gemini", "gpt"])
        self.assertIn("讨论第二阶段数据格式", self.calls[4][2])
        self.assertIn("按已定格式导出第三阶段", self.calls[-2][2])
        self.assertIn("阶段通过", self.nodes["review"]["task"])
        self.assertIn("全部通过", self.nodes["review"]["task"])
        self.assertIn(self.nodes["review"]["task"], self.calls[3][2])
        self.assertIn("不重议", self.calls[4][2])
        self.assertEqual(run["loop_counts"], {"next_stage": 1, "next_implement": 1})
        self.assertEqual(len(run["completion"]["reviews"]), 1)
        self.assertEqual([(r["stage"], r["entry_id"]) for r in run["completion"]["work_reports"]],
                         [(1, run["entries"][1]["id"]), (2, run["entries"][4]["id"]), (3, run["entries"][6]["id"])])

    def test_quick_review_can_pause_after_advancing_without_counting_a_repair(self):
        run = self.start("quick_rework", AGREE, DONE, dict(edge_id="next_implement"), DONE,
                         dict(edge_id="needs_human", reason="请确认交付范围"))
        self.check(run, "discussion implement review implement review", "waiting_human")
        self.assertEqual(run["entries"][-1]["route_state"], "paused")
        self.assertIn("请确认交付范围", run["wait_reason"]["message"])
        self.assertIn("一轮", self.nodes["discussion_2"]["task"])
        self.assertIn("阶段通过", self.nodes["review"]["task"])
        self.assertIn("全部通过", self.nodes["review"]["task"])
        self.assertEqual(run["loop_counts"], {"next_implement": 1})
        self.assertNotIn("completion", run)

    def test_approved_delivery_waits_then_passes_human_note_to_writer_and_review(self):
        run = self.start("approved_delivery", AGREE, DONE, REVISE, DONE, PASS)
        self.check(run, "discussion approval", "waiting_human")
        self.assertEqual(len(self.calls), 1)
        run = self.action(run, outcome="approved", note="保留 UTF-8")
        self.check(run, "discussion approval implement review implement review")
        self.assertIn("保留 UTF-8", self.calls[1][2])
        self.assertIn("保留 UTF-8", self.calls[-1][2])
        self.assertIn("补测空值", self.calls[3][2])
        work = run["completion"]["work_reports"]
        self.assertEqual([r["entry_id"] for r in work], [run["entries"][4]["id"]])
        self.assertEqual(work[0]["text"], "核查记录")
        self.assertNotEqual(work[0]["event_id"], run["entries"][2]["event_id"])

    def test_changed_scope_requires_a_fresh_approval_before_implementation(self):
        conflict = dict(outcome="design_conflict", handoff="原授权不含导出个人字段，需重新定范围")
        run = self.start("approved_delivery", AGREE, DONE, conflict, AGREE, DONE, PASS)
        self.check(run, "discussion approval", "waiting_human")
        run = self.action(run, outcome="approved")
        self.check(run, "discussion approval implement review discussion approval", "waiting_human")
        self.assertIn(conflict["handoff"], self.calls[3][2])
        run = self.action(run, outcome="approved", note="只导出汇总")
        self.check(run, "discussion approval implement review discussion approval implement review")
        self.assertIn("只导出汇总", self.calls[4][2])

    def test_contract_or_partition_conflicts_reopen_only_the_relevant_plan(self):
        for key, work in (("parallel_delivery", "parallel"), ("fullstack_delivery", "backend frontend")):
            with self.subTest(key=key):
                self.calls.clear()
                conflict = dict(outcome="design_conflict", handoff="统一字段定义和归属")
                attempt = [AGREE, *([DONE] * len(work.split()))]
                run = self.start(key, *attempt, conflict, *attempt, PASS)
                self.check(run, f"discussion {work} review discussion {work} review")
                self.assertIn(conflict["handoff"], self.calls[len(attempt) + 1][2])
                self.assertEqual(run["entries"][-1]["inputs"][0]["entry_id"], run["entries"][len(attempt) + 1]["id"])

    def test_bugfix_refreshes_reproduction_evidence_only_for_wrong_case(self):
        run = self.start("bug_regression", DONE, DONE, DONE, dict(outcome="invalid_case"),
                         DONE, DONE, DONE, REVISE, DONE, PASS)
        self.check(run, "reproduce implement review reproduce implement review implement review")
        self.assertEqual(run["loop_counts"], {"reproduce-again": 1, "revise-implement": 1})
        self.assertEqual(run["entries"][-1]["inputs"][0]["entry_id"], run["entries"][3]["id"])

    def test_missing_input_and_incomparable_measurements_pause_without_automatic_approval(self):
        run = self.start("performance_check", DONE, dict(outcome="needs_input"), DONE, DONE, REVISE, DONE,
                         dict(outcome="incomparable"), PASS)
        self.check(run, "baseline", "waiting_human")
        self.assertEqual(run["entries"][0]["outcome"], "needs_input")
        run = self.action(run, "resume")
        self.check(run, "baseline implement review implement review", "waiting_human")
        self.assertEqual(run["entries"][-1]["outcome"], "incomparable")
        self.assertEqual(run["entries"][3]["inputs"][0]["entry_id"], run["entries"][0]["id"])
        self.check(self.action(run, "resume"), "baseline implement review implement review")

    def test_integration_rework_routes_to_exact_side(self):
        run = self.start("fullstack_delivery", AGREE, DONE, DONE, dict(edge_id="revise-frontend"), DONE,
                         dict(edge_id="revise-backend"), DONE, DONE, PASS)
        self.check(run, "discussion backend frontend review frontend review backend frontend review")
        self.assertEqual(run["loop_counts"], {"revise-frontend": 1, "revise-backend": 1})
        self.assertEqual([r["name"] for r in run["completion"]["work_reports"]], ["实现接口", "接入页面"])

    def test_parallel_preset_merges_two_real_worktrees_before_review(self):
        project = self.service.workspace(self.rid)
        worktree_runs.git(project, "init")
        (project / "base.txt").write_text("base\n", "utf8")
        worktree_runs.commit(project)
        run = self.start("parallel_delivery", AGREE, AGREE, DONE, DONE, PASS, seats=("gemini", "gpt"))
        self.check(run, "discussion parallel review")
        self.assertEqual(len({c[3] for c in self.calls if c[1] == "worktree"}), 2)
        jobs = self.nodes["parallel"]["agent_overrides"]
        for actor, role, prompt, _ in self.calls:
            if role == "worktree":
                self.assertIn(jobs[actor]["task"], prompt)
        self.assertEqual(len({job["task"] for job in jobs.values()}), 2)
        self.assertTrue(run["entries"][1]["merge_commit"])
        work = run["completion"]["work_reports"]
        self.assertEqual({r["agent"] for r in work}, {"gemini", "gpt"})
        self.assertEqual(len({r["event_id"] for r in work}), 2)
        self.assertTrue(all("工作汇报" in c[2] for c in self.calls if c[1] == "worktree"))
        self.assertEqual(run["completion"]["basis"], "panel")
        for actor in ("gemini", "gpt"):
            self.assertTrue((project / f"{actor}.txt").is_file())
        self.assertEqual(self.calls[-1][3], project)

    def test_single_seat_can_finish_parallel_template_without_git(self):
        run = self.start("parallel_delivery", AGREE, DONE, PASS)
        self.check(run, "discussion parallel review")
        self.assertFalse(any(c[1] == "worktree" for c in self.calls))
        self.assertNotIn("工作树", self.nodes["parallel"]["task"])

    def test_parallel_replan_merges_both_revisions_but_reports_only_the_last(self):
        project = self.service.workspace(self.rid)
        worktree_runs.git(project, "init")
        (project / "base.txt").write_text("base\n", "utf8")
        worktree_runs.commit(project)
        conflict = dict(outcome="design_conflict", handoff="重新确认文件归属")
        updated = dict(outcome="completed", reason="按新分工完成")
        run = self.start("parallel_delivery", AGREE, AGREE, DONE, DONE, conflict,
                         AGREE, AGREE, updated, updated, PASS, seats=("gemini", "gpt"))
        self.check(run, "discussion parallel review discussion parallel review")
        first, last = run["entries"][1], run["entries"][4]
        self.assertTrue(first["merge_commit"] and last["merge_commit"])
        self.assertNotEqual(first["merge_commit"], last["merge_commit"])
        self.assertEqual({(r["entry_id"], r["agent"]) for r in run["completion"]["work_reports"]},
                         {(last["id"], "gemini"), (last["id"], "gpt")})
        for actor in ("gemini", "gpt"):
            self.assertEqual((project / f"{actor}.txt").read_text("utf8"), updated["reason"])

    def test_documentation_can_be_returned_for_correction(self):
        run = self.start("docs_walkthrough", DONE, REVISE, DONE, PASS)
        self.check(run, "implement review implement review")
        self.assertIn("补测空值", self.calls[2][2])

    def test_release_blocks_on_missing_evidence_and_can_be_rechecked(self):
        blocker = dict(outcome="needs_human", reason="请提供签署的发布许可")
        run = self.start("release_check", DONE, DONE, REVISE, DONE, DONE, blocker, PASS)
        self.check(run, "inventory review inventory review", "waiting_human")
        self.assertIn("补测空值", self.calls[3][2])
        self.assertIn(blocker["reason"], run["wait_reason"]["message"])
        self.assertEqual(run["entries"][-1]["route_state"], "paused")
        self.assertNotIn("completion", run)
        self.check(self.action(run, "resume"), "inventory review inventory review")

    def test_debate_uses_distinct_sides_and_a_third_judge_if_available(self):
        for seats in (("gpt",), ("gemini", "gpt"), ("claude", "gemini", "gpt")):
            with self.subTest(seats=seats):
                self.calls.clear()
                run = self.start("debate_verdict", DONE, DONE, PASS, seats=seats)
                self.check(run, "affirmative negative review")
                self.assertEqual(len(self.calls), 3)
                self.assertEqual([call[1] for call in self.calls], ["single", "single", "review"])
                self.assertEqual(len({call[0] for call in self.calls}), len(seats))
                self.assertIn("正方", self.calls[0][2])
                self.assertIn("反方", self.calls[1][2])
                self.assertEqual([item["node_id"] for item in run["entries"][-1]["inputs"]], ["affirmative", "negative"])
                self.assertEqual(run["completion"]["basis"], "panel")
                if len(seats) == 1:
                    self.assertIn("单席", self.calls[2][2])

    def test_debate_respects_the_room_speaker_list_and_selected_reviewer(self):
        self.group("gemini", "gpt", "claude")
        self.api("PATCH", "/discussion", dict(order=["gemini", "gpt"], assignments={"review": "gemini"}))
        nodes = self.apply("debate_verdict")
        self.assertEqual([nodes[k]["agents"] for k in ("affirmative", "negative", "review")],
                         [["gemini"], ["gpt"], ["gemini"]])

    def test_text_presets_handoff_and_finish_in_chat_without_code_instructions(self):
        for key, steps, requirement in (
            ("paper_revision", "diagnose revise review", "不覆盖原稿"),
            ("source_check", "sources review", "不得编造"),
            ("data_analysis", "profile analyze review", "样本量"),
            ("meeting_minutes", "minutes review", "负责人"),
        ):
            with self.subTest(key=key):
                self.calls.clear()
                count = len(steps.split())
                run = self.start(key, *([DONE] * (count - 1)), PASS, seats=("gemini", "gpt"))
                self.check(run, steps)
                self.assertEqual(len(self.calls), count)
                self.assertEqual(run["completion"]["basis"], "panel")
                prompts = "\n".join(c[2] for c in self.calls)
                self.assertFalse(run["completion"].get("work_reports"))
                self.assertNotIn("工作汇报", prompts)
                self.assertIn(requirement, prompts)
                self.assertIn("材料核查", self.calls[0][2])
                self.assertIn("独立审查", self.calls[-1][2])
                self.assertNotIn("实现与验证", prompts)
                self.assertNotIn("复用本轮已通过的全量测试结果", prompts)
                self.assertNotIn("依据输入方案完成实现", prompts)
                self.assertTrue(all(self.nodes[k]["module"] == "inspect" for k in steps.split()))

    def test_read_only_rework_targets_the_defect_then_reviews_the_latest_revision(self):
        for key, first, last in (("debate_verdict", "affirmative", "negative"),
                                 ("paper_revision", "diagnose", "revise"),
                                 ("data_analysis", "profile", "analyze")):
            with self.subTest(key=key):
                self.calls.clear()
                basis = dict(outcome="revisit_basis", handoff="前提错误，重查原文第三段")
                correction = dict(outcome="changes_requested", handoff="只修正第七项")
                run = self.start(key, DONE, DONE, basis, DONE, DONE, correction, DONE, PASS,
                                 seats=("claude", "gemini", "gpt"))
                self.check(run, f"{first} {last} review {first} {last} review {last} review")
                self.assertIn(basis["handoff"], self.calls[3][2])
                self.assertIn(run["entries"][2]["id"], [v["entry_id"] for v in run["entries"][4]["inputs"]])
                self.assertIn(correction["handoff"], self.calls[6][2])
                self.assertEqual([v["entry_id"] for v in run["entries"][-1]["inputs"]],
                                 [run["entries"][i]["id"] for i in (3, 6)])
                self.assertEqual(sum(run["loop_counts"].values()), 2)
                self.assertEqual(len(run["completion"]["reviews"]), 1)

    def test_minutes_return_for_correction_then_stop_for_an_external_decision(self):
        reason = "请提供缺失的表决记录"
        run = self.start("meeting_minutes", DONE, REVISE, DONE, dict(outcome="needs_human", reason=reason), PASS)
        self.check(run, "minutes review minutes review", "waiting_human")
        self.assertIn(reason, run["wait_reason"]["message"])
        self.assertNotIn("completion", run)
        self.check(self.action(run, "resume"), "minutes review minutes review")

    def test_research_pauses_for_missing_material_then_retries_fixable_claims(self):
        run = self.start("source_check", dict(outcome="needs_input"), DONE, REVISE, DONE, PASS)
        self.check(run, "sources", "waiting_human")
        self.assertNotIn("completion", run)
        run = self.action(run, "resume")
        self.check(run, "sources review sources review")
        self.assertIn("补测空值", self.calls[3][2])

    def test_direct_edit_is_one_implementation_turn_without_a_discussion(self):
        run = self.start("direct_edit", DONE, seats=("gemini", "gpt"))
        self.check(run, "implement")
        self.assertEqual(self.nodes["implement"]["module"], "implement")
        self.assertEqual([call[1] for call in self.calls], ["single"])
        self.assertEqual(run["completion"]["basis"], "execution")
        self.assertEqual((self.service.workspace(self.rid) / "main.py").read_text("utf8"), "print(42)\n")

    def test_coverage_repairs_tests_but_pauses_for_product_defects(self):
        run = self.start("test_coverage", DONE, DONE, REVISE, DONE, dict(outcome="product_bug"), PASS,
                         seats=("gemini", "gpt"))
        self.check(run, "baseline tests review tests review", "waiting_human")
        self.assertIn("不改业务代码", self.calls[1][2])
        self.assertEqual(run["entries"][-1]["outcome"], "product_bug")
        self.assertNotIn("completion", run)
        self.check(self.action(run, "resume"), "baseline tests review tests review")
