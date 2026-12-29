"""Offline checks for answering a public question through the liaison."""

import json
import unittest

from backend import liaison_answers
from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture


class LiaisonAnswerTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.api("PATCH", "/discussion", dict(allow_discussion_questions=True, mode="parallel",
                 order=["gemini", "claude"], manual_approval=True, max_rounds=1))
        self.receipts = []

    def run_turn(self, actor, role, prompt, native, *args, **kwargs):
        if role == "idea" and "选用蓝色" not in prompt:
            return "采用哪种颜色？\n[[ASK_USER]]", native
        if role == "direct" and actor == "gpt":
            if "本次工具回执\n" in prompt:
                self.receipts.append(json.loads(prompt.split("本次工具回执\n")[-1]))
                return "已收到回执", native
            self.contact_prompt = prompt
            request = dict(action="answer_question", target=self.target)
            return "[[COORDINATE " + json.dumps(request) + "]]", native or "contact"
        return super().run_turn(actor, role, prompt, native, *args, **kwargs)

    def question(self):
        self.send("设计配色")
        snap = self.wait(lambda s: sum(r["status"] == "waiting_user" for r in s["runs"]) == 2)
        question, = [e for e in snap["events"] if e["event_type"] == "agent_question"]
        return str(question["id"])

    def test_contact_answers_one_shared_question_and_resumes_both_seats(self):
        self.target = self.question()
        seq = self.send("选用蓝色", task="liaison")["seq"]
        self.wait(lambda s: any(r["source_id"] == seq and r["status"] == "completed" for r in s["runs"]))
        receipt, = self.receipts
        self.assertTrue(receipt.get("ok"), receipt)
        self.assertEqual(receipt["question_id"], seq)
        self.assertEqual(receipt["status"], "queued")
        self.assertEqual(len(receipt["run_ids"]), 2)
        self.assertIn("open_questions", self.contact_prompt)
        self.assertIn("采用哪种颜色", self.contact_prompt)
        snap = self.wait(lambda s: s["room"]["phase"] == "awaiting_approval")
        answer, = [e for e in snap["events"] if e["event_type"] == "question_answer"]
        self.assertEqual((answer["id"], answer["text"], answer["refs"]), (receipt["seq"], "选用蓝色", [int(self.target)]))
        self.assertCountEqual([a for a, role, *_ in self.calls if role == "idea"], ["gemini", "claude"])
        with self.service.tx() as db:
            room = self.service.find(db, self.rid)
            self.assertFalse(liaison_answers.pending(db, self.rid))
            with self.assertRaises(ApiError):
                liaison_answers.answer(self.service, db, room, self.target, "选用蓝色", [])

    def test_only_pending_public_member_questions_allow_plain_text_answers(self):
        target = self.question()
        with self.service.tx() as db:
            room = self.service.find(db, self.rid)
            pending = liaison_answers.pending(db, self.rid)
            self.assertEqual(list(pending), [target])
            self.assertIn(pending[target]["seat"], ("gemini", "claude"))
            self.assertIsInstance(pending[target]["run_id"], int)
            for bad_id, files in [(target, ["attachment"]), ("99999999", []), ([], [])]:
                with self.assertRaises(ApiError):
                    liaison_answers.answer(self.service, db, room, bad_id, "选用蓝色", files)
            for kind, visibility in [("native_approval", "public"), ("agent_question", "private"),
                                     ("agent_question", "directed")]:
                db.execute("UPDATE events SET event_type=?,visibility=? WHERE id=?", (kind, visibility, target))
                self.assertFalse(liaison_answers.pending(db, self.rid))
                with self.assertRaises(ApiError):
                    liaison_answers.answer(self.service, db, room, target, "1", [])
            self.assertEqual(db.execute("SELECT count(*) FROM runs WHERE status='waiting_user'").fetchone()[0], 2)
