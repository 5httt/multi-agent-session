"""Canvas parallel implementation through the room API and real temporary Git worktrees."""

import json
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from backend.agents import drivers
from backend.projects import worktree_runs
from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture
from tests.test_workflows import review_details


class ParallelWorkflowTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.project = self.service.workspace(self.rid)
        worktree_runs.git(self.project, "init")
        (self.project / "base.txt").write_text("base\n", "utf8")
        self.baseline = worktree_runs.commit(self.project)
        self.node = dict(id="build", module="implement", mode="worktree", agents=["gpt", "claude"],
                         agent_overrides={"gpt": {"task": "实现服务", "permissions": {"write": ["server"]}},
                                          "claude": {"task": "实现页面", "permissions": {"write": ["client"]}}})
        self.graph = {"nodes": [dict(id="start", kind="start"), self.node, dict(id="end", kind="end")],
                      "edges": [dict(id="s", source="start", outcome="next", target="build"),
                                dict(id="e", source="build", outcome="completed", target="end")]}

    def start(self):
        self.api("PUT", "/workflow", dict(revision=0, graph=self.graph))
        return self.api("POST", "/workflow/runs", dict(request_id="parallel"))["id"]

    def state(self, wid):
        return self.api("GET", f"/workflow/runs/{wid}")

    def until(self, wid, status):
        self.wait(lambda _: self.state(wid)["status"] == status)
        return self.state(wid)

    def action(self, wid, action, **options):
        return self.api("POST", f"/workflow/runs/{wid}/actions",
                        dict(action=action, request_id=uuid.uuid4().hex, entry_id=self.state(wid)["current_entry_id"], **options))

    def test_worktree_prompts_split_unassigned_files_in_active_seat_order(self):
        self.node.update(agents=["gemini", "gpt", "claude"], agent_overrides={"gpt": {"task": " "}},
                         task="遵守上游约定的 A/B 分工")
        prompts = {}

        def run(actor, role, prompt, native, cwd, *args, **opts):
            prompts[actor] = prompt
            (cwd / actor).write_text(actor)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        self.until(self.start(), "completed")
        for index, seat in enumerate(self.node["agents"], 1):
            prompt = prompts[seat]
            self.assertIn("并行执行。先对照分工", prompt)
            self.assertIn(f"你是第 {index}/3 席 @{seat}", prompt)
            self.assertIn("1. @gemini · 主实现与共享接口", prompt)
            self.assertIn("2. @gpt · 独立验收用例和复测", prompt)
            self.assertIn("3. @claude · 文档", prompt)
            self.assertIn("遵守上游约定的 A/B 分工", prompt)
            self.assertIn("仅在没有明确分工时", prompt)
            self.assertIn("看不到其他席位的改动", prompt)
            self.assertIn("不要修改同一文件", prompt)
            self.assertIn("合并后联调", prompt)

    def test_worktree_role_cards_do_not_leak_or_trigger_default_assignments(self):
        self.node["agent_overrides"] = {"gpt": {"role_card": "仅本人可见"}}
        brief = self.service.workflows.worktree_brief(self.node, {"gpt": {}, "claude": {}}, "claude")
        self.assertIn("你是第 2/2 席 @claude", brief)
        self.assertNotIn("仅本人可见", brief)
        self.assertNotIn("默认分工", brief)

    def test_merge_only_waits_for_actual_workers_after_exclusion(self):
        self.node.update(agents=["gpt", "claude", "gemini"], exclude_previous_writer=True)
        self.graph["nodes"].append(dict(id="first", module="implement", agents=["gpt"]))
        self.graph["edges"][0]["target"] = "first"
        self.graph["edges"].append(dict(id="assign", source="first", target="build", outcome="completed"))

        prompts = {}
        def turn(actor, role, prompt, native, cwd, *args, **opts):
            prompts[actor] = prompt
            if role == "worktree":
                (cwd / f"{actor}.txt").write_text(actor, "utf8")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = turn
        wid = self.start()
        self.wait(lambda _: len(self.state(wid)["entries"][-1]["votes"]) == 2)
        run = self.state(wid)
        self.assertEqual(run["entries"][-1]["members"], ["claude", "gemini"])
        self.assertIn("你是第 1/2 席 @claude", prompts["claude"])
        self.assertIn("1. @claude · 实现页面", prompts["gemini"])
        self.assertNotIn("实现服务", prompts["gemini"])
        self.assertNotIn("默认分工", prompts["gemini"])
        self.assertNotIn("并行分工", prompts["gpt"])
        self.assertEqual(run["status"], "completed")
        self.assertTrue(run["entries"][-1]["merge_commit"])

    def test_external_reviewer_gets_merged_tree_once_and_retries_only_the_route(self):
        self.node["route_agent"] = "gemini"
        self.graph["nodes"].append(dict(id="confirm", mode="human", outputs=["completed"]))
        self.graph["edges"].extend([dict(id="ask", source="build", target="confirm", outcome="completed"),
                                    dict(id="end-confirm", source="confirm", target="end", outcome="completed")])
        calls = []
        def turn(actor, role, prompt, native, cwd, *args, **opts):
            calls.append((actor, role, prompt))
            if role == "worktree":
                (cwd / f"{actor}.txt").write_text(actor)
                return f"report-{actor}" + '\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
            if sum(r == "review" for _, r, _ in calls) == 1:
                raise RuntimeError("review offline")
            self.assertEqual(cwd, self.project)
            for worker in ("claude", "gpt"):
                self.assertTrue((cwd / f"{worker}.txt").exists())
                self.assertIn(f"report-{worker}", prompt)
            return '需要确认\n[[WORKFLOW_RESULT {"edge_id":"ask"}]]', str(uuid.uuid4())

        self.service.runner = turn
        wid = self.start()
        held = self.until(wid, "waiting_human")["entries"][0]
        self.assertTrue(held["reviewing"])
        self.assertEqual(len(held["tasks"]), 2)
        self.assertTrue(held["merge_commit"])
        self.assertIn(held["merge_commit"], calls[-1][2])
        self.action(wid, "resume")
        state = self.until(wid, "waiting_human")
        self.assertEqual(len(calls), 4)
        self.assertEqual([actor for actor, role, _ in calls if role == "review"], ["gemini", "gemini"])
        self.assertEqual(len(state["entries"]), 2, state["error"])
        build, gate = state["entries"]
        self.assertEqual((build["edge_id"], build["route_voters"]), ("ask", ["gemini"]))
        self.assertEqual(build["merge_commit"], held["merge_commit"])
        self.assertEqual(gate["mode"], "human")
        self.assertEqual(len(build["tasks"]), 2)

    def test_designated_worker_routes_only_after_all_tips_were_merged(self):
        self.node.update(route_policy="designated", route_agent="claude")
        self.graph["nodes"].append(dict(id="verify", module="implement", agents=["gemini"]))
        self.graph["edges"].extend([dict(id="check", source="build", target="verify", outcome="completed"),
                                    dict(id="finish", source="verify", target="end", outcome="completed")])
        release = threading.Event()
        self.addCleanup(release.set)
        seen = []

        def turn(actor, role, prompt, native, cwd, *args, **opts):
            if role == "worktree":
                (cwd / f"{actor}.txt").write_text(actor, encoding="utf8")
                if actor == "gpt":
                    release.wait(10)
                choice = "check" if actor == "claude" else "e"
            else:
                seen.append((actor, (cwd / "claude.txt").exists(), (cwd / "gpt.txt").exists()))
                choice = "finish"
            return "已处理\n[[WORKFLOW_RESULT " + json.dumps(dict(edge_id=choice)) + "]]", str(uuid.uuid4())

        self.service.runner = turn
        wid = self.start()
        self.wait(lambda _: len(self.state(wid)["entries"][0]["votes"]) == 1)
        running = self.state(wid)
        self.assertEqual((running["status"], len(running["entries"])), ("running", 1))
        self.assertIsNone(running["entries"][0]["edge_id"])
        self.assertIsNone(running["entries"][0]["merge_commit"])
        self.assertEqual(seen, [])
        release.set()
        done = self.until(wid, "completed")
        self.assertEqual(seen, [("gemini", True, True)])
        self.assertTrue(done["entries"][0]["merge_commit"])
        self.assertEqual([entry["edge_id"] for entry in done["entries"]], ["check", "finish"])

    def test_group_send_uses_saved_gpt_and_gemini_worktrees_despite_serial_settings(self):
        self.api("PATCH", "/discussion", dict(execution="serial"))
        self.node["agents"] = ["gpt", "gemini"]
        overrides = self.node["agent_overrides"]
        overrides["gemini"] = overrides.pop("claude")
        self.api("PUT", "/workflow", dict(revision=0, graph=self.graph))
        both = threading.Barrier(2)
        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append((actor, role, cwd))
            both.wait(5)
            (cwd / actor).write_text(actor)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        sent = self.send("两席同时开始")
        entry, = self.until(sent["workflow_run_id"], "completed")["entries"]
        review = entry["merge_review"]
        self.assertEqual((review["state"], review["current"]), ("published", entry["base_commit"]))
        self.assertTrue(review["key"].startswith("merge-"))
        self.assertTrue(review["can_restore"])
        self.assertEqual(review["merged"], entry["merge_commit"])
        self.assertIsNone(review.get("task_id"))
        self.assertIsNone(review.get("deadline_ms"))
        self.assertCountEqual([c[:2] for c in self.calls], [("gpt", "worktree"), ("gemini", "worktree")])
        self.assertEqual(len({c[2] for c in self.calls}), 2)
        for actor in ("gpt", "gemini"):
            self.assertEqual((self.project / actor).read_text(), actor)

    def test_two_native_workers_overlap_and_publish_one_combined_result(self):
        self.node["agent_overrides"]["gpt"]["role_card"] = "仅服务席可见"
        self.node["agent_overrides"]["claude"]["role_card"] = "仅页面席可见"
        self.graph["nodes"].insert(-1, dict(id="review", module="review", agents=["claude", "gemini", "gpt"],
                                            route_agent="gemini", exclude_previous_writer=True, pause_outputs=["changes_requested"]))
        self.graph["edges"][1]["target"] = "review"
        self.graph["edges"].append(dict(id="done", source="review", outcome="approved", target="end"))
        both = threading.Barrier(2)
        release = threading.Event()
        self.addCleanup(release.set)
        dirs, prompts = {}, {}
        reviews = []
        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if role == "review":
                reviews.append((actor, cwd, prompt))
                vote = json.dumps(dict(outcome="completed") if "本次只交回执" in prompt
                                  else dict(outcome="approved", completion=review_details()))
                return f'核对完成\n[[WORKFLOW_RESULT {vote}]]', str(uuid.uuid4())
            dirs[actor], prompts[actor] = cwd, prompt
            self.assertNotIn("workflow_policy", opts["settings"])
            folder = cwd / ("server" if actor == "gpt" else "client")
            folder.mkdir()
            (folder / "done").write_text(actor)
            both.wait(5)
            release.wait(6)
            return actor + ' 已完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        wid = self.start()
        self.wait(lambda _: len(dirs) == 2 and all((d / path / "done").exists()
                  for actor, d in dirs.copy().items() for path in ["server" if actor == "gpt" else "client"]))
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        self.assertEqual(len(set(dirs.values())), 2)
        self.assertNotIn(self.project, dirs.values())
        self.assertFalse((self.project / "server").exists())
        repeated = self.api("POST", "/workflow/runs", {"request_id": "parallel"})
        self.assertEqual(repeated["id"], wid)
        self.assertEqual(len(repeated["entries"][0]["tasks"]), 2)
        self.assertIn("实现服务", prompts["gpt"])
        self.assertIn("实现页面", prompts["claude"])
        self.assertIn("2. @claude · 实现页面", prompts["gpt"])
        self.assertIn("1. @gpt · 实现服务", prompts["claude"])
        self.assertIn("仅服务席可见", prompts["gpt"])
        self.assertNotIn("仅页面席可见", prompts["gpt"])
        self.assertNotIn("仅服务席可见", prompts["claude"])
        self.assertNotIn("默认分工", prompts["gpt"])
        release.set()
        state = self.until(wid, "completed")
        entry, review = state["entries"]
        self.assertEqual(review["members"], ["claude", "gpt", "gemini"])
        self.assertEqual([r[:2] for r in reviews], [(pid, self.project) for pid in review["members"]])
        for actor, _, prompt in reviews:
            self.assertIn("优先交叉审查", prompt)
            self.assertIn("@gpt · 实现服务", prompt)
            self.assertIn("@claude · 实现页面", prompt)
            self.assertNotIn("仅页面席可见", prompt)
            self.assertNotIn("仅服务席可见", prompt)
            self.assertNotIn("并行分工", prompt)
        self.assertIn("gpt 已完成", reviews[-1][2])
        self.assertIn("claude 已完成", reviews[-1][2])
        self.assertEqual(entry["merge_commit"], worktree_runs.head(Path(entry["merge_worktree"])))
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        self.assertEqual([v["agent"] for v in entry["votes"]], ["gpt", "claude"])
        self.assertEqual([t["status"] for t in entry["tasks"]], ["succeeded", "succeeded"])
        self.assertEqual((self.project / "server" / "done").read_text(), "gpt")
        self.assertEqual((self.project / "client" / "done").read_text(), "claude")

    def test_candidate_inherits_only_the_failed_worktree_and_its_partial_changes(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"worktree":["claude","gemini"]}))
        folders = {}
        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            folders[actor] = cwd
            if actor == "gpt":
                (cwd / "partial.txt").write_text("preserve")
                raise RuntimeError("429 quota")
            if actor == "gemini":
                self.assertEqual((cwd / "partial.txt").read_text(), "preserve")
                self.assertIn("实现服务", prompt)
                self.assertIn("你是第 1/2 席 @gemini", prompt)
                self.assertIn("接替 @gpt", prompt)
                self.assertIn("2. @claude · 实现页面", prompt)
            (cwd / (actor + ".txt")).write_text(actor)
            return actor + '\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        entry = self.until(self.start(), "completed")["entries"][0]
        self.assertEqual(entry["members"], ["gemini", "claude"])
        self.assertEqual(len(entry["tasks"]), 3)
        self.assertEqual(folders["gpt"], folders["gemini"])
        self.assertNotEqual(folders["claude"], folders["gemini"])
        for filename in ("partial.txt","gemini.txt","claude.txt"):
            self.assertTrue((self.project / filename).exists())

    def test_drop_departed_empty_worktree_preserves_other_results_and_history(self):
        self.api("POST", "/participants", dict(id="workbuddy", agent_id="gemini"))
        self.node.update(agents=["gpt", "workbuddy", "claude"])
        self.node["agent_overrides"]["workbuddy"] = {"task": "旧分工"}
        calls = []
        def turn(actor, role, prompt, native, cwd, *args, **opts):
            calls.append(actor)
            if actor == "gemini":  # The fixture's client behind the workbuddy seat.
                raise RuntimeError("WorkBuddy session/new 失败：Authentication required")
            (cwd / (actor + ".txt")).write_text(actor)
            return actor + '\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = turn
        wid = self.start()
        held = self.until(wid, "waiting_human")["entries"][0]
        self.assertCountEqual(calls, ["gpt", "gemini", "claude"])
        self.api("DELETE", "/participants/workbuddy")
        self.node["agents"].remove("workbuddy")
        del self.node["agent_overrides"]["workbuddy"]
        self.api("PUT", "/workflow", dict(revision=1, graph=self.graph))
        folder = Path(next(t["worktree"] for t in held["tasks"] if t["participant_id"] == "workbuddy"))
        partial = folder / "partial.txt"
        partial.write_text("local")
        with self.assertRaisesRegex(ApiError, "工作树"):
            self.action(wid, "apply_draft", run_revision=1, revision=2)
        self.assertEqual(partial.read_text(), "local")
        self.assertEqual(self.state(wid)["entries"][0]["members"], ["gpt", "workbuddy", "claude"])
        partial.unlink()
        self.node["task"] = "改变其他人的任务"
        self.api("PUT", "/workflow", dict(revision=2, graph=self.graph))
        with self.assertRaisesRegex(ApiError, "工作树"):
            self.action(wid, "apply_draft", run_revision=1, revision=3)
        del self.node["task"]
        self.api("PUT", "/workflow", dict(revision=3, graph=self.graph))
        self.action(wid, "apply_draft", run_revision=1, revision=4)
        paused = self.state(wid)
        self.assertEqual(paused["status"], "waiting_human")
        self.assertEqual(paused["wait_reason"]["code"], "draft_applied")
        current, = paused["entries"]
        self.assertEqual(current["members"], ["gpt", "claude"])
        self.assertEqual(current["base_commit"], held["base_commit"])
        self.assertEqual(current["tasks"], held["tasks"])
        self.assertFalse((self.project / "gpt.txt").exists())
        self.action(wid, "resume")
        self.assertTrue(self.until(wid, "completed")["entries"][0]["merge_commit"])
        self.assertEqual(len(calls), 3)
        for actor in ("gpt", "claude"):
            self.assertEqual((self.project / (actor + ".txt")).read_text(), actor)

    def test_retry_preserves_successful_tip_and_resumes_only_failed_seat(self):
        folders = {"gpt": [], "claude": []}
        sessions = {"gpt": str(uuid.uuid4()), "claude": str(uuid.uuid4())}
        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            self.assertEqual(native, sessions[actor] if folders[actor] else None)
            callback("session", sessions[actor])
            folders[actor].append(cwd)
            file = cwd / (actor + ".txt")
            if len(folders[actor]) == 1:
                file.write_text(actor)
                if actor == "claude":
                    raise RuntimeError("测试中断")
            else:
                self.assertEqual(file.read_text(), "claude")
            return actor + '\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', sessions[actor]
        self.service.runner = run
        wid = self.start()
        self.until(wid, "waiting_human")
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        with self.assertRaises(ApiError):
            self.action(wid, "select", outcome="completed")
        failed = next(t for t in self.state(wid)["entries"][0]["tasks"] if t["status"] == "failed")
        with self.assertRaisesRegex(ApiError, "工作流"):
            self.api("POST", "/participants/claude/retry", dict(run_id=failed["id"], overrides={"permissions": "workspace_terminal"}))
        (folders["gpt"][0] / "gpt.txt").write_text("after success")
        self.action(wid, "reconnect")
        entry, = self.until(wid, "completed")["entries"]
        self.assertEqual(len(folders["gpt"]), 1)
        self.assertEqual(len(set(folders["claude"])), 1)
        self.assertEqual(len(folders["claude"]), 2)
        self.assertEqual((self.project / "gpt.txt").read_text(), "gpt")
        self.assertEqual((self.project / "claude.txt").read_text(), "claude")
        self.assertEqual([t["status"] for t in entry["tasks"]], ["succeeded", "failed", "succeeded"])

    def test_antigravity_parallel_graph_accepts_saved_folder_preferences(self):
        self.service.workbench.gemini_mode = "account"
        self.node.update(agents=["gemini", "gpt"], agent_overrides={"gemini": {"permissions": {"write": ["server"]}}})
        check = self.api("POST", "/workflow/validate", {"graph": self.graph})
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(check["effective"]["build"]["gemini"]["access_level"], "native")

    def test_busy_codex_in_a_parallel_step_points_to_only_the_held_seat(self):
        def run(actor, role, prompt, native, cwd, *args, **opts):
            if actor == "gpt":
                raise RuntimeError(f"Codex thread/resume 失败：thread {uuid.uuid4()} already has an active writer")
            (cwd / "client.txt").write_text("done")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        paused = self.until(self.start(), "waiting_human")
        reason = paused["wait_reason"]
        self.assertEqual((reason["code"], reason["seat"]), ("codex_busy", "gpt"))
        self.assertIn("席位", reason["message"])
        self.assertEqual(reason["task_id"], self.api("GET", "/stage-actions")["resume_task_id"])

    def test_resume_with_drift_checks_before_retrying_only_the_failed_worker(self):
        external = self.project / "local.txt"

        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append((actor, role))
            if role == "single":
                self.assertIn("[[MERGE_RESULT ", prompt)
                return '核对通过\n[[MERGE_RESULT {"status":"resolved","explanation":"本地文件可保留"}]]', str(uuid.uuid4())
            if actor == "claude":
                if self.calls.count((actor, role)) == 1:
                    raise RuntimeError("测试中断")
                self.assertIn("本地文件可保留", prompt)
            (cwd / actor).write_text(actor)
            return '已完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        wid = self.start()
        failed, = self.until(wid, "waiting_human")["entries"]
        self.assertEqual([t["status"] for t in failed["tasks"]], ["succeeded", "failed"])
        external.write_bytes(b"local")
        self.action(wid, "resume")
        done, = self.until(wid, "completed")["entries"]
        self.assertEqual(done["id"], failed["id"])
        self.assertEqual(self.calls[2:], [("gpt", "single"), ("claude", "worktree"), ("gpt", "single")])
        self.assertEqual(external.read_bytes(), b"local")
        for actor in self.node["agents"]:
            self.assertEqual((self.project / actor).read_text(), actor)

    def test_merge_only_after_a_writeback_error_keeps_the_step_paused(self):
        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append(actor)
            (cwd / actor).write_text(actor)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        with patch.object(worktree_runs, "_write_back", side_effect=OSError("写回失败")):
            wid = self.start()
            self.until(wid, "waiting_human")
            with self.assertRaisesRegex(ApiError, "写回失败"):
                self.action(wid, "merge_only")
        self.assertIsNone(self.state(wid)["entries"][0]["merge_commit"])
        before = (self.project / "base.txt").read_bytes()
        (self.project / "base.txt").write_bytes(b"external")
        with self.assertRaisesRegex(ApiError, "需要合并负责人核对"):
            self.action(wid, "merge_only")
        self.assertEqual(self.state(wid)["status"], "waiting_human")
        self.assertEqual((self.project / "base.txt").read_bytes(), b"external")
        (self.project / "base.txt").write_bytes(before)
        self.action(wid, "merge_only")
        paused = self.state(wid)
        self.assertEqual(paused["status"], "waiting_human")
        self.assertEqual(paused["wait_reason"]["code"], "merged_paused")
        entry, = paused["entries"]
        self.assertEqual(entry["merge_commit"], worktree_runs.head(Path(entry["merge_worktree"])))
        for actor in self.node["agents"]:
            self.assertEqual((self.project / actor).read_text(), actor)
        with self.assertRaisesRegex(ApiError, "已合并"):
            self.action(wid, "merge_only")
        self.action(wid, "resume")
        self.until(wid, "completed")
        self.assertCountEqual(self.calls, ["gpt", "claude"])

    def test_merge_agent_must_belong_to_the_worktree_step(self):
        for seat, valid in (("claude", True), (None, True), ("gemini", False), (["gpt"], False)):
            with self.subTest(seat=seat):
                self.node["merge_agent"] = seat
                check = self.api("POST", "/workflow/validate", {"graph": self.graph})
                self.assertEqual(check["valid"], valid, check["errors"])

    def test_seat_conflict_dispatches_first_worker_separately_before_routing(self):
        self.node.pop("agent_overrides")
        self.node["agents"].append("gemini")
        release = threading.Event()
        self.addCleanup(release.set)

        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            self.calls.append((actor, role, cwd, prompt))
            if role == "worktree":
                (cwd / ("tail.txt" if actor == "gemini" else "base.txt")).write_text(actor)
                return actor + '\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
            self.assertIsNone(native)
            self.assertNotIn("workflow_routes", opts["settings"])
            (cwd / "base.txt").write_text("resolved")
            release.wait(10)
            return '已合并\n[[MERGE_RESULT {"status":"resolved","explanation":"两席修改均已保留"}]]', str(uuid.uuid4())

        self.service.runner = run
        wid = self.start()
        self.wait(lambda _: len(self.calls) == 4)
        actor, role, cwd, prompt = self.calls[-1]
        self.assertEqual((actor, role), ("gpt", "single"))
        self.assertEqual(len({call[2] for call in self.calls} | {self.project}), 5)
        self.assertIn("[[MERGE_RESULT ", prompt)
        self.assertIn("本群未开启主动协作", prompt)
        self.assertNotIn("ask_agent", prompt)
        self.assertIn("base.txt", prompt)
        held, = self.state(wid)["entries"]
        self.assertEqual(held["merge_review"]["state"], "reviewing")
        self.assertEqual(Path(held["merge_worktree"]), cwd)
        self.assertIsNone(held["edge_id"])
        self.assertIsNone(held["merge_commit"])
        self.assertEqual([v["agent"] for v in held["votes"]], self.node["agents"])
        self.assertEqual((self.project / "base.txt").read_text(), "base\n")
        release.set()
        entry, = self.until(wid, "completed")["entries"]
        review = entry["merge_review"]
        self.assertEqual((review["kind"], review["state"], review["agent"]), ("seats", "published", "gpt"))
        self.assertEqual(review["explanation"], "两席修改均已保留")
        self.assertEqual(entry["votes"], held["votes"])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        self.assertEqual((self.project / "base.txt").read_text(), "resolved")
        self.assertEqual((self.project / "tail.txt").read_text(), "gemini")

    def test_merger_can_consult_conflicting_seat_without_a_new_workflow_step(self):
        self.api("POST", "/coordination", dict(action="settings", enabled=True, coordinator=""))

        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append((actor, role))
            if role == "worktree":
                (cwd / "base.txt").write_text(actor)
                return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
            if role == "direct":
                self.assertIn("base.txt", prompt)
                return "保留兼容逻辑并复测接口", "peer"
            if self.calls.count((actor, role)) == 1:
                self.assertIn("优先用 ask_agent", prompt)
                return '[[COORDINATE {"action":"ask_agent","target":"claude","text":"base.txt 应保留哪些行为？","wait":true}]]', "merge"
            self.assertIn("保留兼容逻辑并复测接口", prompt)
            (cwd / "base.txt").write_text("resolved")
            return '已协商\n[[MERGE_RESULT {"status":"resolved","explanation":"已保留兼容逻辑"}]]', "merge"

        self.service.runner = run
        entry, = self.until(self.start(), "completed")["entries"]
        self.assertEqual(self.calls[2:], [("gpt", "single"), ("claude", "direct"), ("gpt", "single")])
        self.assertEqual(self.api("GET", "/coordination")["requests"][0]["status"], "answered")
        self.assertEqual((self.project / "base.txt").read_text(), "resolved")
        self.assertEqual(len(entry["votes"]), 2)

    def test_pause_waits_for_parallel_members_and_keeps_project_clean(self):
        running = threading.Barrier(3)
        release = threading.Event()
        self.addCleanup(release.set)
        self.node["agent_overrides"]["claude"]["permissions"] = {"write": []}
        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            self.calls.append((actor, role))
            if actor == "gpt":
                (cwd / "partial").write_text("private worktree")
            running.wait(5)
            release.wait(5)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        wid = self.start()
        running.wait(5)
        self.action(wid, "pause")
        self.assertEqual(self.state(wid)["status"], "stopping")
        with self.assertRaises(ApiError):
            self.action(wid, "retry")
        release.set()
        entry, = self.until(wid, "waiting_human")["entries"]
        self.assertCountEqual(self.calls, [("gpt", "worktree"), ("claude", "worktree")])
        self.assertIsNone(entry["merge_commit"])
        self.assertFalse((self.project / "partial").exists())
        self.assertTrue(all(t["status"] == "interrupted" for t in entry["tasks"]))
        self.node["mode"] = "single"
        self.api("PUT", "/workflow", dict(revision=1, graph=self.graph))
        with self.assertRaisesRegex(ApiError, "已创建并行工作树.*接力"):
            self.action(wid, "apply_draft", run_revision=1, revision=2)
        self.assertEqual(self.state(wid)["nodes"]["build"]["mode"], "worktree")
        folder = next(t["worktree"] for t in entry["tasks"] if t["participant_id"] == "gpt")
        self.assertEqual((Path(folder) / "partial").read_text(), "private worktree")

    def test_module_can_save_parallel_defaults_and_draft_can_rebind_one_seat(self):
        body = dict(name="共同实现", mode="worktree", agents=["gpt", "claude"], permissions={"read": ["."], "write": ["."]},
                    agent_overrides=self.node["agent_overrides"])
        module = self.service.framework.route("POST", "/api/workflow-modules", {"name": body["name"], "module": body})[1]
        self.node.update(module=module["id"], agents=["gpt", "gemini"])
        self.node.pop("agent_overrides")
        check = self.api("POST", "/workflow/validate", {"graph": self.graph})
        self.assertTrue(check["valid"], check["errors"])
        self.assertIsNone(check["effective"]["build"]["gpt"]["permissions"])
        self.assertEqual(check["effective"]["build"]["gemini"]["permission_source"], "native")
        self.node["agent_overrides"] = {"claude": {"permissions": {"write": []}}}
        check = self.api("POST", "/workflow/validate", {"graph": self.graph})
        self.assertFalse(check["valid"])

    def test_parent_and_nested_unborn_repo_keep_their_layout_without_upload(self):
        parent = self.project / "外层 项目"
        nested = parent / "commonagent"
        nested.mkdir(parents=True)
        worktree_runs.git(nested, "init")
        (parent / "说明.md").write_text("任务", "utf8")
        (nested / ".gitignore").write_text("private/\n", "utf8")
        (nested / "private").mkdir()
        (nested / "private" / "note").write_text("ignored")
        (nested / "draft.py").write_bytes(b"draft\r\n")

        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.assertEqual((cwd / "说明.md").read_text("utf8"), "任务")
            child = cwd / "commonagent"
            self.assertEqual((child / "draft.py").read_bytes(), b"draft\r\n")
            self.assertFalse((child / "private").exists())
            self.assertFalse((child / ".git").exists())
            self.assertFalse(worktree_runs.git(cwd, "remote"))
            (child / f"{actor}.txt").write_text(actor)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        with patch.object(self.service, "workspace", return_value=parent):
            self.api("PUT", "/workflow", dict(revision=0, graph=self.graph))
            wid = self.send("按并行流程开发")["workflow_run_id"]
            self.until(wid, "completed")
        self.assertFalse((parent / ".git").exists())
        self.assertTrue((nested / ".git").is_dir())
        self.assertFalse(worktree_runs.git(nested, "ls-files"))
        for actor in ("gpt", "claude"):
            self.assertEqual((nested / f"{actor}.txt").read_text(), actor)

    def test_dirty_project_keeps_index_and_only_receives_the_merged_changes(self):
        self.node["merge_agent"] = "claude"
        base = self.project / "base.txt"
        base.write_bytes(b"staged\n")
        worktree_runs.git(self.project, "add", "base.txt")
        staged = worktree_runs.git(self.project, "write-tree")
        base.write_bytes(b"draft\r\n")
        (self.project / "待删.txt").write_bytes(b"remove")

        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append((actor, role, cwd))
            if role == "single":
                self.assertIn("[[MERGE_RESULT ", prompt)
                self.assertEqual((cwd / "unrelated").read_bytes(), b"mine")
                self.assertEqual((cwd / "base.txt").read_bytes(), b"draft\r\nupdated\r\n")
                return '核对通过\n[[MERGE_RESULT {"status":"resolved","explanation":"互不影响"}]]', str(uuid.uuid4())
            self.assertEqual((cwd / "base.txt").read_bytes(), b"draft\r\n")
            self.assertTrue((cwd / "待删.txt").exists())
            if actor == "gpt":
                (cwd / "base.txt").write_bytes(b"draft\r\nupdated\r\n")
                (self.project / "unrelated").write_bytes(b"mine")
            else:
                (cwd / "待删.txt").unlink()
                (cwd / "资料.bin").write_bytes(b"\x00\xff")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        entry, = self.until(self.start(), "completed")["entries"]
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[-1][:2], ("claude", "single"))
        self.assertEqual(len({cwd for _, _, cwd in self.calls} | {self.project}), 4)
        review = entry["merge_review"]
        self.assertEqual((review["kind"], review["state"]), ("external", "published"))
        self.assertFalse(review["conflicts"])
        self.assertRegex(entry["base_commit"], "^[a-f0-9]{40,64}$")
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        self.assertEqual(worktree_runs.git(self.project, "write-tree"), staged)
        self.assertEqual(base.read_bytes(), b"draft\r\nupdated\r\n")
        self.assertEqual((self.project / "资料.bin").read_bytes(), b"\x00\xff")
        self.assertFalse((self.project / "待删.txt").exists())
        self.assertEqual((self.project / "unrelated").read_bytes(), b"mine")

    def hold_external_merge(self, reply='待确认\n[[MERGE_RESULT {"status":"blocked","explanation":"接口定义不兼容"}]]',
                            *, edit=True):
        base = self.project / "base.txt"

        def run(actor, role, prompt, native, cwd, *args, **opts):
            if role == "review":
                return '同意\n[[WORKFLOW_RESULT {"outcome":"agree"}]]', str(uuid.uuid4())
            self.calls.append((actor, role))
            if role == "single":
                if edit:
                    (cwd / "base.txt").write_bytes(b"unapproved")
                return reply, str(uuid.uuid4())
            if actor == "gpt":
                (cwd / "base.txt").write_bytes(b"worker")
                base.write_bytes(b"manual")
            else:
                (cwd / "a.txt").write_bytes(b"other")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        wid = self.start()
        paused = self.until(wid, "waiting_human")
        self.assertEqual(paused["wait_reason"]["code"], "merge_decision")
        entry = paused["entries"][-1]
        self.assertCountEqual(self.calls, [("gpt", "worktree"), ("claude", "worktree"), ("gpt", "single")])
        self.assertEqual(len(entry["tasks"]), 2)
        self.assertIsNone(entry["merge_commit"])
        self.assertIsNone(entry["edge_id"])
        self.assertFalse(self.api("GET", "/stage-actions").get("resume_task_id"))
        review = entry["merge_review"]
        self.assertEqual((review["kind"], review["state"]), ("external", "decision"))
        self.assertEqual(review["current"], review["left"])
        self.assertNotEqual(review["base"], review["current"])
        self.assertNotEqual(review["left_branch"], review["right_branch"])
        self.assertIn("base.txt", review["conflicts"])
        self.assertEqual(base.read_bytes(), b"manual")
        self.assertFalse((self.project / "a.txt").exists())
        return wid, entry

    def test_blocked_merge_survives_restart_and_only_explicit_choice_publishes(self):
        from backend.room_app import RoomService
        wid, held = self.hold_external_merge()
        review = held["merge_review"]
        self.assertEqual(review["explanation"], "接口定义不兼容")
        self.service.close()
        self.service = RoomService(self.root, runner=self.service.runner, native_store=False)
        self.addCleanup(self.service.close)
        recovered = self.state(wid)["entries"][0]["merge_review"]
        self.assertEqual({k:v for k,v in recovered.items() if k != "server_ms"},
                         {k:v for k,v in review.items() if k != "server_ms"})
        with self.assertRaisesRegex(ApiError, "处理合并方案"):
            self.api("POST", "/workflow/runs", dict(request_id="restart", restart_from=wid, entry_id=held["id"]))
        for action, options in (("resume", {}), ("retry", {}), ("merge_only", {}), ("select", {"edge_id": "e"}),
                                ("resolve_merge", {"key": review["key"], "choice": "invalid"})):
            with self.subTest(action=action), self.assertRaises(ApiError):
                self.action(wid, action, **options)
        with self.assertRaises(ApiError) as exc:
            self.action(wid, "resolve_merge", key="expired", choice="right")
        self.assertEqual(exc.exception.code, 409)
        self.assertEqual((self.project / "base.txt").read_bytes(), b"manual")
        self.assertFalse((self.project / "a.txt").exists())
        self.action(wid, "resolve_merge", key=review["key"], choice="right")
        entry, = self.until(wid, "completed")["entries"]
        self.assertEqual(entry["id"], held["id"])
        self.assertEqual(entry["votes"], held["votes"])
        self.assertEqual(entry["merge_review"]["state"], "published")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual((self.project / "base.txt").read_bytes(), b"worker")
        self.assertEqual((self.project / "a.txt").read_bytes(), b"other")

    def test_invalid_merge_result_cannot_vote_or_publish_and_left_keeps_main(self):
        wid, held = self.hold_external_merge('已完成\n[[WORKFLOW_RESULT {"edge_id":"e"}]]')
        self.action(wid, "resolve_merge", key=held["merge_review"]["key"], choice="left")
        done = self.until(wid, "completed")
        entry, = done["entries"]
        self.assertIn("用户选择保留「当前主目录」", done["completion"]["summary"])
        self.assertNotIn("[[WORKFLOW_RESULT", done["completion"]["summary"])
        self.assertEqual([v["agent"] for v in entry["votes"]], self.node["agents"])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual((self.project / "base.txt").read_bytes(), b"manual")
        self.assertFalse((self.project / "a.txt").exists())

    def test_choice_and_explanation_reach_reviewer_and_next_block(self):
        self.node["route_agent"] = "gemini"
        self.graph["nodes"].append(dict(id="confirm", mode="human", outputs=["completed"]))
        self.graph["edges"].extend([dict(id="ask", source="build", target="confirm", outcome="completed"),
                                    dict(id="end-confirm", source="confirm", target="end", outcome="completed")])
        wid, held = self.hold_external_merge()
        reviews = []

        def review(actor, role, prompt, native, cwd, *args, **opts):
            reviews.append((actor, role, prompt))
            return '需要确认\n[[WORKFLOW_RESULT {"edge_id":"ask"}]]', str(uuid.uuid4())

        self.service.runner = review
        self.action(wid, "resolve_merge", key=held["merge_review"]["key"], choice="left")
        _, gate = self.until(wid, "waiting_human")["entries"]
        self.assertEqual(reviews[0][:2], ("gemini", "review"))
        for text in (reviews[0][2], gate["inputs"][0]["merge_summary"]):
            self.assertIn("用户选择保留「当前主目录」", text)
            self.assertIn("接口定义不兼容", text)

    def test_resolved_reply_with_unedited_conflicts_still_needs_a_decision(self):
        self.hold_external_merge('误报完成\n[[MERGE_RESULT {"status":"resolved","explanation":"已解决"}]]', edit=False)

    def expire(self, entry, offset=0):
        with self.service.tx() as db:
            self.service.workflows.expire_merge(db, entry["id"], entry["merge_review"]["deadline_ms"] + offset)

    def restore(self, wid, entry, choice, **overrides):
        payload = dict(action="restore_merge", request_id=uuid.uuid4().hex,
                       current_entry_id=self.state(wid)["current_entry_id"], entry_id=entry["id"],
                       key=entry["merge_review"]["key"], choice=choice)
        return self.api("POST", f"/workflow/runs/{wid}/actions", {**payload, **overrides})

    def test_timeout_uses_workbench_once_and_git_tree_remains_reversible(self):
        before = time.time_ns() // 1_000_000
        wid, held = self.hold_external_merge()
        review = held["merge_review"]
        self.assertGreaterEqual(review["deadline_ms"], before + 30_000)
        self.assertLessEqual(review["deadline_ms"], review["server_ms"] + 30_000)
        self.assertTrue(all(t["tip"] for t in held["tasks"]))
        self.expire(held, -1)
        self.assertEqual(self.state(wid)["status"], "waiting_human")
        self.expire(held)
        self.expire(held)
        run = self.until(wid, "completed")
        published, = run["entries"]
        self.assertTrue(published["merge_review"]["can_restore"])
        self.assertTrue(published["merge_review"]["auto_applied"])
        self.assertIn("超时", run["completion"]["summary"])
        self.assertEqual((self.project / "base.txt").read_bytes(), b"worker")
        (self.project / "later").write_bytes(b"keep me")
        key = uuid.uuid4().hex
        response = self.restore(wid, published, "left", request_id=key)
        self.assertEqual(response, self.restore(wid, published, "left", request_id=key, current_entry_id=published["id"]))
        restored = self.until(wid, "completed")["entries"][-1]
        self.assertEqual(restored["merge_review"]["restored_from"], published["id"])
        self.assertEqual((self.project / "base.txt").read_bytes(), b"manual")
        self.assertFalse((self.project / "later").exists())
        with self.assertRaises(ApiError):
            self.restore(wid, published, "right", current_entry_id=published["id"])
        self.restore(wid, restored, "backup")
        self.assertEqual((self.project / "later").read_bytes(), b"keep me")
        self.assertEqual((self.project / "base.txt").read_bytes(), b"worker")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(worktree_runs.head(self.project), self.baseline)

    def test_timer_respects_hold_and_external_change(self):
        wid, held = self.hold_external_merge()
        self.action(wid, "hold_merge", key=held["merge_review"]["key"])
        self.expire(held, 2000)
        self.assertEqual(self.state(wid)["status"], "waiting_human")
        self.assertFalse(self.state(wid)["entries"][0]["merge_review"].get("deadline_ms"))
        self.action(wid, "recheck_merge", key=held["merge_review"]["key"])
        again, = self.until(wid, "waiting_human")["entries"]
        (self.project / "base.txt").write_bytes(b"later")
        self.expire(again)
        protected, = self.state(wid)["entries"]
        self.assertIn("变化", protected["merge_review"]["hold_reason"])
        self.assertFalse(protected["merge_review"].get("deadline_ms"))
        self.assertEqual((self.project / "base.txt").read_bytes(), b"later")

    def test_rollback_does_not_reuse_approval_and_can_redesign_after_completion(self):
        self.node["route_agent"] = "gemini"
        self.graph["nodes"].append(dict(id="confirm", mode="human", outputs=["completed"]))
        self.graph["edges"].extend([dict(id="ask", source="build", target="confirm", outcome="completed"),
                                    dict(id="end-confirm", source="confirm", target="end", outcome="completed")])
        wid, held = self.hold_external_merge()
        reviews = []

        def inspect(actor, role, prompt, native, cwd, *args, **opts):
            if role == "review":
                reviews.append((cwd / "base.txt").read_bytes())
                return '需要确认\n[[WORKFLOW_RESULT {"edge_id":"ask"}]]', str(uuid.uuid4())
            self.assertEqual((cwd / "base.txt").read_text(), "base\n")
            return '重新设计完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = inspect
        self.expire(held)
        build, gate = self.until(wid, "waiting_human")["entries"]
        self.assertTrue(build["merge_review"]["can_restore"])
        with self.assertRaises(ApiError):
            self.restore(wid, build, "left", key="stale")
        self.restore(wid, build, "left")
        self.until(wid, "waiting_human")
        self.assertEqual(reviews, [b"worker", b"manual"])
        self.action(wid, "select", edge_id="end-confirm")
        self.until(wid, "completed")
        self.restore(wid, build, "redesign")
        self.until(wid, "waiting_human")
        self.assertEqual(reviews[-1].strip(), b"base")
        self.assertEqual(len(reviews), 3)

    def test_stale_disk_rejects_choice_and_rechecks_without_replaying_workers(self):
        wid, held = self.hold_external_merge()
        review = held["merge_review"]
        base = self.project / "base.txt"
        base.write_bytes(b"later")
        for choice in ("left", "right", "redesign"):
            with self.subTest(choice=choice):
                with self.assertRaises(ApiError) as exc:
                    self.action(wid, "resolve_merge", key=review["key"], choice=choice)
                self.assertEqual(exc.exception.code, 409)
                self.assertEqual(base.read_bytes(), b"later")
                self.assertFalse((self.project / "a.txt").exists())
        self.action(wid, "recheck_merge", key=review["key"])
        current = self.until(wid, "waiting_human")["entries"][0]["merge_review"]
        self.assertNotEqual(current["key"], review["key"])
        self.assertNotEqual(current["current"], review["current"])
        self.assertEqual(current["state"], "decision")
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.calls[-1], ("gpt", "single"))
        self.action(wid, "resolve_merge", key=current["key"], choice="left")
        self.until(wid, "completed")
        self.assertEqual(base.read_bytes(), b"later")

    def test_redesign_without_discussion_restarts_implementation_from_base(self):
        wid, held = self.hold_external_merge()
        restarted = []

        def redo(actor, role, prompt, native, cwd, *args, **opts):
            restarted.append((actor, role, prompt, (cwd / "base.txt").read_text()))
            (cwd / actor).write_text("new")
            return '已重做\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = redo
        self.action(wid, "resolve_merge", key=held["merge_review"]["key"], choice="redesign")
        first, second = self.until(wid, "completed")["entries"]
        self.assertEqual(first["merge_review"]["state"], "redesign")
        self.assertEqual((first["id"], second["node_id"]), (held["id"], "build"))
        self.assertNotEqual(first["id"], second["id"])
        self.assertCountEqual([row[:2] for row in restarted], [("gpt", "worktree"), ("claude", "worktree")])
        for _, _, prompt, initial in restarted:
            self.assertIn("接口定义不兼容", prompt)
            self.assertEqual(initial, "base\n")
        self.assertEqual((self.project / "base.txt").read_text(), "base\n")
        self.assertFalse((self.project / "a.txt").exists())

    def test_redesign_returns_to_last_discussion_before_restarting_workers(self):
        self.graph["nodes"].append(dict(id="talk", module="discussion", agents=["gemini"]))
        self.graph["edges"][0]["target"] = "talk"
        self.graph["edges"].append(dict(id="agree", source="talk", outcome="consensus", target="build"))
        wid, held = self.hold_external_merge()
        restarted = []

        def discuss(actor, role, prompt, native, cwd, *args, **opts):
            restarted.append((actor, prompt, (cwd / "base.txt").read_text()))
            raise RuntimeError("暂停核对重新讨论的输入")

        self.service.runner = discuss
        self.action(wid, "resolve_merge", key=held["merge_review"]["key"], choice="redesign")
        entries = self.until(wid, "waiting_human")["entries"]
        self.assertEqual([e["node_id"] for e in entries], ["talk", "build", "talk"])
        (actor, prompt, initial), = restarted
        self.assertEqual((actor, initial), ("gemini", "base\n"))
        self.assertIn("接口定义不兼容", prompt)

    def test_setup_error_can_resume_same_entry_from_current_files(self):
        with patch.object(worktree_runs, "snapshot", side_effect=OSError("测试快照故障")):
            wid = self.start()
            paused = self.until(wid, "waiting_human")
        self.assertEqual(paused["wait_reason"]["code"], "worktree_setup")
        self.assertIn("测试快照故障", paused["wait_reason"]["message"])
        self.assertEqual(paused["entries"][0]["tasks"], [])
        (self.project / "new.txt").write_bytes(b"draft")

        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.assertEqual((cwd / "new.txt").read_bytes(), b"draft")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        self.action(wid, "resume")
        entry, = self.until(wid, "completed")["entries"]
        self.assertEqual(entry["id"], paused["current_entry_id"])

    def test_plain_folder_excludes_data_and_caches_and_replays_local_merge_safely(self):
        project = self.root / "项目"
        data = project / "内部存档"
        data.mkdir(parents=True)
        (data / "private").write_text("data")
        (project / "readme").write_bytes(b"v1")
        baseline = worktree_runs.snapshot(data, project, self.rid)
        worker, _ = worktree_runs.checkout(data, project, self.rid, 1, baseline)
        self.assertFalse((worker / data.name).exists())
        (worker / "readme").write_bytes(b"v2")
        (worker / "out").write_bytes(b"result")
        (worker / "__pycache__").mkdir()
        (worker / "__pycache__" / "junk").write_bytes(b"generated")
        tip = worktree_runs.commit(worker)
        with self.assertRaisesRegex(ValueError, "项目目录已改变"):
            worktree_runs.integrate(data, self.project, self.rid, 1, baseline, [tip])
        (project / "out").write_bytes(b"result")
        merged = worktree_runs.integrate(data, project, self.rid, 1, baseline, [tip], resume=True)
        self.assertEqual(worktree_runs.integrate(data, project, self.rid, 1, baseline, [tip], resume=True), merged)
        self.assertEqual((project / "readme").read_bytes(), b"v2")
        self.assertFalse((project / "__pycache__").exists())
        self.assertFalse((project / ".git").exists())

    def test_incomplete_disk_write_cannot_be_reported_as_merged(self):
        baseline = worktree_runs.snapshot(self.root, self.project, self.rid)
        worker, _ = worktree_runs.checkout(self.root, self.project, self.rid, 1, baseline)
        (worker / "missing.txt").write_bytes(b"result")
        tip = worktree_runs.commit(worker)
        original = worktree_runs._git_bytes

        def lost_write(folder, *args, **opts):
            if "apply" in args:
                return b""
            return original(folder, *args, **opts)

        with patch.object(worktree_runs, "_git_bytes", side_effect=lost_write):
            with self.assertRaisesRegex(ValueError, "missing.txt"):
                worktree_runs.integrate(self.root, self.project, self.rid, 1, baseline, [tip])
        worktree_runs.integrate(self.root, self.project, self.rid, 1, baseline, [tip], resume=True)
        self.assertEqual((self.project / "missing.txt").read_bytes(), b"result")

    def test_pre_snapshot_worktree_can_still_resume_its_original_local_merge(self):
        worker, _ = worktree_runs.checkout(self.root, self.project, self.rid, 1, self.baseline)
        (worker / "legacy.txt").write_bytes(b"existing work")
        tip = worktree_runs.commit(worker)
        merged = worktree_runs.integrate(self.root, self.project, self.rid, 1, self.baseline, [tip], resume=True)
        self.assertEqual(worktree_runs.head(self.project), merged)
        self.assertEqual((self.project / "legacy.txt").read_bytes(), b"existing work")

    def test_closed_workflow_cannot_retry_its_writer_through_basic_configuration(self):
        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            self.calls.append(actor)
            raise RuntimeError("fixture failure")
        self.service.runner = run
        wid = self.start()
        state = self.until(wid, "waiting_human")
        task = state["entries"][0]["tasks"][0]
        self.action(wid, "cancel")
        with self.assertRaisesRegex(ApiError, "工作流"):
            self.api("POST", "/participants/gpt/retry", dict(run_id=task["id"]))
        self.assertCountEqual(self.calls, ["gpt", "claude"])
