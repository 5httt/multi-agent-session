"""Delegated gate choices through the real room queue and an offline contact."""

import unittest

from tests import test_liaison_dispatch as dispatch
from tests.test_framework import FrameworkFixture


class LiaisonRouteTests(FrameworkFixture, unittest.TestCase):
    save = dispatch.DispatchTests.save
    save_approval = dispatch.DispatchTests.save_approval
    run_turn = dispatch.DispatchTests.run_turn
    contact = dispatch.DispatchTests.contact

    def setUp(self):
        super().setUp()
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.commands, self.prompts, self.receipts = [], [], []

    def start_gate(self):
        run = self.api("POST", "/workflow/runs", dict(request_id="sample"))
        self.path = f"/workflow/runs/{run['id']}"
        self.wait(lambda _: self.api("GET", self.path)["status"] == "waiting_human")
        return self.api("GET", self.path)

    def test_rework_uses_frozen_wire_and_delivers_attachment_once(self):
        self.use_http()
        self.save(dict(
            nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                   dict(id="render", module="implement", agents=["claude"], name="生成样片"),
                   dict(id="gate", module="approval", name="样片确认")],
            edges=[dict(id="begin", source="start", outcome="next", target="render"),
                   dict(id="preview", source="render", outcome="completed", target="gate"),
                   dict(id="accept", source="gate", outcome="approved", target="end"),
                   dict(id="redo", source="gate", outcome="rejected", target="render", max_loops=1)]))
        gate = self.start_gate()
        self.save_approval()  # Changes the draft only. Its rejection wire would end the run.
        file = self.api("POST", "/attachments?name=shots.md", b"notes", content_type="text/markdown")
        request = dict(action="select_route", target="redo")
        note = "样片打回，按附件重排镜头"
        source = self.contact(note, dict(action="get_status"), request, request, attachment_ids=[file["id"]])
        status, first, again = self.receipts
        self.assertIsInstance(status.get("route_targets"), dict)
        self.assertEqual(set(status["route_targets"]), {"accept", "redo"})
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(again["replayed"])
        self.assertEqual(first["seq"], again["seq"])
        self.wait(lambda _: self.api("GET", self.path)["status"] == "waiting_human")
        run = self.api("GET", self.path)
        self.assertNotEqual(run["current_entry_id"], gate["current_entry_id"])
        self.assertEqual([e["node_id"] for e in run["entries"]], ["render", "gate", "render", "gate"])
        self.assertEqual(run["entries"][1]["edge_id"], "redo")
        self.assertEqual(run["loop_counts"], {"redo": 1})
        self.assertEqual([(a, r) for a, r, *_ in self.calls], [("claude", "single")] * 2)
        prompt = self.calls[-1][2]
        self.assertEqual(prompt.count(note), 1)
        self.assertIn("shots.md", prompt)
        self.assertEqual(prompt.count(file["id"]), 1)
        with self.service.condition:
            forwarded = self.service.db.execute("SELECT forwarded_from FROM events WHERE id=?", (first["seq"],)).fetchone()
            self.assertEqual(forwarded[0], source)

    def test_explicit_approval_dispatches_the_wired_review(self):
        self.save_approval()
        self.start_gate()
        self.contact("同意，进入下一步审查", dict(action="select_route", target="b"))
        self.assertTrue(self.receipts[0].get("ok"), self.receipts)
        self.wait(lambda _: self.api("GET", self.path)["status"] == "completed")
        self.assertEqual([e["edge_id"] for e in self.api("GET", self.path)["entries"]], ["b", "c"])
        self.assertEqual([c[:2] for c in self.calls], [("claude", "review")])

    def test_explicit_rejection_can_finish_without_starting_a_worker(self):
        self.save_approval()
        self.start_gate()
        self.contact("明确拒绝，结束这次流程", dict(action="select_route", target="stop"))
        self.assertTrue(self.receipts[0].get("ok"), self.receipts)
        run = self.api("GET", self.path)
        self.assertEqual(run["status"], "completed")
        self.assertEqual(self.receipts[0]["status"], "completed")
        self.assertEqual(self.receipts[0]["workflow_run_id"], run["id"])
        self.assertEqual(self.receipts[0]["jobs"], [])
        self.assertEqual([(e["outcome"], e["edge_id"]) for e in run["entries"]], [("rejected", "stop")])
        self.assertFalse(self.calls)

    def test_explaining_the_options_does_not_decide_for_the_user(self):
        self.save_approval()
        gate = self.start_gate()
        self.contact("通过和拒绝分别会怎样？先不选。", dict(action="get_status"))
        self.assertEqual(set(self.receipts[0].get("route_targets", {})), {"b", "stop"})
        self.assertEqual(self.api("GET", self.path)["entries"], gate["entries"])
        self.assertFalse(self.calls)

    def test_invalid_targets_do_not_advance_or_publish_a_dispatch(self):
        self.save_approval()
        gate = self.start_gate()
        invalid = [dict(action="select_route", target=t) for t in ("review", "approved", "c", ["b"], "")]
        self.contact("请按指定路线处理", dict(action="select_route"), *invalid)
        self.assertEqual(len(self.receipts), len(invalid) + 1)
        self.assertTrue(all("error" in r for r in self.receipts))
        self.assertEqual(self.api("GET", self.path)["entries"], gate["entries"])
        self.assertFalse(self.calls)
        self.assertFalse(any(e["event_type"] == "liaison_dispatch" for e in self.service.snapshot(self.rid)["events"]))

    def test_manual_selection_supersedes_contact_while_it_is_answering(self):
        self.save_approval()
        gate = self.start_gate()

        def late():
            self.api("POST", self.path + "/actions", dict(action="select", request_id="by-hand",
                                                         entry_id=gate["current_entry_id"], edge_id="stop"))
            return dict(action="select_route", target="b")

        self.contact("同意审查", late)
        self.assertIn("error", self.receipts[0])
        self.assertEqual([e["edge_id"] for e in self.api("GET", self.path)["entries"]], ["stop"])
        self.assertFalse(self.calls)
