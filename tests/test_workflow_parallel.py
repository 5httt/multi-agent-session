"""Canvas parallel implementation through the room API and real temporary Git worktrees."""

import json
import threading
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
        self.until(sent["workflow_run_id"], "completed")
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

    def test_merge_only_requires_resolution_and_keeps_the_step_paused(self):
        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append(actor)
            (cwd / "base.txt").write_text(actor)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        wid = self.start()
        entry, = self.until(wid, "waiting_human")["entries"]
        with self.assertRaisesRegex(ApiError, "base.txt"):
            self.action(wid, "merge_only")
        self.assertIsNone(self.state(wid)["entries"][0]["merge_commit"])
        staging = Path(entry["merge_worktree"])
        (staging / "base.txt").write_text("resolved")
        worktree_runs.commit(staging)
        self.action(wid, "merge_only")
        paused = self.state(wid)
        self.assertEqual(paused["status"], "waiting_human")
        self.assertEqual(paused["wait_reason"]["code"], "merged_paused")
        self.assertEqual(paused["entries"][0]["merge_commit"], worktree_runs.head(staging))
        self.assertEqual((self.project / "base.txt").read_text(), "resolved")
        with self.assertRaisesRegex(ApiError, "已合并"):
            self.action(wid, "merge_only")
        self.action(wid, "resume")
        self.until(wid, "completed")
        self.assertCountEqual(self.calls, ["gpt", "claude"])

    def test_merge_conflict_survives_restart_and_retries_only_the_merge(self):
        self.node.pop("agent_overrides")
        def run(actor, role, prompt, native, cwd, callback, cancel, **opts):
            self.calls.append(actor)
            (cwd / "base.txt").write_text(actor)
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
        self.service.runner = run
        wid = self.start()
        before = self.until(wid, "waiting_human")
        self.assertIn("合并", before["error"])
        self.assertEqual(before["wait_reason"]["code"], "merge_failed")
        for expected in ("@gpt", "@claude", "base.txt"):
            self.assertIn(expected, before["error"])
        self.assertNotIn("工作树已保留，可处理后重试合并", before["error"])
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        entry, = before["entries"]
        self.action(wid, "retry")
        self.assertEqual(self.until(wid, "waiting_human")["error"], before["error"])
        staging = Path(entry["merge_worktree"])
        (staging / "base.txt").write_text("resolved")
        worktree_runs.commit(staging)
        from backend.room_app import RoomService
        self.service.close()
        self.service = RoomService(self.root, runner=run, native_store=False)
        self.addCleanup(self.service.close)
        self.action(wid, "retry")
        after = self.until(wid, "completed")
        self.assertCountEqual(self.calls, ["gpt", "claude"])
        self.assertEqual(after["entries"][0]["id"], entry["id"])
        self.assertEqual((self.project / "base.txt").read_text(), "resolved")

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
        base = self.project / "base.txt"
        base.write_bytes(b"staged\n")
        worktree_runs.git(self.project, "add", "base.txt")
        staged = worktree_runs.git(self.project, "write-tree")
        base.write_bytes(b"draft\r\n")
        (self.project / "待删.txt").write_bytes(b"remove")

        def run(actor, role, prompt, native, cwd, *args, **opts):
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
        self.assertRegex(entry["base_commit"], "^[a-f0-9]{40,64}$")
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        self.assertEqual(worktree_runs.git(self.project, "write-tree"), staged)
        self.assertEqual(base.read_bytes(), b"draft\r\nupdated\r\n")
        self.assertEqual((self.project / "资料.bin").read_bytes(), b"\x00\xff")
        self.assertFalse((self.project / "待删.txt").exists())
        self.assertEqual((self.project / "unrelated").read_bytes(), b"mine")

    def test_concurrent_user_edit_blocks_all_writeback_then_retry_does_not_rerun_workers(self):
        base = self.project / "base.txt"
        original = base.read_bytes()

        def run(actor, role, prompt, native, cwd, *args, **opts):
            self.calls.append(actor)
            if actor == "gpt":
                (cwd / "base.txt").write_bytes(b"worker")
                base.write_bytes(b"manual")
            else:
                (cwd / "a.txt").write_bytes(b"other")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = run
        wid = self.start()
        paused = self.until(wid, "waiting_human")
        self.assertIn("base.txt", paused["error"])
        self.assertEqual(paused["wait_reason"]["code"], "merge_failed")
        self.assertEqual(base.read_bytes(), b"manual")
        self.assertFalse((self.project / "a.txt").exists())
        base.write_bytes(original)
        self.action(wid, "retry")
        self.until(wid, "completed")
        self.assertCountEqual(self.calls, ["gpt", "claude"])
        self.assertEqual(base.read_bytes(), b"worker")
        self.assertEqual((self.project / "a.txt").read_bytes(), b"other")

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
