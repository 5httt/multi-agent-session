"""Panel decisions, human intervention and trigger delivery on a temporary workbench."""

import json
import unittest
import uuid
from unittest.mock import patch
from urllib.error import HTTPError

from backend import triggers
from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


DONE = dict(outcome="completed")
PASS = dict(edge_id="c", completion=review_details())


class ReviewerRouting(FrameworkFixture, unittest.TestCase):
    """Execution receipts must never choose the next edge."""

    def run_turn(self, actor, role, prompt, native, cwd, notify, cancel, **options):
        self.calls.append((actor, role, prompt))
        answer = next(self.script)
        if isinstance(answer, Exception):
            raise answer
        text, value = answer
        return text + "\n[[WORKFLOW_RESULT " + json.dumps(value, ensure_ascii=False) + "]]", native or str(uuid.uuid4())

    def launch(self, step, *script, edges=None):
        self.script = iter(script)
        value = dict(nodes=[dict(id="start", kind="start"), dict(id="test", **step), dict(id="end", kind="end")],
                     edges=[dict(id="s", source="start", target="test", outcome="next"), *(edges or [
                         dict(id="c", source="test", outcome="approved", target="end"),
                         dict(id="d", source="test", outcome="changes_requested", target=None)])])
        self.api("PUT", "/workflow", dict(graph=value, revision=0))
        run = self.api("POST", "/workflow/runs", dict(request_id="first"))
        self.path = f'/workflow/runs/{run["id"]}'
        return self.settled()

    def settled(self):
        self.wait(lambda _: self.api("GET", self.path)["status"] in ("completed", "waiting_human"))
        return self.api("GET", self.path)

    def test_each_branching_block_defaults_to_its_own_first_seat(self):
        value = graph()
        value["edges"].append(dict(id="skip", source="write", outcome="completed", target="end"))
        value["nodes"][2]["agents"] = ["gemini", "gpt"]
        self.script = iter([("实现完成", DONE), ("交接审查", dict(edge_id="b")),
                            ("复测通过", DONE), ("核对通过", PASS)])
        self.api("PUT", "/workflow", dict(graph=value, revision=0))
        run = self.api("POST", "/workflow/runs", dict(request_id="first"))
        self.path = f'/workflow/runs/{run["id"]}'
        final = self.settled()
        self.assertEqual([e["reviewer"] for e in final["entries"]], ["gpt", "gemini"])
        self.assertEqual(final["status"], "completed", final["error"])
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gpt", "gpt", "gemini"])
        self.assertEqual([e["route_actor"] for e in final["entries"]], ["gpt", "gemini"])
        self.assertEqual(self.api("GET", "/workflow")["graph"], value)

    def test_external_group_reviewer_only_gets_the_routes_and_both_reports(self):
        run = self.launch(dict(module="review", agents=["gemini", "gpt"], route_agent="claude"),
                          ("甲发现阻塞", DONE), ("乙认为已修复", DONE), ("核对后的结论", PASS))
        self.assertEqual([r[0] for r in self.calls], ["gemini", "gpt", "claude"])
        for _, _, prompt in self.calls:
            self.assertEqual(prompt.count("优先交叉审查"), 1)
            self.assertIn("@gemini、@gpt、@claude", prompt)
        for _, _, prompt in self.calls[:-1]:
            self.assertNotIn("workflow_select_route", prompt)
            self.assertNotIn("edge_id", prompt)
        self.assertIn("甲发现阻塞", self.calls[-1][2])
        self.assertIn("乙认为已修复", self.calls[-1][2])
        self.assertIn("workflow_select_route", self.calls[-1][2])
        self.assertEqual(run["status"], "completed", run["error"])
        entry = run["entries"][0]
        self.assertEqual(entry["route_voters"], ["claude"])
        self.assertEqual([r["agent"] for r in entry["receipts"]], ["gemini", "gpt"])
        self.assertEqual([r["agent"] for r in run["completion"]["reviews"]], ["claude"])

    def test_in_panel_reviewer_goes_last_once(self):
        run = self.launch(dict(module="review", agents=["gemini", "gpt"], route_agent="gemini"),
                          ("复测发现问题", DONE), ("请返修", dict(edge_id="d", reason="没有表头")))
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gemini"])
        self.assertEqual(run["entries"][0]["route_actor"], "gemini")
        self.assertEqual(run["entries"][0]["edge_id"], "d")
        self.assertNotIn("completion", run)

    def test_discussion_refines_then_consensus_only_then_reviewer_picks_wire(self):
        edges = [dict(id="a", source="test", outcome="consensus", target="end"),
                 dict(id="b", source="test", outcome="blocked", target=None)]
        run = self.launch(dict(module="discussion", agents=["gpt"], route_agent="gemini",
                               outputs=["consensus", "blocked"]),
                          ("修订", dict(outcome="refine", proposal="保留导出表头")),
                          ("同意第二版", dict(outcome="agree")),
                          ("仍需确认", dict(edge_id="b", reason="有疑问")), edges=edges)
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gpt", "gemini"])
        self.assertIn("保留导出表头", self.calls[-1][2])
        self.assertIn("本块只有你一个讨论席位", self.calls[0][2])
        self.assertNotIn("本块讨论席位", self.calls[-1][2])
        self.assertIn("回执裁决", self.calls[-1][2])
        for _, _, prompt in self.calls:
            self.assertNotIn("优先交叉审查", prompt)
            self.assertNotIn("proposal_version", prompt)
        self.assertEqual(run["entries"][0]["receipts"][0]["proposal_version"], 2)
        self.assertEqual(run["entries"][0]["edge_id"], "b")

    def test_discussion_correction_requests_missing_revision_not_a_version(self):
        run = self.launch(dict(module="discussion", agents=["gpt"]),
                          ("方案 v3", dict(outcome="refine", proposal_version=3)),
                          ("补充修订", dict(outcome="refine", proposal="新增空值检查")),
                          ("已确认", dict(outcome="agree")),
                          edges=[dict(id="a", source="test", outcome="consensus", target="end")])
        self.assertEqual(run["status"], "completed", run["error"])
        self.assertEqual(run["entries"][0]["corrections"], 1)
        self.assertIn("refine 必须给出 proposal 修订正文", self.calls[1][2])
        self.assertNotIn("proposal_version", self.calls[1][2])

    def test_discussion_retry_keeps_peer_votes_and_drops_the_old_control_line(self):
        invalid = dict(outcome="refine", proposal_version=3)
        held = self.launch(dict(module="discussion", agents=["gemini", "gpt", "claude"]),
                           ("甲已核对", dict(outcome="agree")), ("乙已核对", dict(outcome="agree")),
                           ("修订 A", invalid), ("上次意见待核对", invalid),
                           ("核对后同意", dict(outcome="agree")),
                           edges=[dict(id="a", source="test", outcome="consensus", target="end")])
        self.assertEqual(held["status"], "waiting_human")
        self.api("POST", self.path + "/actions", dict(request_id="retry", action="retry", entry_id=held["current_entry_id"]))
        run = self.settled()
        self.assertEqual(run["status"], "completed", run["error"])
        self.assertEqual([c[0] for c in self.calls], ["gemini", "gpt", "claude", "claude", "claude"])
        self.assertIn("上次意见待核对", self.calls[-1][2])
        self.assertNotIn("proposal_version", self.calls[-1][2])
        self.assertEqual([v["proposal_version"] for v in run["entries"][0]["votes"]], [1, 1, 1])

    def test_reviewer_retry_keeps_completed_work(self):
        run = self.launch(dict(mode="single", agents=["gpt"], route_agent="claude",
                               outputs=["approved", "changes_requested"]),
                          ("验收回执", DONE), RuntimeError("review offline"), ("验证完成", PASS))
        self.assertEqual(run["status"], "waiting_human")
        self.assertEqual(run["entries"][0]["reviewer"], "claude")
        self.api("POST", self.path + "/actions", dict(request_id="again", action="resume", entry_id=run["current_entry_id"]))
        self.assertEqual(self.settled()["status"], "completed")
        self.assertEqual([r[0] for r in self.calls], ["gpt", "claude", "claude"])
        self.assertIn("验收回执", self.calls[-1][2])

    def test_single_wire_in_a_capped_discussion_is_automatic(self):
        run = self.launch(dict(module="discussion", agents=["gpt", "gemini"], max_rounds=2),
                          ("同意", dict(outcome="agree", proposal_version=1)),
                          ("已确认", dict(outcome="agree", proposal_version=1)),
                          edges=[dict(id="a", source="test", outcome="consensus", target="end")])
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gemini"])
        self.assertEqual(run["status"], "completed")
        entry, = run["entries"]
        self.assertEqual(entry["edge_id"], "a")
        self.assertIsNone(entry["reviewer"])
        self.assertIsNone(entry["route_actor"])

    def test_plan_history_keeps_consensus_distinct_from_the_reviewers_decision(self):
        run = self.launch(dict(module="discussion", agents=["gemini", "gpt"],
                               outputs=["consensus", "clarify"], pause_outputs=["clarify"]),
                          ("采用方案甲", dict(outcome="agree", proposal_version=1)),
                          ("同意甲", dict(outcome="agree", proposal_version=1)),
                          ("等待业务确认", dict(outcome="clarify")),
                          edges=[dict(id="a", source="test", outcome="consensus", target="end")])
        self.assertEqual(run["entries"][0]["outcome"], "clarify")
        self.assertEqual(run["entries"][0]["route_actor"], "gemini")
        plans = self.api("GET", "/plan-history")["plans"]
        self.assertEqual(len(plans), 1)
        plan = self.api("GET", "/plan-history/" + plans[0]["id"])["plan"]
        self.assertEqual(plan["body"], "@gemini\n采用方案甲\n\n@gpt\n同意甲")
        self.assertEqual(plan["event_id"], run["entries"][0]["receipts"][-1]["event_id"])

    def test_tampered_execution_receipt_cannot_take_a_wire(self):
        run = self.launch(dict(module="review", agents=["gpt"], route_agent="claude"),
                          ("越权", PASS), ("再试", dict(edge_id="d")))
        self.assertEqual([r[0] for r in self.calls], ["gpt", "gpt"])
        self.assertEqual(run["status"], "waiting_human")
        self.assertIn("不得选择连线", run["error"])
        entry, = run["entries"]
        self.assertEqual(entry["receipts"], [])
        self.assertIsNone(entry["edge_id"])
        self.assertNotIn("completion", run)

    def test_manual_choice_cannot_turn_partial_receipt_into_an_endorsement(self):
        run = self.launch(dict(module="discussion", agents=["gemini", "gpt"], outputs=["consensus", "blocked"]),
                          ("初步证据", dict(outcome="agree", proposal_version=1, handoff="未核验")), RuntimeError("掉线"),
                          edges=[dict(id="a", source="test", outcome="consensus", target="end"),
                                 dict(id="b", source="test", outcome="blocked", target=None)])
        self.assertEqual(run["status"], "waiting_human")
        self.api("POST", self.path + "/actions",
                 dict(action="select", entry_id=run["current_entry_id"], request_id="choose", edge_id="a"))
        entry, = self.settled()["entries"]
        self.assertEqual(entry["route_actor"], "user")
        self.assertEqual(entry["route_voters"], [])
        self.assertFalse(entry["handoff"])
        self.assertEqual(entry["votes"][0]["handoff"], "未核验")

    def test_reviewer_cannot_switch_to_fallback_when_unavailable(self):
        self.api("PATCH", "/discussion", dict(auto_takeover=True, fallback_seats={"review":["gemini"]}))
        run = self.launch(dict(module="review", agents=["gpt"], route_agent="claude"),
                          ("发现问题", DONE), RuntimeError("HTTP 503"))
        self.assertEqual([r[0] for r in self.calls], ["gpt", "claude"])
        self.assertEqual(run["status"], "waiting_human")
        self.assertTrue(run["entries"][0]["reviewing"])
        self.assertEqual(run["entries"][0]["receipts"][0]["agent"], "gpt")

    def test_missing_reviewer_must_be_fixed_before_dispatch(self):
        value = graph()
        value["nodes"][2]["route_agent"] = "elsewhere"
        checked = self.api("POST", "/workflow/validate", dict(graph=value))
        self.assertFalse(checked["valid"])
        self.assertTrue(any(e.get("agent") == "elsewhere" and e["code"] == "missing_agent" for e in checked["errors"]))
        self.assertFalse(self.calls)


