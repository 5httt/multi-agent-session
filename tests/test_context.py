"""Public context contracts with a temporary in-memory room database."""

import json
import sqlite3
import unittest

from backend import room_context
from backend.room_app import SCHEMA


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.room = {
            "id": "here",
            "title": "设计接口",
            "scope": "backend",
            "contract_id": None,
            "manifest": None,
        }
        self.db.executemany("INSERT INTO rooms(id) VALUES(?)", [("here",), ("other",)])
        self.source = self.post("here", "user", "最初的需求")
        self.run = {
            "actor": "gpt",
            "role": "backend",
            "source_id": self.source,
            "retry_of": None,
        }

    def post(self, room, author, text, run=None):
        return self.db.execute(
            "INSERT INTO events(room_id,kind,actor,text,run_id) VALUES(?,?,?,?,?)",
            (room, "user" if author == "user" else "message", author, text, run),
        ).lastrowid

    def add_run(self, actor, role, status, cutoff, error=None, room="here"):
        return self.db.execute(
            "INSERT INTO runs(room_id,actor,role,status,source_id,cutoff,error) VALUES(?,?,?,?,?,?,?)",
            (room, actor, role, status, self.source, cutoff, error),
        ).lastrowid

    def payload(self):
        prompt, _, _ = room_context.build_prompt(self.db, self.run, self.room)
        return json.loads(prompt.splitlines()[-1])

    def test_new_user_pin_uses_receivers_cutoff(self):
        self.add_run("gpt", "backend", "completed", self.source)
        marker = self.post("here", "user", "后端需要遵守这条早期插话" + "。" * 300)
        for n in range(40):
            self.run["source_id"] = self.post("here", "claude", f"讨论进展 {n}")
        self.add_run("claude", "review", "completed", self.run["source_id"])
        payload = self.payload()
        self.assertEqual(payload["source"], self.run["source_id"])
        self.assertEqual(payload["supplement_ids"], [marker])
        included = {m["id"]: m["text"] for m in payload["messages"]}
        self.assertIn(marker, included)
        self.assertIn("后端需要遵守这条早期插话", included[marker])

    def test_bound_failure_receipt_and_original_response(self):
        failed = self.add_run("claude", "review", "failed", 1, "没有成功读取变更文件")
        self.post("here", "claude", "读取任务的公开说明", failed)
        self.run["retry_of"] = failed
        receipt = self.payload()["retry"]
        self.assertEqual(receipt["error"], "没有成功读取变更文件")
        self.assertEqual(receipt["role"], "review")
        self.assertEqual(receipt["public_reply"]["text"], "读取任务的公开说明")
        self.run["role"] = "review"
        self.run["retry_of"] = self.add_run("gpt", "review", "failed", 1,
                                            "本轮未收到gpt读取后端变更文件的工具回执：old.py")
        self.assertIsNone(self.payload()["retry"]["error"])
        self.run["retry_of"] = self.add_run(
            "claude", "review", "failed", 1, "other-room-error", room="other"
        )
        self.assertNotIn("retry", self.payload())

    def test_paged_history_locates_older_public_messages(self):
        second = self.post("here", "gemini", "早期方案原文")
        self.post("other", "gemini", "别的题目")
        for n in range(60):
            self.run["source_id"] = self.post("here", "claude", f"公开消息 {n}")
        payload = self.payload()
        self.assertEqual(payload["history_pages"], 3)
        first = room_context.list_messages(self.db, "here", 1)
        self.assertEqual(len(first["messages"]), 30)
        self.assertEqual(
            first["messages"][1],
            {"id": second, "author": "gemini", "excerpt": "早期方案原文"},
        )
        self.assertNotIn("别的题目", str(first))
        last = room_context.list_messages(self.db, "here", 3)
        self.assertEqual(last["pages"], 3)
        self.assertEqual(len(last["messages"]), 2)
        self.assertFalse(room_context.list_messages(self.db, "here", 4)["ok"])
        self.assertFalse(room_context.list_messages(self.db, "here", 0)["ok"])

    def test_scope_must_be_a_standalone_trailing_decision(self):
        for scope in ("backend", "frontend", "fullstack"):
            self.assertEqual(
                room_context.split_scope("定稿\n[[SCOPE:" + scope.upper() + "]]"),
                ("定稿", scope),
            )
        for reply in (
            "原文",
            "原文里提到 [[SCOPE:BACKEND]]",
            "定稿\n[[SCOPE:UNKNOWN]]",
            "[[SCOPE:FRONTEND]]\n讨论继续",
        ):
            self.assertEqual(room_context.split_scope(reply), (reply, None))
        self.assertEqual(self.payload()["scope"], "backend")
