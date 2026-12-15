"""Follow-up actions use the last completed snapshot, not the open editor draft."""

import unittest
from urllib.error import HTTPError

from tests import test_workflows as canvas
from tests.test_framework import FrameworkFixture


class ContinueTests(FrameworkFixture, unittest.TestCase):
    run_turn = canvas.WorkflowTests.run_turn
    result = canvas.WorkflowTests.result
    save = canvas.WorkflowTests.save
    start = canvas.WorkflowTests.start
    state = canvas.WorkflowTests.state
    done = canvas.WorkflowTests.done

    def setUp(self):
        super().setUp()
        self.use_http()
        self.save(canvas.graph())
        self.flow = self.done(self.start())
        self.path = f"/workflow/runs/{self.flow['id']}/actions"
        self.action = dict(request_id="once", action="followup", entry_id=self.flow["current_entry_id"])

    def test_one_click_reenters_last_node_once_without_a_composer_message(self):
        payload = dict(self.action, target="current")
        answer = self.api("POST", self.path, payload)
        self.assertEqual(self.api("POST", self.path, payload), answer)
        after = self.done(self.flow)
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "review"])
        self.assertEqual(after["current_entry_id"], answer["current_entry_id"])
        self.assertEqual(answer["node_id"], "review")
        self.assertEqual(self.calls[-1][1], "review")
        self.assertIn("接续任务", self.calls[-1][2])
        for body in (dict(payload, request_id="stale"), dict(payload, note="换内容")):
            with self.assertRaises(HTTPError) as error:
                self.api("POST", self.path, body)
            self.assertEqual(error.exception.code, 409)
        self.assertEqual(len(self.calls), 3)

    def test_select_frozen_block_with_new_instruction_and_keep_handoffs(self):
        edited = canvas.graph()
        edited["nodes"][1]["task"] = "草稿中尚未生效的任务"
        self.save(edited)
        result = self.api("POST", self.path, dict(self.action, target="node", node_id="write", note="继续检查交付"))
        after = self.done(self.flow)
        self.assertEqual(result["node_id"], "write")
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "write", "review"])
        self.assertEqual(after["workflow_id"], self.flow["workflow_id"])
        self.assertEqual(len(after["entries"][2]["inputs"]), 2)
        self.assertIn("继续检查交付", self.calls[2][2])
        self.assertNotIn("草稿中尚未生效的任务", self.calls[2][2])

    def test_smart_followup_routes_a_change_to_implementation_and_a_check_to_review(self):
        self.assertEqual(self.send("继续修改页面，增加深色模式")["node_id"], "write")
        finished = self.done(self.flow)
        check = dict(self.action, target="smart", entry_id=finished["current_entry_id"], note="只复查修改，不要再写代码")
        self.assertEqual(self.api("POST", self.path, check)["node_id"], "review")
        after = self.done(self.flow)
        self.assertEqual([e["node_id"] for e in after["entries"]], ["write", "review", "write", "review", "review"])

    def test_exact_stage_command_in_a_completed_canvas_respects_the_locked_graph(self):
        backend = canvas.graph()
        backend["nodes"][1].update(module="write_backend", task="写入接口")
        self.save(backend)
        run = self.done(self.start())
        message = self.send("修改后端")
        self.assertEqual((message["workflow_run_id"], message["node_id"]), (run["id"], "write"))
        self.assertEqual([e["node_id"] for e in self.done(run)["entries"]], ["write", "review", "write", "review"])

    def test_invalid_or_stale_action_cannot_change_the_run(self):
        for params in (dict(target="node", node_id="start"), dict(target="node", node_id="end"),
                       dict(target="node", node_id="other"), dict(target="node", node_id=[]),
                       dict(target="current", node_id="write"), dict(target="unknown"),
                       dict(target="smart", note=[]), dict(target="smart", note=" ")):
            with self.subTest(params=params), self.assertRaises(HTTPError) as error:
                self.api("POST", self.path, dict(self.action, **params))
            self.assertEqual(error.exception.code, 400)
        self.assertEqual(self.state(self.flow)["entries"], self.flow["entries"])
        self.done(self.start())
        with self.assertRaises(HTTPError) as error:
            self.api("POST", self.path, dict(self.action, target="current"))
        self.assertEqual(error.exception.code, 409)
