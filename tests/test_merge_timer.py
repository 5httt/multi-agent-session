"""Merge deadlines run on the service clock without an open browser or real clients."""

import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from backend import room_app
from tests import test_workflow_parallel
from tests.test_framework import FrameworkFixture


class MergeTimerTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("backend.triggers.listen"))
        super().setUp()

    def seed(self, rid):
        with self.service.tx() as db:
            wid = db.execute(
                "INSERT INTO workflow_runs(room_id,request_id,revision,snapshot,status) "
                "VALUES(?,'timer',1,'{}','waiting_human')", (rid,)).lastrowid
            for node in ("old", "current"):
                eid = db.execute(
                    "INSERT INTO workflow_entries(workflow_run_id,node_id,status,members,inputs,merge_deadline_ms) "
                    "VALUES(?,?,'waiting_human','[]','[]',1)", (wid, node)).lastrowid
            db.execute("UPDATE workflow_runs SET current_entry_id=? WHERE id=?", (eid, wid))
        return wid, eid

    def test_tick_ignores_inactive_entries_and_future_deadlines(self):
        wid, eid = self.seed(self.rid)
        with self.service.tx() as db:
            db.execute("UPDATE workflow_entries SET merge_deadline_ms=? WHERE id=?",
                       (time.time_ns() // 1_000_000 + 60_000, eid))
        with patch.object(self.service.workflows, "expire_merge") as expire:
            self.service.expire_merges()
            expire.assert_not_called()
            with self.service.tx() as db:
                db.execute("UPDATE workflow_entries SET merge_deadline_ms=1 WHERE id=?", (eid,))
            self.service.expire_merges()
            expire.assert_called_once()
            self.assertEqual(expire.call_args.args[:2], (self.service.db, eid))
            with self.service.tx() as db:
                db.execute("UPDATE workflow_runs SET status='cancelled' WHERE id=?", (wid,))
            self.service.expire_merges()
            expire.assert_called_once()

    def test_failed_choice_rolls_back_without_blocking_another_project(self):
        _, first = self.seed(self.rid)
        _, second = self.seed(self.service.create()["id"])

        def expire(db, eid, now_ms):
            db.execute("SAVEPOINT trial")
            db.execute("UPDATE workflow_entries SET merge_deadline_ms=NULL WHERE id=?", (eid,))
            db.execute("RELEASE trial")
            if eid == first:
                raise RuntimeError("unexpected failure")

        with patch.object(self.service.workflows, "expire_merge", expire), self.assertLogs(level="ERROR"):
            self.service.expire_merges()
        with self.service.tx() as db:
            rows = dict(db.execute("SELECT id,merge_deadline_ms FROM workflow_entries WHERE id IN (?,?)", (first, second)))
        self.assertEqual(rows, {first: 1, second: None})


class MergeRestartTests(unittest.TestCase):
    def test_expired_choice_is_applied_after_restart_without_browser(self):
        fixture = test_workflow_parallel.ParallelWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        wid, entry = fixture.hold_external_merge()
        self.assertGreater(entry["merge_review"]["deadline_ms"], time.time_ns() // 1_000_000)
        fixture.service.close()
        with closing(sqlite3.connect(fixture.root / "rooms.sqlite")) as db, db:
            db.execute("UPDATE workflow_entries SET merge_deadline_ms=1, "
                       "merge_review=json_set(merge_review,'$.deadline_ms',1) WHERE id=?", (entry["id"],))
        fixture.service = room_app.RoomService(fixture.root, runner=fixture.service.runner, native_store=False)
        self.addCleanup(fixture.service.close)
        result, = fixture.until(wid, "completed")["entries"]
        self.assertTrue(result["merge_review"]["auto_applied"])
        self.assertEqual((fixture.project / "base.txt").read_bytes(), b"worker")
        self.assertEqual((fixture.project / "a.txt").read_bytes(), b"other")
        self.assertEqual(len(fixture.calls), 3)
