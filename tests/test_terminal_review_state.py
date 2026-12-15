"""A final approval must refer to one stable workspace version."""
import json
import unittest
import uuid

from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph


class ReviewStateTests(FrameworkFixture, unittest.TestCase):
    def start(self, drift):
        definition = graph()
        definition["nodes"][2]["agents"] = ["gemini", "claude"]
        self.api("PUT", "/workflow", dict(graph=definition, revision=self.api("GET", "/workflow")["revision"]))
        self.path = self.service.workspace(self.rid) / "source.txt"
        self.drift = drift
        self.invocations = []
        self.flow = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        return self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))

    def run_turn(self, actor, role, prompt, native, *args, **kw):
        self.invocations.append((actor, role, prompt))
        if role == "single":
            self.path.write_text("version 1", encoding="utf8")
            result = dict(outcome="completed")
        else:
            revision = self.path.read_text(encoding="utf8")
            if self.drift == "during" and actor == "claude":
                self.path.write_text("version 2", encoding="utf8")
                self.drift = None
            if self.drift == "interrupt" and actor == "claude":
                self.drift = None
                raise RuntimeError("模拟暂时中断")
            if self.drift == "malformed" and actor == "gemini" and len(self.invocations) < 4:
                return "没有有效出口", native or str(uuid.uuid4())
            result = dict(outcome="approved", completion=dict(reason="已核实版本 " + revision,
                        evidence=["读取文件版本 " + revision], remaining=[], unverified=[]))
        return "本次检查\n[[WORKFLOW_RESULT " + json.dumps(result) + "]]", native or str(uuid.uuid4())

    def current(self):
        return self.api("GET", f"/workflow/runs/{self.flow['id']}")

    def resume(self):
        self.api("POST", f"/workflow/runs/{self.flow['id']}/actions", dict(action="resume",
                 request_id=uuid.uuid4().hex, entry_id=self.current()["current_entry_id"]))
        return self.wait(lambda s: s["room"]["phase"] in ("paused", "done"))

    def assert_requires_new_votes(self):
        state = self.current()
        self.assertEqual(state["status"], "waiting_human")
        self.assertIn("版本", state["error"])
        last = state["entries"][-1]
        self.assertEqual((last["cursor"], last["votes"]), (0, []))
        self.assertFalse(any(e["event_type"] == "workflow_completed" for e in self.service.snapshot(self.rid)["events"]))
        self.assertEqual(self.resume()["room"]["phase"], "done")
        self.assertEqual([who for who, _, _ in self.invocations[-2:]], ["gemini", "claude"])
        self.assertEqual(len([role for _, role, _ in self.invocations if role == "single"]), 1)
        self.assertEqual([r["reason"] for r in self.current()["completion"]["reviews"]], ["已核实版本 version 2"] * 2)

    def test_changes_during_second_review_invalidate_the_panel(self):
        self.start("during")
        self.assert_requires_new_votes()

    def test_change_between_reviewers_invalidates_previous_vote(self):
        self.assertEqual(self.start("interrupt")["room"]["phase"], "paused")
        self.path.write_text("version 2", encoding="utf8")
        self.resume()
        self.assert_requires_new_votes()

    def test_invalid_output_does_not_advance_the_incremental_cursor(self):
        self.assertEqual(self.start("malformed")["room"]["phase"], "paused")
        self.assertEqual(self.resume()["room"]["phase"], "done")
        self.assertIn("模块说明", self.invocations[-2][2])
        self.assertIn("显式输入及本次交接", self.invocations[-2][2])
