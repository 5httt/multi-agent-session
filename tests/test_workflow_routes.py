"""Single-edge selection through the durable room dispatch API."""
import json
import unittest
import uuid

from backend import room_app, workflows, workflow_routes
from backend.workflow_assets import module_body
from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


def branches():
    value = graph()
    value["nodes"].append(dict(id="api", name="接口开发", module="implement", agents=["gpt"]))
    value["nodes"][2].update(output_conditions={"changes_requested": "有阻塞缺陷"})
    value["edges"][-1].update(label="修页面", condition="页面问题")
    value["edges"].extend([
        dict(id="api-fix", source="review", outcome="changes_requested", target="api",
             label="修接口", condition="数据问题", max_loops=1),
        dict(id="again", source="api", outcome="completed", target="review")])
    return value


class RoutingTests(FrameworkFixture, unittest.TestCase):
    def run_turn(self, actor, role, prompt, native, *args, **options):
        self.calls.append((actor, role, prompt))
        value = self.script.pop(0)
        return "证据\n[[WORKFLOW_RESULT " + json.dumps(value, ensure_ascii=False) + "]]", native or str(uuid.uuid4())

    def launch(self, value, *script):
        self.script = list(script)
        self.api("PUT", "/workflow", dict(graph=value, revision=self.api("GET", "/workflow")["revision"]))
        run = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.path = f'/workflow/runs/{run["id"]}'

    def state(self, status):
        self.wait(lambda _: self.api("GET", self.path)["status"] == status)
        return self.api("GET", self.path)

    def action(self, run, action, **options):
        return self.api("POST", self.path + "/actions", dict(action=action, entry_id=run["current_entry_id"],
                                                            request_id=uuid.uuid4().hex, **options))

    def test_graph_and_module_validation(self):
        review = branches()["nodes"][2]
        module = dict(name="审查", mode="review_panel", agents=["gpt"], route_policy="designated", route_agent="gpt",
                      outputs=["approved", "changes_requested", "clarify"], output_conditions={"clarify": "缺少信息"})
        self.assertEqual(module_body(module)["output_conditions"], {"clarify": "缺少信息"})
        for bad in (dict(route_agent="other"), dict(route_policy="unknown"), dict(outputs=["clarify"]),
                    dict(output_conditions={"clarify": "x"*501}), dict(output_conditions={"absent": "condition"})):
            with self.subTest(bad=bad), self.assertRaises(room_app.ApiError):
                module_body(module | bad)
        for edge in [dict(source="review", outcome="changes_requested", target="api"),
                     dict(source="review", outcome="changes_requested", target=None),
                     dict(source="start", outcome="next", target="review")]:
            value = branches()
            value["edges"].append(dict(edge, id="extra"))
            check = self.api("POST", "/workflow/validate", dict(graph=value))
            self.assertIn("invalid_edge", [e["code"] for e in check["errors"]])
        for config in (dict(route_policy="unknown"), dict(route_policy="designated", route_agent="other"),
                       dict(pause_outputs=["changes_requested"]), dict(output_conditions={"approved": []})):
            value = branches()
            value["nodes"][2] = review | config
            self.assertFalse(self.api("POST", "/workflow/validate", dict(graph=value))["valid"])

    def test_invalid_result_forms_cannot_choose_a_default(self):
        node = dict(mode="single", _routes=[dict(edge_id="ok", outcome="completed", terminal=False)])
        for marker in ('{"edge_id":"ok","edge_id":"ok"}', '{"edge_ids":["ok"],"outcome":"completed"}',
                       '{"edge_id":["ok"]}', '{"edge_id":"foreign"}', '{"edge_id":"ok","target":"end"}',
                       '{"edge_id":"ok","reason":true}', '{"edge_id":"ok","handoff":[]}',
                       '{"edge_id":"ok"}]]' + '\n' + '[[WORKFLOW_RESULT {"edge_id":"ok"}'):
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                workflows.result("[[WORKFLOW_RESULT " + marker + "]]", node, {})

    def test_loop_limit_restart_keeps_second_route_and_reply_does_not_run_twice(self):
        fix = dict(edge_id="api-fix", reason="修数据库", handoff="第二次修接口")
        done = dict(outcome="completed")
        self.launch(branches(), done, fix, done, fix, done, dict(outcome="approved", completion=review_details()))
        held = self.state("waiting_human")
        self.assertEqual(held["entries"][-1]["route_state"], "limited")
        self.assertEqual(held["loop_counts"], {"api-fix": 1})
        draft = self.api("GET", "/workflow")
        self.api("PUT", "/workflow", dict(graph=graph(), revision=draft["revision"]))
        self.service.close()
        self.service = room_app.RoomService(self.root, runner=self.run_turn, native_store=False)
        self.addCleanup(self.service.close)
        self.action(held, "resume")
        run = self.state("completed")
        self.assertEqual([e["node_id"] for e in run["entries"]], ["write", "review", "api", "review", "api", "review"])
        self.assertEqual(run["loop_counts"], {"api-fix": 2})
        self.assertEqual(run["entries"][-2]["inputs"][-1]["handoff"], "第二次修接口")

    def test_manual_policy_does_not_replay_writes_or_use_old_choice_for_next_entry(self):
        value = branches()
        value["nodes"][2].update(route_policy="manual")
        done = dict(outcome="completed")
        self.launch(value, done, dict(edge_id="d", handoff="只改前端页面"), done, dict(edge_id="c", completion=review_details()))
        waiting = self.state("waiting_human")
        self.assertEqual(waiting["entries"][-1]["route_state"], "awaiting_choice")
        self.assertEqual(waiting["wait_reason"]["code"], "route_choice")
        for retry in ("resume", "retry"):
            with self.assertRaises(room_app.ApiError):
                self.action(waiting, retry)
        self.action(waiting, "select", edge_id="api-fix", note="修正接口")
        held = self.state("waiting_human")
        self.assertEqual(held["entries"][1]["edge_id"], "api-fix")
        self.assertIsNone(held["entries"][-1]["edge_id"])
        self.assertEqual(held["entries"][1]["votes"][0]["edge_id"], "d")
        self.assertIn("修正接口", self.calls[2][2])
        self.assertNotIn("只改前端页面", self.calls[2][2])
        self.action(held, "select", edge_id="c", note="人工决定交付")
        self.assertEqual(self.state("completed")["completion"]["basis"], "manual")
        self.assertEqual(len(self.calls), 4)

    def test_human_gate_resume_limit_authorizes_only_the_pending_wire(self):
        value = graph()
        value["nodes"][2] = dict(id="review", module="approval")
        value["edges"][-1].update(outcome="rejected")
        self.launch(value, *[dict(outcome="completed") for _ in range(3)])
        self.action(self.state("waiting_human"), "select", edge_id="d")
        self.action(self.state("waiting_human"), "select", edge_id="d")
        held = self.state("waiting_human")
        self.assertEqual(held["entries"][-1]["route_state"], "limited")
        ack = self.action(held, "resume")
        self.assertNotEqual(ack["current_entry_id"], held["current_entry_id"])
        waiting = self.state("waiting_human")
        self.assertEqual(waiting["loop_counts"], {"d": 2})
        self.action(waiting, "select", edge_id="c")
        self.assertEqual(self.state("completed")["completion"]["basis"], "manual")

    def test_automatic_policy_overrides_module_designated_agent(self):
        body = dict(name="指定审查", mode="review_panel", agents=["claude", "gemini"],
                    route_policy="designated", route_agent="claude")
        res = self.service.framework.route("POST", "/api/workflow-modules", dict(name=body["name"], module=body))[1]
        value = graph()
        value["nodes"][2].update(module=res["id"], route_policy="auto")
        check = self.api("POST", "/workflow/validate", dict(graph=value))
        self.assertTrue(check["valid"], check["errors"])

    def test_excluded_decider_cannot_automatically_trigger_round_limit(self):
        value = graph()
        value["nodes"][2] = dict(id="review", module="discussion", agents=["gpt", "gemini"],
                                 route_policy="designated", route_agent="gpt",
                                 exclude_previous_writer=True, max_rounds=1)
        value["edges"][2].update(outcome="consensus")
        value["edges"][3].update(outcome="round_limit", target="end")
        self.launch(value, dict(outcome="completed"), dict(outcome="refine", proposal="修改方案", proposal_version=1))
        self.wait(lambda _: self.api("GET", self.path)["status"] != "running")
        run = self.api("GET", self.path)
        self.assertEqual(run["status"], "waiting_human")
        self.assertIn("指定选路席位", run["error"])
        self.assertEqual(run["entries"][-1]["route_state"], "awaiting_choice")

    def test_terminal_resume_cannot_publish_review_of_an_old_workspace(self):
        value = graph()
        value["edges"][2].update(max_loops=1)
        approve = dict(edge_id="c", completion=review_details())
        self.launch(value, dict(outcome="completed"), approve, approve, approve)
        self.action(self.state("completed"), "followup", target="current")
        held = self.state("waiting_human")
        self.assertEqual(held["entries"][-1]["route_state"], "limited")
        (self.service.workspace(self.rid) / "changed.py").write_text("updated", "utf8")
        ack = self.action(held, "resume")
        self.assertEqual(ack["status"], "waiting_human")
        stale = self.state("waiting_human")
        self.assertEqual(stale["wait_reason"]["code"], "stale_review")
        self.assertEqual(stale["entries"][-1]["votes"], [])
        self.assertIsNone(stale["entries"][-1]["edge_id"])
        self.assertEqual(stale["loop_counts"], {"c": 1})
        self.action(stale, "resume")
        verified = self.state("waiting_human")
        self.assertEqual(verified["entries"][-1]["route_state"], "limited")
        self.action(verified, "resume")
        self.assertEqual(self.state("completed")["loop_counts"], {"c": 2})

    def test_custom_review_outcome_and_terminal_checks_follow_exact_edge(self):
        value = branches()
        value["nodes"][2].update(outputs=["approved", "changes_requested", "release"])
        value["edges"].extend([dict(id="preview", source="review", outcome="release", target="api"),
                               dict(id="publish", source="review", outcome="release", target="end")])
        self.launch(value, dict(outcome="completed"), dict(edge_id="preview"), dict(outcome="completed"),
                    dict(edge_id="publish"), dict(edge_id="publish", completion=review_details()))
        run = self.state("completed")
        self.assertEqual([e["edge_id"] for e in run["entries"]], ["b", "preview", "again", "publish"])
        self.assertEqual([e["corrections"] for e in run["entries"]], [0, 0, 0, 1])
        self.assertEqual(run["completion"]["basis"], "panel")

    def test_auto_rework_waits_for_both_reviews_and_hands_off_both_findings(self):
        value = graph()
        value["nodes"][2].update(agents=["gemini", "gpt"], route_policy="auto")
        done = dict(outcome="completed")
        approve = dict(edge_id="c", completion=review_details())
        self.launch(value, done, dict(edge_id="d", handoff="补充失败用例"),
                    dict(edge_id="d", handoff="核对退出码"), done, approve, approve)
        self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))
        run = self.api("GET", self.path)
        self.assertEqual(run["entries"][1]["route_voters"], ["gemini", "gpt"])
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["loop_counts"], {"d": 1})
        for note in ("补充失败用例", "核对退出码"):
            self.assertIn(note, self.calls[3][2])
        self.assertEqual(len(run["completion"]["reviews"]), 2)

    def test_auto_review_disagreement_does_not_spend_a_loop_or_finish(self):
        value = graph()
        value["nodes"][2].update(agents=["gemini", "gpt"], route_policy="auto")
        self.launch(value, dict(outcome="completed"), dict(edge_id="d"),
                    dict(edge_id="c", completion=review_details()))
        run = self.state("waiting_human")
        self.assertEqual(run["entries"][-1]["route_state"], "awaiting_choice")
        self.assertEqual(len(run["entries"][-1]["votes"]), 2)
        self.assertEqual(run["loop_counts"], {})
        self.assertNotIn("completion", run)

    def test_review_uses_selected_destination_even_for_same_approved_outcome(self):
        value = graph()
        value["edges"].append(dict(id="next-stage", source="review", outcome="approved",
                                   target="write", condition="本阶段通过且下一阶段明确"))
        self.launch(value, dict(outcome="completed"), dict(edge_id="next-stage", handoff="实现第二阶段"),
                    dict(outcome="completed"), dict(edge_id="c", completion=review_details()))
        run = self.state("completed")
        self.assertEqual([e["edge_id"] for e in run["entries"]], ["b", "next-stage", "b", "c"])
        self.assertIn("实现第二阶段", self.calls[2][2])
        prompt = self.calls[1][2]
        self.assertNotIn("只在整体目标已满足时选 approved", prompt)
        self.assertNotIn("证据不足时选 changes_requested", prompt)
        self.assertIn("本阶段通过且下一阶段明确", prompt)
        self.assertIn("terminal=true", prompt)
        self.assertNotIn("completion", run["entries"][1]["votes"][0])
        self.assertEqual(run["completion"]["entry_id"], run["entries"][-1]["id"])

    def test_nonterminal_review_rejects_a_completion_report_in_text_result(self):
        node = dict(mode="review_panel", _routes=[
            dict(edge_id="next", outcome="stage_passed", terminal=False)])
        value = dict(edge_id="next", completion=review_details())
        with self.assertRaisesRegex(ValueError, "completion"):
            workflows.result("[[WORKFLOW_RESULT " + json.dumps(value) + "]]", node, {})

    def test_stage_limit_is_not_rework_and_can_only_resume_the_selected_wire(self):
        value = graph()
        value["nodes"][2]["outputs"] = ["approved", "changes_requested", "stage_passed"]
        value["edges"].append(dict(id="next", source="review", outcome="stage_passed",
                                   target="write", loop=True, max_loops=1))
        done, advance = dict(outcome="completed"), dict(edge_id="next")
        self.launch(value, done, advance, done, advance, done, dict(edge_id="c", completion=review_details()))
        held = self.state("waiting_human")
        self.assertEqual(held["wait_reason"]["label"], "已达阶段推进上限")
        self.assertNotIn("返工", held["error"])
        self.assertNotIn("completion", held)
        self.assertEqual(held["loop_counts"], {"next": 1})
        self.action(held, "resume")
        self.assertEqual(self.state("completed")["loop_counts"], {"next": 2})

    def test_stage_pass_cannot_point_to_end(self):
        value = graph()
        value["nodes"][2]["outputs"] = ["approved", "changes_requested", "stage_passed"]
        edge = dict(id="next", source="review", outcome="stage_passed", target="end")
        value["edges"].append(edge)
        errors = self.api("POST", "/workflow/validate", dict(graph=value))["errors"]
        self.assertTrue(any(e.get("edge_id") == "next" and "阶段通过" in e["message"] for e in errors))
        edge["target"] = "write"
        self.assertTrue(self.api("POST", "/workflow/validate", dict(graph=value))["valid"])

    def test_same_outcome_different_wires_no_consensus_and_majority_cannot_end_on_dissent(self):
        value = branches()
        value["nodes"][2].update(agents=["gpt", "gemini", "claude"], route_policy="majority")
        approve = dict(edge_id="c", completion=review_details())
        self.launch(value, dict(outcome="completed"), approve, approve, dict(edge_id="api-fix"))
        held = self.state("waiting_human")
        self.assertIn("终审", held["error"])
        self.assertEqual(len(held["entries"]), 2)
        self.assertNotIn("completion", held)
        self.action(held, "cancel")
        self.assertEqual(self.state("cancelled")["available_routes"], [])
        value["nodes"][2].update(agents=["gpt", "gemini"], route_policy="consensus")
        self.launch(value, dict(outcome="completed"), dict(edge_id="d"), dict(edge_id="api-fix"))
        held = self.state("waiting_human")
        self.assertIn("不一致", held["error"])
        self.assertEqual(held["loop_counts"], {})

    def test_designated_and_majority_decide_on_exact_wires(self):
        a, b = dict(outcome="changes_requested", edge_id="d"), dict(outcome="changes_requested", edge_id="api-fix")
        members = ["gpt", "gemini", "claude"]
        votes = [dict(v, agent=p) for v, p in zip([a,b,b], members)]
        node = dict(mode="review_panel", _routes=[dict(v, terminal=False) for v in (a,b)])
        for mode in ("single", "worktree"):
            for policy, expected in ((dict(route_policy="auto"), "d"),
                                     (dict(route_policy="designated", route_agent="gemini"), "api-fix"),
                                     (dict(route_policy="majority"), "api-fix")):
                block = dict(node, mode=mode, agents=members, outputs=["changes_requested"], **policy)
                workflow_routes.validate_policy(block)
                self.assertEqual(workflow_routes.decide(block, members, votes)[0]["edge_id"], expected)
        for policy, expected in ((dict(route_policy="designated", route_agent="gpt"), "d"),
                                 (dict(route_policy="majority"), "api-fix")):
            vote, reason = workflow_routes.decide(node | policy, members, votes)
            self.assertIsNone(reason)
            self.assertEqual(vote["edge_id"], expected)
        self.assertIsNone(workflow_routes.decide(node | dict(route_policy="majority"), members[:2], votes[:2])[0])

    def test_majority_shows_supporters_and_hands_off_only_their_notes(self):
        value = branches()
        value["nodes"][2].update(agents=["gpt", "gemini", "claude"], route_policy="majority")
        done = dict(outcome="completed")
        approve = dict(edge_id="c", completion=review_details())
        self.launch(value, done, dict(edge_id="api-fix", handoff="检查接口超时"),
                    dict(edge_id="d", handoff="重排页面"), dict(edge_id="api-fix", handoff="核对响应字段"),
                    done, approve, approve, approve)
        run = self.state("completed")
        self.assertEqual(run["entries"][1]["route_voters"], ["gpt", "claude"])
        self.assertIn("检查接口超时", self.calls[4][2])
        self.assertIn("核对响应字段", self.calls[4][2])
        self.assertNotIn("重排页面", self.calls[4][2])
        self.assertEqual(run["completion"]["basis"], "panel")

    def test_discussion_custom_vote_and_pause_cannot_masquerade_as_consensus(self):
        value = branches()
        value["nodes"][1] = dict(id="write", module="discussion", agents=["gpt","gemini"],
                                 outputs=["consensus","clarify"], pause_outputs=["clarify"], route_policy="auto")
        value["edges"][1]["outcome"] = "consensus"
        ask = dict(outcome="clarify", proposal_version=1)
        ok = dict(outcome="agree", proposal_version=1)
        self.launch(value, ask, ask, ok, ok, dict(edge_id="c", completion=review_details()))
        held = self.state("waiting_human")
        self.assertEqual((held["entries"][0]["outcome"], held["entries"][0]["route_state"]), ("clarify","paused"))
        self.assertEqual(held["loop_counts"], {})
        self.action(held, "resume")
        run = self.state("completed")
        self.assertEqual(len(run["entries"][0]["votes"]), 2)
        self.assertEqual(run["entries"][0]["edge_id"], "b")

    def test_only_selected_target_receives_handoff_and_returns_to_review(self):
        self.launch(branches(), dict(outcome="completed"),
                    dict(edge_id="api-fix", reason="字段缺失", handoff="修正字段类型"),
                    dict(outcome="completed"), dict(outcome="approved", completion=review_details()))
        run = self.state("completed")
        self.assertEqual([e["node_id"] for e in run["entries"]], ["write", "review", "api", "review"])
        self.assertEqual(run["loop_counts"], {"api-fix": 1})
        self.assertEqual(run["available_routes"], [])
        picked = run["entries"][1]
        self.assertEqual((picked["edge_id"], picked["outcome"], picked["target_node_id"], picked["outcome_label"]),
                         ("api-fix", "changes_requested", "api", "修接口"))
        for term in ("api-fix", "有阻塞缺陷", "数据问题", "修接口", "接口开发"):
            self.assertIn(term, self.calls[1][2])
        self.assertNotIn("api-fix", self.calls[0][2])
        self.assertIn("修正字段类型", self.calls[2][2])
        self.assertEqual(run["completion"]["basis"], "panel")

    def test_bad_choices_stop_after_one_correction_and_manual_selection_is_idempotent(self):
        self.launch(branches(), dict(outcome="completed"), dict(outcome="changes_requested"),
                    dict(outcome="approved", edge_id="api-fix", completion=review_details()),
                    dict(outcome="completed"), dict(outcome="approved", completion=review_details()))
        run = self.state("waiting_human")
        eid = run["current_entry_id"]
        self.assertEqual((len(self.calls), len(run["entries"]), run["loop_counts"]), (3, 2, {}))
        self.assertEqual(run["entries"][-1]["corrections"], 1)
        self.assertIsNone(run["entries"][-1]["edge_id"])
        self.assertEqual(self.api("GET", self.path + "/routes")["routes"], run["available_routes"])
        action = dict(action="select", request_id="once", entry_id=eid, outcome="changes_requested")
        for invalid in ({}, {"edge_id": "a"}, {"edge_id": ["d", "api-fix"]}, {"edge_id": "c"}):
            with self.assertRaises(room_app.ApiError):
                self.api("POST", self.path + "/actions", action | invalid)
        action.update(edge_id="api-fix", note="人工修接口")
        ack = self.api("POST", self.path + "/actions", action)
        self.assertEqual(ack, self.api("POST", self.path + "/actions", action))
        self.assertNotEqual(ack["current_entry_id"], eid)
        self.assertEqual(self.state("completed")["loop_counts"], {"api-fix": 1})
        self.assertEqual(len(self.calls), 5)
        self.assertIn("人工修接口", self.calls[3][2])
        with self.assertRaises(room_app.ApiError):
            self.api("POST", self.path + "/actions", action | dict(request_id="late"))
