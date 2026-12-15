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

    def test_merge_only_waits_for_actual_workers_after_exclusion(self):
        self.node.update(agents=["gpt", "claude", "gemini"], exclude_previous_writer=True)
        self.graph["nodes"].append(dict(id="first", module="implement", agents=["gpt"]))
        self.graph["edges"][0]["target"] = "first"
        self.graph["edges"].append(dict(id="assign", source="first", target="build", outcome="completed"))

        def turn(actor, role, prompt, native, cwd, *args, **opts):
            if role == "worktree":
                (cwd / f"{actor}.txt").write_text(actor, "utf8")
            return '完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())

        self.service.runner = turn
        wid = self.start()
        self.wait(lambda _: len(self.state(wid)["entries"][-1]["votes"]) == 2)
        run = self.state(wid)
        self.assertEqual(run["entries"][-1]["members"], ["claude", "gemini"])
        self.assertEqual(run["status"], "completed")
        self.assertTrue(run["entries"][-1]["merge_commit"])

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

    def test_two_native_workers_overlap_and_publish_one_combined_result(self):
        self.graph["nodes"].insert(-1, dict(id="review", module="review", agents=["claude", "gemini", "gpt"],
                                            exclude_previous_writer=True, pause_outputs=["changes_requested"]))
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
                vote = json.dumps(dict(outcome="approved", completion=review_details()))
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
        release.set()
        state = self.until(wid, "completed")
        entry, review = state["entries"]
        self.assertEqual(review["members"], ["gemini"])
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0][:2], ("gemini", self.project))
        self.assertIn("gpt 已完成", reviews[0][2])
        self.assertIn("claude 已完成", reviews[0][2])
        self.assertEqual(entry["merge_commit"], worktree_runs.head(self.project))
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
        self.assertEqual(worktree_runs.head(self.project), self.baseline)
        entry, = before["entries"]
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

    def test_dirty_main_waits_for_user_before_dispatching_any_worker(self):
        (self.project / "draft.txt").write_text("keep")
        wid = self.start()
        paused = self.until(wid, "waiting_human")
        self.assertIn("Git", paused["error"])
        self.assertEqual(paused["entries"][0]["tasks"], [])
        self.assertEqual((self.project / "draft.txt").read_text(), "keep")
        self.assertEqual(self.calls, [])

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
