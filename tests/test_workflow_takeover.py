"""Automatic canvas handoff must retain the work slot without sharing client credentials."""

import json
import unittest
import uuid
from unittest.mock import patch

from tests import test_workflows as canvas
from tests.test_framework import FrameworkFixture


class TakeoverTests(FrameworkFixture, unittest.TestCase):
    run_turn = canvas.WorkflowTests.run_turn
    result = canvas.WorkflowTests.result
    save = canvas.WorkflowTests.save
    start = canvas.WorkflowTests.start
    state = canvas.WorkflowTests.state
    done = canvas.WorkflowTests.done
    act = canvas.WorkflowTests.act

    def test_parallel_retry_only_checks_members_still_needed(self):
        graph = canvas.graph()
        graph["nodes"][1].update(mode="worktree", agents=["gpt", "workbuddy"])
        self.api("POST", "/participants", dict(id="workbuddy", agent_id="claude"))
        self.save(graph)
        # Keep the queue locked while simulating each possible set of successful seats.
        with self.service.tx() as db, patch("backend.workflows.worktree_runs.snapshot", return_value="baseline"):
            run = self.start()
            self.act(run, "pause")
            self.api("DELETE", "/participants/workbuddy")
            self.act(run, "retry")
            held = self.state(run)
            self.assertEqual(held["status"], "waiting_human")
            self.assertIn("@workbuddy", held["wait_reason"]["message"])
            self.assertEqual(held["wait_reason"]["code"], "seat_removed")
            self.assertIn("已离群", held["error"])
            self.assertEqual(len(held["entries"][0]["tasks"]), 2)

            db.execute("UPDATE runs SET status='succeeded' WHERE workflow_entry_id=? AND participant_id='workbuddy'",
                       (run["current_entry_id"],))
            self.act(run, "resume")
            tasks = self.state(run)["entries"][0]["tasks"]
            self.assertEqual([t["participant_id"] for t in tasks if t["status"] == "queued"], ["gpt"])
            self.act(run, "pause")

            db.execute("UPDATE runs SET status='succeeded' WHERE id=?", (tasks[-1]["id"],))
            with patch.object(self.service.workflows, "_integrate_seats", side_effect=ValueError("fixture")) as merge:
                self.act(run, "resume")
                merge.assert_called_once()
            self.assertEqual(len(self.state(run)["entries"][0]["tasks"]), 3)

    def test_removed_routing_reviewer_is_not_dispatched_after_peer_reports(self):
        graph = canvas.graph()
        graph["nodes"][2]["route_agent"] = "workbuddy"
        self.api("POST", "/participants", dict(id="workbuddy", agent_id="claude"))
        self.save(graph)
        with self.service.tx():
            run = self.start()
            self.api("DELETE", "/participants/workbuddy")
        self.wait(lambda _: self.state(run)["status"] != "running")
        held = self.state(run)
        self.assertEqual([c[0] for c in self.calls], ["gpt", "claude"])
        self.assertEqual(held["status"], "waiting_human")
        self.assertIn("@workbuddy", held["error"])
        self.assertEqual([r["agent"] for r in held["entries"][-1]["receipts"]], ["claude"])

    def test_replaces_failed_writer_in_order_preserving_assignment_and_frozen_graph(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"frontend":["gpt","gemini","claude"]}))
        graph = canvas.graph()
        graph["nodes"][1]["agent_overrides"] = {"gpt": {"role_card":"负责交互", "task":"补上提交按钮"}}
        self.save(graph)
        def runner(actor, role, prompt, native, cwd, *args, **options):
            if role == "single" and actor != "claude":
                self.calls.append((actor,role,prompt,native))
                if actor == "gpt":
                    (cwd / "partial.txt").write_text("written")
                    raise RuntimeError("429 quota exhausted")
                raise RuntimeError("503 Service unavailable")
            if role == "single":
                self.assertEqual((cwd / "partial.txt").read_text(), "written")
            return self.run_turn(actor, role, prompt, native, cwd, *args, **options)
        self.service.runner = runner
        current = self.done(self.start())
        self.assertEqual([c[0] for c in self.calls], ["gpt", "gemini", "claude", "claude"])
        self.assertEqual(current["entries"][0]["members"], ["claude"])
        self.assertEqual(current["nodes"]["write"]["agents"], ["gpt"])
        for _, _, prompt, _ in self.calls[1:3]:
            self.assertIn("负责交互", prompt)
            self.assertIn("补上提交按钮", prompt)
            self.assertIn("接替", prompt)
        with self.service.tx() as db:
            tasks = list(db.execute("SELECT * FROM runs WHERE workflow_entry_id=? ORDER BY id",
                                    (current["entries"][0]["id"],)))
            self.assertEqual([r["retry_of"] for r in tasks], [None,tasks[0]["id"],tasks[1]["id"]])
            self.assertEqual(json.loads(tasks[-1]["params"])["_original_seat"], "gpt")
            self.assertFalse(self.service.workflows.takeover(db, tasks[0], "quota"))
        self.assertEqual(sum(e["event_type"] == "member_takeover" for e in self.service.snapshot(self.rid)["events"]), 2)

    def test_authorized_discussion_seat_cannot_replace_a_peer_already_in_the_same_block(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"discussion":["gemini", "claude"]}))
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                              dict(id="talk", module="discussion", agents=["gemini", "gpt"])],
                       edges=[dict(id="s", source="start", outcome="next", target="talk"),
                              dict(id="e", source="talk", outcome="consensus", target="end")]))
        def runner(actor, role, prompt, *args, **kw):
            self.calls.append(actor)
            if actor == "gpt":
                raise RuntimeError("429 quota")
            if actor == "claude":
                self.assertIn("本块讨论席位 @gemini、@claude", prompt)
                self.assertNotIn("本块讨论席位 @gemini、@gpt", prompt)
            self.assertFalse(kw["settings"].get("ask_user"))
            return self.result("agree", proposal_version=1), str(uuid.uuid4())
        self.service.runner = runner
        state = self.done(self.start())
        self.assertEqual(self.calls, ["gemini","gpt","claude"])
        self.assertEqual([v["agent"] for v in state["entries"][0]["votes"]], ["gemini","claude"])

    def test_legacy_exclusion_allows_a_writer_to_take_over_a_review(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"review":["gpt","gemini"]}))
        graph = canvas.graph()
        graph["nodes"][2].update(exclude_previous_writer=True, route_policy="auto")
        self.save(graph)
        def runner(actor, role, *args, **options):
            if actor == "claude":
                raise RuntimeError("HTTP 503")
            return self.run_turn(actor, role, *args, **options)
        self.service.runner = runner
        self.assertEqual(self.done(self.start())["entries"][-1]["members"], ["gpt"])

    def test_trigger_can_only_select_a_current_failure_and_an_authorized_substitute(self):
        self.save(canvas.graph())
        def fail(*args, **opts):
            raise RuntimeError("429 quota")
        self.service.runner = fail
        paused = self.done(self.start(), "waiting_human")
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"frontend":["gemini"]}))
        self.service.runner = self.run_turn
        with self.service.tx() as db:
            row = db.execute("SELECT * FROM runs WHERE workflow_entry_id=?", (paused["current_entry_id"],)).fetchone()
            takeover = self.service.workflows.takeover
            self.assertFalse(takeover(db, row, "quota", "claude"))
            self.assertFalse(takeover(db, row, "unavailable", "gemini"))
            self.assertTrue(takeover(db, row, "quota", "gemini"))
            self.assertFalse(takeover(db, row, "quota", "gemini"))
        self.assertEqual(self.done(paused)["entries"][0]["members"], ["gemini"])

    def test_pending_or_denied_operation_is_not_replayed_by_a_substitute(self):
        self.save(canvas.graph())
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"frontend":["gemini"]}))
        def run(actor, role, prompt, native, cwd, notify, cancel, **kw):
            self.calls.append(actor)
            notify("workflow_tool", dict(call_id="write", name="write_file", operation="write", status=status))
            raise RuntimeError("HTTP 503")
        self.service.runner = run
        for status in ("started", "denied"):
            paused = self.done(self.start(), "waiting_human")
            self.assertEqual(self.calls, ["gpt"])
            canvas.WorkflowTests.act(self, paused, "cancel")
            self.calls.clear()

    def test_unavailable_candidates_exhaust_and_unsafe_retries_stay_paused(self):
        self.save(canvas.graph())
        def fail(actor, *args, **kw):
            self.calls.append(actor)
            raise RuntimeError(error)
        self.service.runner = fail
        for enabled, error, alive, attempts in (
            (False, "429", False, ["gpt"]),
            (True, "403 permission denied, 429", False, ["gpt"]),
            (True, "503", True, ["gpt"]),
            (True, "503", False, ["gpt","gemini"]),
        ):
            self.calls.clear()
            self.api("PATCH", "/discussion", dict(auto_takeover=enabled, fallback_seats={"frontend":["gemini","gpt"]}))
            with patch("backend.agents.workflow_recovery.task_alive", return_value=alive):
                paused = self.done(self.start(), "waiting_human")
            self.assertEqual(self.calls, attempts)
            canvas.WorkflowTests.act(self, paused, "cancel")

