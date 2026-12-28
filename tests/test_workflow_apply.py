"""Switch a paused run to a validated draft without dispatching a new task."""
import json
import sqlite3
import threading
import unittest
import uuid
from contextlib import closing
from urllib.error import HTTPError

from backend import workflows
from tests import test_workflows as canvas
from tests.test_framework import FrameworkFixture


class ApplyDraftTests(FrameworkFixture, unittest.TestCase):
    run_turn = canvas.WorkflowTests.run_turn
    result = canvas.WorkflowTests.result
    save = canvas.WorkflowTests.save
    start = canvas.WorkflowTests.start
    state = canvas.WorkflowTests.state
    done = canvas.WorkflowTests.done
    act = canvas.WorkflowTests.act

    def setUp(self):
        super().setUp()
        self.use_http()

    def assert_rejected(self, expected, operation, *args, **kwargs):
        with self.assertRaises(HTTPError) as caught:
            operation(*args, **kwargs)
        with caught.exception as error:
            self.assertEqual(error.code, expected)

    def test_run_once_is_idempotent_and_never_replaces_group_default(self):
        saved = self.save(canvas.graph())
        graph = canvas.graph()
        graph["nodes"][1].update(task="仅本次修改", agents=["gemini"])
        body = dict(request_id="once", graph=graph, revision=saved["revision"])
        for bad, code in [(dict(graph={}), 400), (dict(revision=True), 400), (dict(revision=0), 409)]:
            self.assert_rejected(code, self.api, "POST", "/workflow/runs", {**body, **bad})
        run = self.api("POST", "/workflow/runs", body)
        first = self.done(run)
        self.assertTrue(first["temporary"])
        self.assertIn("仅本次修改", self.calls[0][2])
        self.assertEqual(self.calls[0][0], "gemini")
        self.assertEqual(self.api("POST", "/workflow/runs", body)["id"], run["id"])
        self.assert_rejected(409, self.api, "POST", "/workflow/runs", dict(body, graph=canvas.graph()))
        self.assertEqual(self.api("GET", "/workflow"), saved)
        self.assertTrue(self.api("GET", "/workflow/runs")["runs"][0]["temporary"])
        again = self.api("POST", "/workflow/runs", dict(request_id="again", restart_from=run["id"],
                                                      entry_id=first["current_entry_id"]))
        self.assertTrue(self.done(again)["temporary"])
        self.assertEqual(self.api("GET", "/stage-actions")["start_workflow_revision"], saved["revision"])
        team = self.send("全群新任务")
        self.assertFalse(self.done({"id": team["workflow_run_id"]})["temporary"])
        self.assertEqual(self.calls[-2][0], "gpt")

    def test_run_once_without_any_saved_graph_returns_new_work_to_basic_flow(self):
        run = self.api("POST", "/workflow/runs", dict(request_id="once", revision=0, graph=canvas.graph()))
        self.assertTrue(self.done(run)["temporary"])
        self.assertEqual(self.api("GET", "/workflow")["revision"], 0)
        self.assertNotIn("workflow_run_id", self.send("给全群另一项新需求"))
        self.assertEqual(len(self.api("GET", "/workflow/runs")["runs"]), 1)

    def test_temporary_pause_does_not_switch_to_saved_graph_until_requested(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def worker(*args, **kwargs):
            entered.set()
            release.wait(5)
            return self.result("completed"), str(uuid.uuid4())
        self.service.runner = worker
        self.save(canvas.graph())
        graph = canvas.graph()
        graph["nodes"][1]["agents"] = ["gemini"]
        run = self.api("POST", "/workflow/runs", dict(request_id="once", revision=1, graph=graph))
        self.assertTrue(entered.wait(3))
        self.act(run, "pause")
        release.set()
        paused = self.done(run, "waiting_human")
        self.assertTrue(paused["temporary"])
        self.assertEqual(paused["entries"][-1]["members"], ["gemini"])
        self.act(run, "apply_draft", revision=1, run_revision=paused["revision"])
        updated = self.state(run)
        self.assertFalse(updated["temporary"])
        self.assertEqual(updated["status"], "waiting_human")
        self.assertEqual(updated["entries"][-1]["members"], ["gpt"])

    def paused(self):
        graph = canvas.graph()
        graph["nodes"].append(dict(id="talk", name="返工讨论", module="discussion", agents=["gemini", "gpt"]))
        graph["nodes"][2]["agents"] = ["gemini", "gpt"]
        graph["edges"][0]["target"] = "talk"
        graph["edges"].append(dict(id="back", source="talk", outcome="consensus", target="write"))
        self.save(graph)

        def runner(actor, role, prompt, *args, **kw):
            if role == "review" and len(self.calls) < 2:
                self.calls.append((actor, role, prompt))
                if actor == "gpt":
                    raise RuntimeError("pause here")
                return "peer evidence\n" + self.result("refine", proposal="fix a real bug", proposal_version=1), str(uuid.uuid4())
            if "步骤 talk，" in prompt:
                self.calls.append((actor, role, prompt))
                return self.result("agree", proposal_version=1), str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, *args, **kw)

        self.service.runner = runner
        run = self.api("POST", "/workflow/runs", dict(request_id="start", input="keep my request", revision=1))
        paused = self.done(run, "waiting_human")
        self.path = f"/workflow/runs/{run['id']}/actions"
        self.apply = dict(action="apply_draft", request_id="apply", entry_id=paused["current_entry_id"],
                          run_revision=1, revision=2)
        return paused, graph

    def test_apply_replaces_seats_and_old_votes_only_after_explicit_action(self):
        before, graph = self.paused()
        graph["nodes"][-1].update(agents=["gpt"], name="只定分歧", task="only decide open issues")
        graph["nodes"][2].update(agents=["gpt"], route_agent="gpt")
        self.save(graph)
        self.assertEqual(self.state(before)["entries"][-1]["members"], ["gemini", "gpt"])
        result = self.api("POST", self.path, self.apply)
        self.assertEqual(self.api("POST", self.path, self.apply), result)
        updated = self.state(before)
        self.assertEqual(updated["workflow_id"], before["workflow_id"])
        self.assertEqual(updated["input"], before["input"])
        self.assertEqual((updated["revision"], updated["status"]), (2, "waiting_human"))
        self.assertEqual(len(self.calls), 2)
        history, current = updated["entries"]
        self.assertEqual(history["node_name"], "返工讨论")
        self.assertEqual(history["votes"][0]["agent"], "gemini")
        self.assertEqual(current["node_name"], "只定分歧")
        self.assertEqual((current["members"], current["cursor"], current["votes"]), (["gpt"], 0, []))
        self.assertEqual(updated["nodes"]["review"]["agents"], ["gpt"])
        self.assert_rejected(409, self.api, "POST", self.path,
                             dict(action="resume", request_id="stale", entry_id=self.apply["entry_id"]))
        self.act(updated, "resume")
        after = self.done(updated)
        self.assertEqual([r[0] for r in self.calls[2:]], ["gpt", "gpt", "gpt"])
        self.assertIn("only decide open issues", self.calls[2][2])
        self.assertEqual(after["entries"][-1]["members"], ["gpt"])
        replay = self.api("POST", "/workflow/runs", dict(request_id="start", input="keep my request", revision=1))
        self.assertEqual(replay["id"], before["id"])

    def test_wrong_revision_invalid_draft_or_deleted_current_block_cannot_replace_run(self):
        before, graph = self.paused()
        self.save(graph)
        for data, code in [(dict(revision=1), 409), (dict(run_revision=3), 409), (dict(revision=True), 400),
                           (dict(entry_id=0), 409)]:
            with self.subTest(data=data):
                self.assert_rejected(code, self.api, "POST", self.path, dict(self.apply, **data))
        graph["nodes"][-1]["agents"] = []
        self.save(graph)
        self.assert_rejected(400, self.api, "POST", self.path, dict(self.apply, revision=3))
        self.save(canvas.graph())
        self.assert_rejected(409, self.api, "POST", self.path, dict(self.apply, revision=4))
        self.assertEqual(self.state(before), before)

    def test_upgrade_preserves_a_paused_legacy_snapshot_and_partial_vote(self):
        before, _ = self.paused()
        entry_id = before["current_entry_id"]
        with closing(sqlite3.connect(":memory:")) as db:
            self.service.db.backup(db)
            db.row_factory = sqlite3.Row
            db.execute("ALTER TABLE workflow_entries DROP COLUMN review_receipts")
            db.execute("""UPDATE workflow_runs SET snapshot=json_remove(snapshot,'$.nodes.talk.route_policy')
                          WHERE current_entry_id=?""", (entry_id,))
            original = db.execute("SELECT snapshot FROM workflow_runs WHERE current_entry_id=?", (entry_id,)).fetchone()[0]
            workflows.migrate(db)
            workflows.migrate(db)
            entry, run, _, node = self.service.workflows.context(db, entry_id)
            self.assertEqual(run["snapshot"], original)
            self.assertEqual(run["status"], "waiting_human")
            self.assertEqual(json.loads(entry["votes"]), before["entries"][-1]["votes"])
            self.assertIsNone(entry["review_receipts"])
            self.assertFalse(node["_collect"] or node["_reviewing"])

    def test_switch_split_vote_to_reviewer_keeps_evidence_and_requires_explicit_resume(self):
        graph = canvas.graph()
        panel = graph["nodes"][2]
        panel.update(agents=["gemini", "gpt"], route_policy="auto")
        self.save(graph)
        def runner(actor, role, prompt, *args, **kw):
            if actor == "gemini":
                self.calls.append((actor, role, prompt))
                return "缺少字段\n" + self.result("changes_requested"), str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, *args, **kw)
        self.service.runner = runner
        run = self.start()
        before = self.done(run, "waiting_human")
        self.assertEqual(before["entries"][-1]["route_state"], "awaiting_choice")
        panel.update(route_policy="reviewer", route_agent="claude")
        self.save(graph)
        self.act(run, "apply_draft", revision=2, run_revision=1)
        after = self.state(run)
        self.assertEqual((len(self.calls), after["status"]), (3, "waiting_human"))
        self.assertNotEqual(after["current_entry_id"], before["current_entry_id"])
        self.assertEqual(len(after["entries"][-2]["votes"]), 2)
        self.assertEqual([r["agent"] for r in after["entries"][-1]["receipts"]], ["gemini", "gpt"])
        self.assertEqual(after["entries"][-1]["votes"], [])
        self.act(run, "resume")
        final = self.done(run)
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gemini", "gpt", "claude"])
        self.assertIn("缺少字段", self.calls[-1][2])
        self.assertEqual(final["entries"][-1]["route_voters"], ["claude"])
        self.assertEqual(final["loop_counts"], {})

    def test_legacy_exclusion_cannot_block_a_writer_or_the_routing_reviewer(self):
        graph = canvas.graph()
        graph["nodes"][1].update(mode="worktree", agents=["gpt", "gemini"])
        panel = graph["nodes"][2]
        panel.update(agents=["gpt"], route_agent="gemini", exclude_previous_writer=True)
        validation = self.api("POST", "/workflow/validate", {"graph": graph})
        self.assertTrue(validation["valid"])
        self.assertFalse([w for w in validation["warnings"] if w["code"] == "no_reviewer"])
        self.save(graph)

        def runner(actor, role, prompt, native, cwd, *args, **kwargs):
            if role == "worktree":
                self.calls.append((actor, role, prompt))
                (cwd / actor).write_text(actor, "utf8")
                return self.result("completed"), str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, native, cwd, *args, **kwargs)

        self.service.runner = runner
        final = self.done(self.start())
        merged, review = final["entries"]
        self.assertTrue(merged["merge_commit"])
        self.assertEqual(review["members"], ["gpt"])
        self.assertEqual(review["route_voters"], ["gemini"])
        self.assertEqual([r[:2] for r in self.calls[2:]], [("gpt", "review"), ("gemini", "review")])
        for _, role, prompt, *_ in self.calls:
            if role == "review":
                self.assertIn("优先交叉审查", prompt)
                self.assertIn("@gpt、@gemini", prompt)
                self.assertIn("其他席位负责的分区", prompt)
                self.assertIn("@gpt · 主实现与共享接口", prompt)
                self.assertIn("@gemini · 独立验收用例和复测", prompt)
            else:
                self.assertNotIn("优先交叉审查", prompt)

    def test_solo_writer_reviews_once_even_with_legacy_exclusion(self):
        graph = canvas.graph()
        graph["nodes"][2].update(agents=["gpt"], route_agent="gpt", exclude_previous_writer=True)
        self.save(graph)
        self.done(self.start())
        self.assertEqual([r[:2] for r in self.calls], [("gpt", "single"), ("gpt", "review")])
        self.assertNotIn("优先交叉审查", self.calls[-1][2])

    def test_review_hint_defers_to_specific_duties_without_a_routing_reviewer(self):
        graph = canvas.graph()
        graph["nodes"][2].update(agents=["gpt", "gemini"], route_policy="auto",
                                 agent_overrides={"gpt": {"task": "复核自己负责的页面"}})
        self.save(graph)
        self.done(self.start())
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gpt", "gemini"])
        self.assertIn("复核自己负责的页面", self.calls[1][2])
        self.assertNotIn("复核自己负责的页面", self.calls[2][2])
        for call in self.calls[1:]:
            self.assertIn("优先交叉审查", call[2])
            self.assertIn("以明确要求为准", call[2])

    def test_future_node_change_keeps_current_progress_and_does_not_repeat_peer(self):
        before, graph = self.paused()
        graph["nodes"][2]["agents"] = ["gpt"]
        self.save(graph)
        self.api("POST", self.path, self.apply)
        after = self.state(before)
        self.assertEqual(after["current_entry_id"], before["current_entry_id"])
        self.assertEqual(after["entries"][-1]["cursor"], 1)
        self.act(after, "resume")
        self.wait(lambda _: len(self.calls) >= 3)
        self.assertEqual(self.calls[2][2].count("peer evidence"), 1)

    def test_reconfigured_step_keeps_the_actual_selected_edge_and_handoff(self):
        graph = canvas.graph()
        graph["nodes"].append(dict(id="gate", module="approval"))
        graph["nodes"][1]["inputs"] = ["gate"]
        graph["edges"][0]["target"] = "gate"
        graph["edges"].extend([dict(id="accept", source="gate", outcome="approved", target="write"),
                               dict(id="reject", source="gate", outcome="rejected", target="end")])
        self.save(graph)
        run = self.start()
        self.done(run, "waiting_human")
        def fail_once(*args, **kwargs):
            raise RuntimeError("pause before writing")
        self.service.runner = fail_once
        self.act(run, "select", outcome="approved", note="keep this gate handoff")
        before = self.done(run, "waiting_human")["entries"][-1]
        self.assertEqual(before["inputs"][0]["edge_id"], "accept")
        graph["nodes"][1]["task"] = "implement with the new plan"
        self.save(graph)
        self.act(run, "apply_draft", revision=2, run_revision=1)
        current = self.state(run)["entries"][-1]
        self.assertEqual(current["inputs"], before["inputs"])
        self.service.runner = self.run_turn
        self.act(run, "resume")
        self.done(run)
        self.assertIn("keep this gate handoff", self.calls[0][2])

    def test_user_pause_adopts_latest_draft_only_after_writer_exits(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def worker(*args, **kw):
            entered.set()
            release.wait(5)
            return self.result("completed"), str(uuid.uuid4())
        self.service.runner = worker
        value = canvas.graph()
        self.save(value)
        run = self.start()
        self.assertTrue(entered.wait(3))
        value["nodes"][1]["agents"] = ["gemini"]
        self.save(value)
        self.act(run, "pause")
        stopping = self.state(run)
        self.assertEqual((stopping["status"], stopping["revision"]), ("stopping", 1))
        release.set()
        paused = self.done(run, "waiting_human")
        self.assertEqual(paused["revision"], 2)
        self.assertEqual(paused["entries"][-1]["members"], ["gemini"])
        self.assertFalse(self.calls)
        self.service.runner = self.run_turn
        option = self.api("GET", "/stage-actions")["continuations"][0]
        self.send("补充要求再继续", continuation=option["token"])
        self.done(run)
        self.assertEqual(self.calls[0][0], "gemini")
        self.assertIn("补充要求再继续", self.calls[0][2])

    def test_bad_draft_does_not_undo_manual_pause_or_discard_interruption(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def worker(*args, **kw):
            entered.set()
            release.wait(5)
            return self.result("completed"), str(uuid.uuid4())
        self.service.runner = worker
        value = canvas.graph()
        self.save(value)
        run = self.start()
        self.assertTrue(entered.wait(3))
        value["edges"].pop()
        self.save(value)
        self.act(run, "pause")
        release.set()
        paused = self.done(run, "waiting_human")
        self.assertEqual(paused["revision"], 1)
        self.assertEqual(paused["wait_reason"]["code"], "draft_conflict")
        self.assertIn("本群默认 v2", paused["error"])
        with self.service.tx() as db:
            task = db.execute("SELECT status FROM runs WHERE workflow_entry_id=?", (paused["current_entry_id"],)).fetchone()
        self.assertEqual(task[0], "interrupted")
        self.assertEqual(self.api("GET", "/workflow")["revision"], 2)
        self.assertFalse(self.calls)
        self.save(canvas.graph())
        self.act(run, "apply_draft", revision=3, run_revision=1)
        repaired = self.state(run)
        self.assertEqual((repaired["status"], repaired["revision"]), ("waiting_human", 3))
        self.assertEqual(repaired["wait_reason"]["code"], "draft_applied")
        self.assertEqual(repaired["current_entry_id"], paused["current_entry_id"])

    def test_live_task_not_interrupted_by_apply(self):
        entered, release = threading.Event(), threading.Event()
        def runner(*args, **kw):
            entered.set()
            release.wait(5)
            return self.run_turn(*args, **kw)
        self.service.runner = runner
        graph = canvas.graph()
        self.save(graph)
        run = self.start()
        try:
            self.assertTrue(entered.wait(3))
            graph["nodes"][2]["agents"] = ["gpt"]
            self.save(graph)
            self.assert_rejected(409, self.act, run, "apply_draft", run_revision=1, revision=2)
        finally:
            release.set()
        self.done(run)
        self.assertEqual(self.calls[-1][0], "claude")

    def test_one_extra_final_brace_in_a_revision_does_not_need_another_turn(self):
        node = dict(mode="round_robin", _routes=[])
        value = dict(outcome="refine", proposal="保留 } 并修正")
        marker = json.dumps(value)
        def parse(raw):
            return workflows.result("[[WORKFLOW_RESULT " + raw + "]]", node, dict(proposal_version=1))
        expected = dict(value, proposal_version=1)
        self.assertEqual(parse(marker + "}"), expected)
        self.assertEqual(parse(json.dumps(dict(value, proposal_version=2))), expected)
        for bad in (marker + "}}", marker + marker, marker[:-1] + ',"outcome":"agree"}}', marker + "trailing",
                    json.dumps(dict(value, proposal="   ")), json.dumps(dict(value, outcome="agree")) + "}",
                    json.dumps(dict(value, edge_id="leave"))):
            with self.assertRaises(ValueError):
                parse(bad)
