"""Recovery must not borrow a successful ending from a previous native turn."""

import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend.agents import workflow_recovery
from tests import test_workflows
from tests.test_framework import FrameworkFixture


FINAL = '已完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]'


def event(kind, **values):
    return {"type": "event_msg", "payload": {"type": kind, **values}}


def answer(text=FINAL, **values):
    return {"type": "response_item", "payload": {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": text}], **values}}


class RecoveryEvidenceTests(unittest.TestCase):
    def evidence(self, records, client="gpt", marker=None):
        mirror = dict(client=client, home=".", work=".", native="fixture")
        with patch.object(workflow_recovery, "records", return_value=iter(records)):
            return workflow_recovery.evidence(mirror, {"write-1"}, marker=marker)

    def test_native_tool_end_frames_report_the_actual_operation_status(self):
        for frame, expected in [
                (event("patch_apply_end", call_id="write-1", success=True, status="completed"), "completed"),
                (event("patch_apply_end", call_id="write-1", success=False, status="failed"), "failed"),
                (event("mcp_tool_call_end", call_id="write-1", result={"Ok":{"content":[],"isError":True}}), "failed"),
                (event("mcp_tool_call_end", call_id="write-1", result={"Ok":{"content":[],"isError":False}}), "completed"),
                (event("mcp_tool_call_end", call_id="write-1", result={"Err":"disconnected"}), "failed")]:
            with self.subTest(frame=frame):
                self.assertEqual(self.evidence([frame]), ({"write-1":expected}, None))
        for status, response in [("cancelled", {}), ("success", {"error":"file not found"}),
                                 ("success", {"isError": True}), ("success", {"exitCode":1})]:
            frame = dict(type="gemini", toolCalls=[dict(id="write-1", name="run_shell_command", status=status,
                         result=[{"functionResponse":{"id":"write-1","response":response}}])])
            with self.subTest(status=status, response=response):
                self.assertEqual(self.evidence([frame], "gemini"), ({"write-1":"failed"}, None))

    @unittest.skipUnless(os.name == "nt", "Windows Codex rollout paths")
    def test_windows_extended_rollout_path_stays_inside_its_native_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "project"
            file = home / "rollout.jsonl"
            file.write_text(json.dumps(event("patch_apply_end", call_id="w", success=True)), encoding="utf8")
            with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
                db.execute("CREATE TABLE threads(id TEXT,cwd TEXT,rollout_path TEXT)")
                db.execute("INSERT INTO threads VALUES('s',?,?)", (str(work), "\\\\?\\" + str(file)))
                db.commit()
            mirror = dict(client="gpt", native="s", work=str(work), home=str(home))
            self.assertEqual(workflow_recovery.evidence(mirror, {"w"}), ({"w":"completed"}, None))
            with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
                db.execute("UPDATE threads SET rollout_path=?", ("\\\\?\\" + str(home.parent / file.name),))
                db.commit()
            with self.assertRaisesRegex(ValueError, "原生记录路径已重定向"):
                workflow_recovery.evidence(mirror, {"w"})

    def test_shared_session_evidence_belongs_to_its_dispatched_user_turn(self):
        marker = "[workbench-turn:fixture]"
        receipt = dict(type="function_call_output", call_id="write-1", output='{"exit_code":0}')
        old = [event("task_started", turn_id="old"), answer(marker), receipt, answer(),
               event("task_complete", turn_id="old")]
        self.assertEqual(self.evidence(old, marker=marker), ({}, None))
        quoted = dict(type="user", message=dict(role="user", content=[dict(type="tool_result", content=marker)]))
        self.assertEqual(self.evidence(old + [quoted, receipt, answer(), event("task_complete")], marker=marker), ({}, None))
        current = [event("task_started", turn_id="new"), event("user_message", message="任务\n" + marker),
                   dict(type="turn_context", payload=dict(turn_id="new"))]
        self.assertEqual(self.evidence(old + current + [answer(), event("task_complete", turn_id="old")], marker=marker), ({}, None))
        new = old + current + [receipt, answer(), event("task_complete", turn_id="new")]
        self.assertEqual(self.evidence(new, marker=marker), ({"write-1": "completed"}, FINAL))
        following = [event("task_started", turn_id="other"), event("user_message", message="无关请求"), answer(), event("task_complete")]
        self.assertEqual(self.evidence(new + following, marker=marker), ({"write-1": "completed"}, None))

    def test_latest_codex_turn_needs_its_own_successful_end(self):
        old = [event("task_started", turn_id="old"), answer("查阅历史"),
               event("task_complete", turn_id="old")]
        current = [event("task_started", turn_id="new"), answer()]
        for ending in ([], [event("turn_aborted", turn_id="new")],
                       [event("turn_failed", turn_id="new")],
                       [event("task_complete", turn_id="old")]):
            with self.subTest(ending=ending):
                self.assertIsNone(self.evidence(old + current + ending)[1])
        self.assertEqual(self.evidence(old + current + [event("task_complete", turn_id="new")])[1], FINAL)

    def test_successful_old_result_is_invalidated_by_new_request_or_failure(self):
        old = [dict(type="result", subtype="success", result=FINAL)]
        user = dict(type="user", message=dict(role="user", content="继续写入"))
        assistant = dict(type="assistant", message=dict(role="assistant", content=[dict(type="text", text=FINAL)]))
        for tail in ([user], [user, assistant],
                     [user, assistant, dict(type="result", subtype="error_during_execution", is_error=True)]):
            with self.subTest(tail=tail):
                self.assertIsNone(self.evidence(old + tail, "claude")[1])
        self.assertEqual(self.evidence(old + [user, assistant, dict(type="result", subtype="success", result=FINAL)], "claude")[1], FINAL)

    def test_receipts_survive_an_incomplete_final_turn(self):
        tool = dict(type="response_item", payload=dict(type="function_call_output", call_id="write-1",
                    output="Success. Updated the following files:\nM src/file"))
        records = [event("task_started"), tool, answer(), event("turn_aborted")]
        self.assertEqual(self.evidence(records), ({"write-1": "completed"}, None))
        gemini = [dict(type="user", content="write"), dict(type="gemini", content=FINAL,
                   toolCalls=[dict(id="write-1", status="success")])]
        self.assertEqual(self.evidence(gemini, "gemini"), ({"write-1": "completed"}, None))

    def test_late_old_answer_cannot_supply_or_replace_the_current_result(self):
        old_answer = answer("旧轮证据\n[[WORKFLOW_RESULT {\"outcome\":\"completed\"}]]", turn_id="old")
        for request in ([], [dict(type="response_item", payload=dict(type="message", role="user", content="继续"))]):
            current = [event("task_started", turn_id="new"), *request]
            with self.subTest(request=request):
                self.assertIsNone(self.evidence(current + [old_answer, event("task_complete", turn_id="new")])[1])
                self.assertEqual(self.evidence(current + [answer(), old_answer, event("task_complete", turn_id="new")])[1], FINAL)
        aborted = [event("task_started", turn_id="new"), answer(), event("turn_aborted", turn_id="new")]
        self.assertIsNone(self.evidence(aborted + [answer(), event("task_complete", turn_id="new")])[1])


class WorkflowRecoveryTests(FrameworkFixture, unittest.TestCase):
    result = test_workflows.WorkflowTests.result
    run_turn = test_workflows.WorkflowTests.run_turn
    save = test_workflows.WorkflowTests.save
    start = test_workflows.WorkflowTests.start
    state = test_workflows.WorkflowTests.state
    done = test_workflows.WorkflowTests.done
    restart = test_workflows.WorkflowTests.restart

    def test_restart_does_not_advance_an_aborted_turn_after_old_success(self):
        self.save(test_workflows.graph())
        sid = str(uuid.uuid4())
        def crash(actor, role, prompt, native, cwd, notify, cancel, **kw):
            notify("session", sid)
            notify("workflow_tool", dict(call_id="write-1", name="Write", paths=["src/file"],
                   operation="write", status="started"))
            raise RuntimeError("receipt not yet delivered")
        self.service.runner = crash
        run = self.start()
        entry = self.done(run, "waiting_human")["entries"][0]
        home = self.root / "native-fixture"
        home.mkdir()
        history = home / "rollout.jsonl"
        work = str(self.service.workspace(self.rid))
        history.write_text("\n".join(json.dumps(record) for record in [
            event("task_started", turn_id="lookup"), answer("已查阅历史"), event("task_complete", turn_id="lookup"),
            event("task_started", turn_id="write"),
            dict(type="response_item", payload=dict(type="function_call_output", call_id="write-1",
                 output="Success. Updated the following files:\nM src/file")),
            answer(), event("turn_aborted", turn_id="write"),
        ]), "utf8")
        with closing(sqlite3.connect(home / "state_1.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id TEXT,cwd TEXT,rollout_path TEXT)")
            db.execute("INSERT INTO threads VALUES(?,?,?)", (sid, work, str(history)))
        with self.service.tx() as db:
            bind = db.execute("SELECT chat_id FROM runs WHERE id=?", (entry["task_id"],)).fetchone()[0]
            db.execute("INSERT INTO native_mirrors VALUES(?,?,?,?,?,?,?)", (bind, "fixture", "gpt", str(home), sid, work, "fixture"))
            db.execute("UPDATE runs SET status='running' WHERE id=?", (entry["task_id"],))
            db.execute("UPDATE workflow_runs SET status='running' WHERE id=?", (run["id"],))
        self.restart()
        state = self.state(run)
        self.assertEqual(state["status"], "waiting_human")
        self.assertEqual([e["node_id"] for e in state["entries"]], ["write"])
        self.assertEqual(state["entries"][0]["calls"][0]["status"], "completed")
        self.assertTrue(state["entries"][0]["calls"][0]["reconciled"])
        self.assertEqual(self.calls, [])
