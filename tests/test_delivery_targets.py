"""A supplement belongs to its intended seat, including when review happens later."""
import json
import threading
import unittest
import uuid

from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph


class DeliveryTests(FrameworkFixture, unittest.TestCase):
    def test_native_chat_receives_changed_roles_and_explicit_references_only(self):
        self.use_http()
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "global-A"})
        self.api("PATCH", "/participants/gpt", {"role_in_chat": "seat-A"})
        first = self.send("first-message-text", targets=["gpt"], visibility="directed")
        self.wait(lambda s: s["runs"][-1]["status"] == "completed")
        self.send("second-message-text", targets=["gpt"], visibility="directed")
        self.wait(lambda s: len(s["runs"]) == 2 and s["runs"][-1]["status"] == "completed")
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "global-B"})
        self.api("PATCH", "/participants/gpt", {"role_in_chat": ""})
        self.send("quoted", targets=["gpt"], visibility="directed", refs=[first["seq"]])
        self.wait(lambda s: len(s["runs"]) == 3 and s["runs"][-1]["status"] == "completed")
        initial, second, third = [call[2] for call in self.calls]
        for text in ("first-message-text", "global-A", "seat-A"):
            self.assertIn(text, initial)
            self.assertNotIn(text, second)
        self.assertIn("second-message-text", second)
        self.assertIn("global-B", third)
        self.assertIn("分工已清除", third)
        self.assertIn("first-message-text", third)
        self.assertNotIn("second-message-text", third)

    def test_retry_of_incremental_direct_message_rebuilds_for_a_new_native_session(self):
        self.use_http()
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "unchanged global card"})
        self.send("original goal", targets=["gpt"], visibility="directed")
        self.wait(lambda s: s["runs"][-1]["status"] == "completed")
        def fail_once(actor, role, prompt, native, *args, **kw):
            self.calls.append((actor, role, prompt, native))
            raise RuntimeError("disconnected")
        self.service.runner = fail_once
        self.send("second requirement", targets=["gpt"], visibility="directed")
        failed = self.wait(lambda s: s["runs"][-1]["status"] == "failed")["runs"][-1]
        self.assertNotIn("original goal", self.calls[-1][2])
        with self.service.tx() as db:
            db.execute("UPDATE session_routes SET native=? WHERE binding_id=(SELECT chat_id FROM runs WHERE id=?)",
                       (str(uuid.uuid4()), failed["id"]))
        self.service.runner = self.run_turn
        self.api("POST", "/participants/gpt/retry", {"run_id": failed["id"]})
        self.wait(lambda s: s["runs"][-1]["status"] == "completed")
        self.assertNotEqual(self.calls[-2][3], self.calls[-1][3])
        for text in ("unchanged global card", "original goal", "second requirement"):
            self.assertEqual(self.calls[-1][2].count(text), 1, text)

    def test_delivered_supplement_after_cutoff_does_not_hide_an_intervening_peer(self):
        from backend.framework import tagged
        self.send("initial-task", targets=["gpt"], visibility="directed")
        first = self.wait(lambda s: s["runs"][-1]["status"] == "completed")["runs"][-1]
        with self.service.tx() as db:
            tagged(db, self.rid, "message", "gemini", "unseen-peer")
            note = tagged(db, self.rid, "user", "user", "seen-supplement", event_type="user_interjection")
            # A frozen board may include a late user note, but not later peer replies.
            db.execute("UPDATE runs SET supplement_ids=? WHERE id=?", (json.dumps([note]), first["id"]))
        self.send("next-task", targets=["gpt"], visibility="directed")
        self.wait(lambda s: len(s["runs"]) == 2 and s["runs"][-1]["status"] == "completed")
        prompt = self.calls[-1][2]
        self.assertIn("unseen-peer", prompt)
        self.assertIn("next-task", prompt)
        self.assertNotIn("seen-supplement", prompt)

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
                definition["nodes"][2].update(agents=[reviewer], route_agent=reviewer)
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
        current["nodes"][2].update(agents=["gpt"], route_agent="gpt")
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