class ReviewInteractions(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("backend.triggers.listen"))
        super().setUp()
        self.use_http()
        value = graph()
        value["nodes"][2].update(agents=["gemini", "claude"], route_policy="auto",
                                 outputs=["approved", "changes_requested", "stage_passed", "needs_human"])
        value["edges"].extend([
            dict(id="next", source="review", outcome="stage_passed", target="write", max_loops=1),
            dict(id="ask", source="review", outcome="needs_human", target=None),
        ])
        self.api("PUT", "/workflow", dict(graph=value, revision=self.api("GET", "/workflow")["revision"]))
        for event in ("stage_passed", "review_changes", "review_approved", "workflow_completed"):
            self.api("POST", "/triggers", dict(event=event, action=dict(type="record_only")))

    def run_turn(self, actor, role, prompt, native, *args, **options):
        self.calls.append((actor, prompt))
        vote = json.dumps(next(self.script), ensure_ascii=False)
        return f"证据\n[[WORKFLOW_RESULT {vote}]]", native or str(uuid.uuid4())

    def launch(self, *votes):
        self.script = iter(votes)
        run = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.path = f'/workflow/runs/{run["id"]}'
        return self.settled("waiting_human")

    def settled(self, status):
        self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))
        state = self.api("GET", self.path)
        self.assertEqual(state["status"], status, state.get("error"))
        return state

    def check_events(self, *expected):
        triggers.tick(self.service)
        self.assertCountEqual([row["event"] for row in self.api("GET", "/triggers")["log"]], expected)

    def test_only_reviewer_resumes_after_clarification_and_fires_completion_once(self):
        draft = self.api("GET", "/workflow")
        draft["graph"]["nodes"][2].update(route_policy="reviewer", route_agent="claude")
        self.api("PUT", "/workflow", dict(graph=draft["graph"], revision=draft["revision"]))
        held = self.launch(DONE, DONE, dict(edge_id="ask", reason="请确认时区"), PASS)
        entry = held["entries"][-1]
        self.assertEqual(entry["route_state"], "paused")
        self.assertEqual([r["agent"] for r in entry["receipts"]], ["gemini"])
        self.check_events()
        self.send("采用 UTC")
        action = dict(action="resume", entry_id=held["current_entry_id"], request_id="resume")
        self.api("POST", self.path + "/actions", action)
        finished = self.settled("completed")
        self.api("POST", self.path + "/actions", action)
        self.assertEqual([actor for actor, _ in self.calls], ["gpt", "gemini", "claude", "claude"])
        self.assertIn("采用 UTC", self.calls[-1][1])
        self.assertEqual([r["agent"] for r in finished["completion"]["reviews"]], ["claude"])
        self.check_events("review_approved", "workflow_completed")

    def test_split_panel_manual_rework_only_forwards_selected_handoff(self):
        held = self.launch(DONE, dict(edge_id="next", handoff="进入新阶段"),
                           dict(edge_id="d", handoff="修复缺失字段"), DONE, PASS, PASS)
        self.assertEqual(held["entries"][-1]["route_state"], "awaiting_choice")
        self.assertEqual(held["loop_counts"], {})
        self.check_events()
        choice = dict(action="select", entry_id=held["current_entry_id"], edge_id="d", request_id="rework")
        with self.assertRaises(HTTPError) as rejected:
            self.api("POST", self.path + "/actions", dict(choice, outcome="stage_passed", request_id="invalid"))
        with rejected.exception as response:
            self.assertEqual(response.code, 400)
        self.api("POST", self.path + "/actions", choice)
        finished = self.settled("completed")
        self.api("POST", self.path + "/actions", choice)
        with self.assertRaises(HTTPError) as stale:
            self.api("POST", self.path + "/actions", dict(choice, edge_id="next", request_id="late"))
        with stale.exception as response:
            self.assertEqual(response.code, 409)
        self.assertEqual(finished["loop_counts"], {"d": 1})
        self.assertEqual([e["edge_id"] for e in finished["entries"]], ["b", "d", "b", "c"])
        self.assertEqual(finished["entries"][1]["route_voters"], ["claude"])
        self.assertEqual(finished["entries"][1]["route_actor"], "user")
        self.assertEqual(len(self.calls), 6)
        self.assertIn("修复缺失字段", self.calls[3][1])
        self.assertNotIn("进入新阶段", self.calls[3][1])
        self.check_events("review_changes", "review_approved", "workflow_completed")

    def test_panel_resumes_after_human_input_without_replaying_implementation(self):
        held = self.launch(DONE, dict(edge_id="ask", reason="请确认时区"),
                           dict(edge_id="ask", reason="请确认编码"), PASS, PASS)
        self.assertEqual(held["entries"][-1]["route_state"], "paused")
        for reason in ("请确认时区", "请确认编码"):
            self.assertIn(reason, held["wait_reason"]["message"])
        self.check_events()
        self.send("采用 UTC 和 UTF-8")
        self.assertEqual(self.api("GET", self.path)["status"], "waiting_human")
        self.api("POST", self.path + "/actions",
                 dict(action="resume", entry_id=held["current_entry_id"], request_id="resume"))
        finished = self.settled("completed")
        self.assertEqual([actor for actor, _ in self.calls], ["gpt", "gemini", "claude", "gemini", "claude"])
        for _, prompt in self.calls[3:]:
            self.assertIn("采用 UTC 和 UTF-8", prompt)
        self.assertEqual(finished["completion"]["entry_id"], held["current_entry_id"])
        self.assertEqual(finished["completion"]["basis"], "panel")
        self.assertEqual([r["agent"] for r in finished["completion"]["reviews"]], ["gemini", "claude"])
        self.check_events("review_approved", "workflow_completed")

    def test_limited_stage_emits_once_only_after_resume(self):
        advance = dict(edge_id="next", handoff="继续下一阶段")
        held = self.launch(DONE, advance, advance, DONE, advance, advance, DONE, PASS, PASS)
        self.assertEqual(held["entries"][-1]["route_state"], "limited")
        self.assertEqual(held["loop_counts"], {"next": 1})
        self.check_events("stage_passed")
        resume = dict(action="resume", entry_id=held["current_entry_id"], request_id="extra-stage")
        self.api("POST", self.path + "/actions", resume)
        self.api("POST", self.path + "/actions", resume)
        finished = self.settled("completed")
        self.assertEqual(finished["loop_counts"], {"next": 2})
        self.assertEqual(len(self.calls), 9)
        self.check_events("stage_passed", "stage_passed", "review_approved", "workflow_completed")
