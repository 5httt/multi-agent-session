"""A supplement belongs to its intended seat, including when review happens later."""
import json
import threading
import unittest
import uuid

from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph


class DeliveryTests(FrameworkFixture, unittest.TestCase):
    def block_writer(self, role, reviewer=None):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def runner(actor, job, prompt, native, cwd, callback, cancel, **kw):
            if job == role and not entered.is_set():
                entered.set()
                release.wait(6)
            if role != "single":
                return self.run_turn(actor, job, prompt, native, cwd, callback, cancel, **kw)
            self.calls.append((actor, job, prompt, native))
            result = (dict(outcome="completed") if job == "single" else
                      dict(outcome="approved", completion=dict(reason="验收满足要求", evidence=["已核对内容"],
                                                             remaining=[], unverified=[])))
            return f"本次 {job} 的结果\n[[WORKFLOW_RESULT {json.dumps(result)}]]", native or str(uuid.uuid4())

        self.service.runner = runner
        if role == "single":
            draft = self.api("GET", "/workflow")
            definition = graph()
            if reviewer:
                definition["nodes"][2]["agents"] = [reviewer]
            self.api("PUT", "/workflow", dict(graph=definition, revision=draft["revision"]))
            self.flow = self.api("POST", "/workflow/runs", dict(request_id="start"))
        else:
            self.api("PATCH", "/discussion", dict(max_rounds=1, manual_approval=True))
            self.send("实现后端")
            self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
            self.api("POST", "/proposals/1/approve", {"scope": "backend"})
        self.assertTrue(entered.wait(4))
        return release

    def test_reviewer_is_not_a_receipt_for_the_original_writer(self):
        release = self.block_writer("backend")
        mid = self.send("新增格式约束")["seq"]
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "done")
        state = self.api("GET", "/stage-actions")
        self.assertEqual([(m["id"], m["targets"]) for m in state["pending_supplements"]], [(mid, ["gpt"])])
        seats = {s["seat"]: s["status"] for s in state["supplement_deliveries"][0]["recipients"]}
        self.assertEqual(seats, {"gpt": "pending", "claude": "replied"})
        self.api("POST", "/advance", state["actions"][0])
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertEqual(self.api("GET", "/stage-actions")["pending_supplements"], [])
        self.assertIn("新增格式约束", self.calls[-1][2])

    def test_workflow_reviewer_does_not_clear_late_writer_or_directed_notes(self):
        release = self.block_writer("single")
        mid = self.send("新增格式约束")["seq"]
        request = dict(text="仅交原作者", targets=["gpt"], visibility="directed", task="write", client_request_id="directed")
        directed = self.api("POST", "/messages", request)["seq"]
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIn("新增格式约束", self.calls[1][2])
        self.assertNotIn("仅交原作者", self.calls[1][2])
        state = self.api("GET", "/stage-actions")
        self.assertEqual([(m["id"], m["targets"]) for m in state["pending_supplements"]],
                         [(mid, ["gpt"]), (directed, ["gpt"])])
        self.assertEqual(state["pending_supplements"][0]["node_id"], "write")
        self.assertEqual(self.api("POST", "/messages", request)["delivery"], "pending")
        self.api("POST", f"/workflow/runs/{self.flow['id']}/actions",
                 dict(request_id="resend", entry_id=state["current_entry_id"], action="followup",
                      target="node", node_id="write"))
        self.wait(lambda s: s["room"]["phase"] == "done" and len(s["runs"]) >= 4)
        self.assertIn("新增格式约束", self.calls[2][2])
        self.assertIn("仅交原作者", self.calls[2][2])
        self.assertNotIn("仅交原作者", self.calls[3][2])
        self.assertEqual(self.api("GET", "/stage-actions")["pending_supplements"], [])
        self.assertEqual(self.api("POST", "/messages", request)["delivery"], "delivered")

    def test_review_by_same_agent_does_not_claim_writer_delivery(self):
        release = self.block_writer("single", reviewer="gpt")
        mid = self.send("仅写入时处理")["seq"]
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "done")
        state = self.api("GET", "/stage-actions")
        self.assertEqual(state["pending_supplements"][0]["id"], mid)
        self.assertIn({"seat":"gpt", "status":"pending"}, state["supplement_deliveries"][0]["recipients"])
        self.api("POST", f"/workflow/runs/{self.flow['id']}/actions",
                 dict(request_id="repeat", entry_id=state["current_entry_id"], action="followup",
                      target="node", node_id="write"))
        self.wait(lambda s: s["room"]["phase"] == "done" and len(s["runs"]) >= 4)
        self.assertIn("仅写入时处理", self.calls[2][2])
        self.assertEqual(self.api("GET", "/stage-actions")["pending_supplements"], [])

    def test_pending_during_failed_attempt_and_same_turn_delivery(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def runner(actor, role, prompt, native, *args, **kw):
            self.calls.append(prompt)
            if len(self.calls) == 1:
                entered.set()
                release.wait(5)
                return "[[LIST_MESSAGES 1]]", str(uuid.uuid4())
            if len(self.calls) == 2:
                raise RuntimeError("模拟客户端断开")
            if role == "single":
                return '已处理\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', native or str(uuid.uuid4())
            return ('复核通过\n[[WORKFLOW_RESULT {"outcome":"approved","completion":{"reason":"核对了全部内容",'
                    '"evidence":["模拟验收通过"],"remaining":[],"unverified":[]}}]]', native or str(uuid.uuid4()))

        self.service.runner = runner
        draft = self.api("GET", "/workflow")
        self.api("PUT", "/workflow", dict(graph=graph(), revision=draft["revision"]))
        run = self.api("POST", "/workflow/runs", dict(request_id="failed"))
        self.assertTrue(entered.wait(4))
        mid = self.send("ADDITIONAL", targets=["gpt"], visibility="directed", task="write")["seq"]
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "paused")
        self.assertNotIn("ADDITIONAL", self.calls[0])
        self.assertIn("ADDITIONAL", self.calls[1])
        state = self.api("GET", "/stage-actions")
        self.assertEqual(state["pending_supplements"][0]["id"], mid)
        self.assertEqual(state["supplement_deliveries"][0]["recipients"][0]["status"], "failed")
        self.api("POST", f"/workflow/runs/{run['id']}/actions", dict(request_id="resume", action="resume",
                 entry_id=run["current_entry_id"]))
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIn("ADDITIONAL", self.calls[2])
        self.assertNotIn("ADDITIONAL", self.calls[3])
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_same_native_across_nodes_avoids_self_replay_and_accepts_public_mentions(self):
        current = graph()
        current["nodes"][2]["agents"] = ["gpt"]
        draft = self.api("GET", "/workflow")
        self.api("PUT", "/workflow", dict(graph=current, revision=draft["revision"]))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def runner(actor, role, prompt, native, *args, **kw):
            self.calls.append((actor, role, prompt, native))
            if role == "direct":
                return "PEER-ADVICE", str(uuid.uuid4())
            if role == "single":
                entered.set()
                release.wait(5)
                return 'OWN-WORK\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', str(uuid.uuid4())
            return ('验收通过\n[[WORKFLOW_RESULT {"outcome":"approved","completion":{"reason":"依据已核对",'
                    '"evidence":["本地测试通过"],"remaining":[],"unverified":[]}}]]', native)

        self.service.runner = runner
        self.api("POST", "/workflow/runs", dict(request_id="share", input="USER-GOAL"))
        self.assertTrue(entered.wait(4))
        self.send("@claude 请给建议")
        self.wait(lambda s: any(e["text"] == "PEER-ADVICE" for e in s["events"]))
        release.set()
        self.wait(lambda s: s["room"]["phase"] == "done")
        self.assertIn("PEER-ADVICE", self.calls[-1][2])
        self.assertNotIn("OWN-WORK", self.calls[-1][2])
        self.assertNotIn("USER-GOAL", self.calls[-1][2])

    def test_successful_native_continuation_filters_previous_peer_and_own_reply(self):
        def runner(actor, role, prompt, native, *args, **kw):
            self.calls.append((actor, prompt))
            return f"REPLY-{actor}-{len(self.calls)}", native or str(uuid.uuid4())

        self.service.runner = runner
        for i, pid in enumerate(["claude", "gpt", "claude", "gpt"], 1):
            self.send(f"prompt-{i}", targets=[pid], visibility="directed")
            self.wait(lambda s: len(s["runs"]) == i and s["runs"][-1]["status"] == "completed")
        prompts = [p for _, p in self.calls]
        self.assertIn("REPLY-claude-1", prompts[1])
        self.assertNotIn("REPLY-claude-1", prompts[3])
        self.assertNotIn("REPLY-gpt-2", prompts[3])
        self.assertIn("REPLY-claude-3", prompts[3])

