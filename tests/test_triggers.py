"""Rule delivery and isolation against a temporary workbench, without real clients."""

import json
import sqlite3
import time
import unittest
import uuid
from urllib.error import HTTPError
from unittest.mock import patch

from backend import framework, triggers
from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph


class TriggerTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        if self._testMethodName != "test_background_notifies_once":
            self.enterContext(patch("backend.triggers.listen"))
        super().setUp()
        self.use_http()

    def add(self, event, **more):
        return self.api("POST", "/triggers", {"event": event, "action": {"type": "record_only"}, **more})

    def log(self):
        return self.api("GET", "/triggers")["log"]

    def test_background_notifies_once(self):
        self.add("user_message", action={"type": "notify_user", "prompt": "请检查新要求"})
        with self.service.tx() as db:
            framework.tagged(db, self.rid, "user", "user", "hello")
        self.wait(lambda _: self.log())
        with self.service.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE event_type='trigger_notification' "
                                        "AND text LIKE '%请检查新要求%'").fetchone()[0], 1)
        self.assertFalse(self.calls)

    def test_only_new_public_and_matching_events(self):
        with self.service.tx() as db:
            framework.tagged(db, self.rid, "user", "user", "old")
        self.add("user_message", conditions={"all":[{"field":"text", "op":"contains", "value":"fix"}]})
        self.add("tool_failed")
        self.add("task_completed")
        with self.service.tx() as db:
            for visibility, text in (("private", "fix hidden"), ("public", "x"), ("public", "fix tests")):
                framework.tagged(db, self.rid, "user", "user", text, visibility=visibility)
            for status in ("started", "failed"):
                framework.tagged(db, self.rid, "tool", "gpt", dict(name="test", status=status))
            framework.tagged(db, self.rid, "system", "agent", "T2 done", event_type="task_completed")
        triggers.tick(self.service)
        triggers.tick(self.service)
        self.assertCountEqual([row["event"] for row in self.log()], ["user_message", "tool_failed", "task_completed"])

    def test_external_idempotency_scope_cooldown_and_disabled_queue(self):
        rule = self.add("external", cooldown=30)
        other = self.service.create()["id"]
        data = dict(request_id="item-1", text="published")
        self.api("POST", "/api/chats/"+other+"/signals", data)
        self.assertEqual(self.api("POST", "/signals", data), self.api("POST", "/signals", data))
        with self.assertRaises(HTTPError) as err:
            self.api("POST", "/signals", dict(data, text="edited"))
        self.assertEqual(err.exception.code, 409)
        self.api("POST", "/signals", dict(data, request_id="item-2"))
        triggers.tick(self.service)
        self.assertCountEqual([item["status"] for item in self.log()], ["done", "cooldown"])
        self.api("POST", "/signals", dict(data, request_id="item-3"))
        self.api("PATCH", f"/triggers/{rule['id']}", dict(enabled=False))
        triggers.tick(self.service)
        self.assertEqual(len(self.log()), 2)
        self.api("DELETE", f"/triggers/{rule['id']}")
        self.assertFalse(self.api("GET", "/triggers")["rules"])

    def test_bad_rules_and_bad_signals_fail_early(self):
        for rule in (dict(event="bad"),dict(event="interval",seconds=0),dict(event="file_changed",path="../private"),
                     dict(event="external",action={"type":"assign_task","target":"gpt"}),
                     dict(event="external",action={"type":"shell"}),dict(event="external",cooldown=-1),
                     dict(event="external",conditions={"all":[{"field":"danger","op":"eq","value":"1"}]}),
                     dict(event="external",scope="node"),dict(event="daily",at="24:88")):
            with self.subTest(rule=rule), self.assertRaises(HTTPError) as exc:
                self.add(**rule)
            self.assertEqual(exc.exception.code, 400)
        with self.assertRaises(HTTPError):
            self.api("POST", "/signals", dict(text="event"))

    def test_time_and_watch_changes_without_replaying_missed_cycles(self):
        self.add("interval", seconds=30)
        self.add("file_changed", path="api.json")
        now = time.time()
        triggers.tick(self.service, now)
        self.assertEqual(self.log(), [])
        (self.service.workspace(self.rid) / "api.json").write_text("v1", encoding="utf8")
        triggers.tick(self.service, now + 121)
        triggers.tick(self.service, now + 122)
        self.assertCountEqual([item["event"] for item in self.log()], ["interval","file_changed"])

    def test_failed_action_rollback_and_no_self_recursion(self):
        self.add("user_message", action=dict(type="invoke_agent", target="gpt", prompt="verify"))
        with self.service.tx() as db:
            for text in ("one", "two"):
                framework.tagged(db, self.rid, "user", "user", text)

        def action(service, db, rid, config, event):
            framework.tagged(db, rid, "user", "user", "from rule")
            if event["text"] == "one":
                raise ValueError("rejected")
            return "sent"

        with patch("backend.triggers.perform", side_effect=action) as invoke:
            triggers.tick(self.service)
            triggers.tick(self.service)
            self.assertEqual(invoke.call_count, 2)
        self.assertCountEqual([item["status"] for item in self.log()], ["done", "error"])
        with self.service.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE text='from rule'").fetchone()[0], 1)

    def test_graph_review_routes_are_distinct_from_basic_and_scoped_to_the_real_node(self):
        self.api("PUT", "/workflow", dict(graph=graph(), revision=self.api("GET", "/workflow")["revision"]))
        self.add("workflow_completed")
        self.add("node_completed",scope="node",node="review")
        self.add("review_approved")
        self.add("review_rejected")
        self.add("invoked",scope="node",node="write")

        def run(actor, role, prompt, native, *args, **kwargs):
            result = dict(outcome="completed") if role=="single" else dict(outcome="approved",
                completion=dict(reason="All expected changes checked",evidence=["checked fixture"],remaining=[],unverified=[]))
            return "ok\n[[WORKFLOW_RESULT " + json.dumps(result) + "]]", native or str(uuid.uuid4())
        self.service.runner = run
        flow = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.wait(lambda _: self.api("GET",f"/workflow/runs/{flow['id']}")["status"]=="completed")
        triggers.tick(self.service)
        self.assertCountEqual([row["event"] for row in self.log()],
                              ["workflow_completed","node_completed","review_approved","invoked"])

    def test_stage_pass_is_distinct_from_rework_and_final_review(self):
        draft = graph()
        draft["nodes"][2]["outputs"] = ["approved", "changes_requested", "stage_passed"]
        draft["edges"].append(dict(id="next", source="review", outcome="stage_passed", target="write"))
        self.api("PUT", "/workflow", dict(graph=draft, revision=self.api("GET", "/workflow")["revision"]))
        for event in ("stage_passed", "workflow_completed", "review_approved", "review_changes", "rework_repeated"):
            self.add(event)
        votes = iter([dict(edge_id="next"), dict(edge_id="next"),
                      dict(edge_id="c", completion=dict(reason="全部完成", evidence=["回归通过"], remaining=[], unverified=[]))])

        def run(actor, role, prompt, native, *args, **kwargs):
            value = dict(outcome="completed") if role == "single" else next(votes)
            return "ok\n[[WORKFLOW_RESULT " + json.dumps(value) + "]]", native or str(uuid.uuid4())
        self.service.runner = run
        flow = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        self.wait(lambda _: self.api("GET", f"/workflow/runs/{flow['id']}")["status"] == "completed")
        triggers.tick(self.service)
        self.assertCountEqual([row["event"] for row in self.log()],
                              ["stage_passed", "stage_passed", "review_approved", "workflow_completed"])

    def test_private_and_scope_do_not_leak_into_timers_or_signals(self):
        self.add("external",scope="project",name="Project")
        self.add("external",scope="all",name="Everywhere")
        self.add("external",scope="room",name="Room")
        self.add("elapsed",seconds=10)
        self.add("no_output",seconds=10)
        self.add("stalled",seconds=10)
        other = self.service.create()["id"]
        self.api("POST", "/api/chats/"+other+"/signals",dict(request_id="testing",text="Hello"))
        now = time.time()
        with self.service.tx() as db:
            for vis in ("private","public"):
                db.execute("INSERT INTO runs(room_id,actor,participant_id,role,status,source_id,visibility,invoked_ms)"
                           " VALUES(?, 'gpt','gpt','direct','running',1,?,?)", (self.rid,vis,int(now*1000)))
            triggers.tick(self.service, now+15)
            triggers.tick(self.service, now+17)
            db.execute("UPDATE runs SET status='completed' WHERE room_id=?", (self.rid,))
        self.assertCountEqual([row["event"] for row in self.log()], ["elapsed","no_output","stalled"])
        self.assertEqual([r["name"] for r in self.api("GET","/api/chats/"+other+"/triggers")["log"]],["Everywhere"])

    def test_first_file_change_after_enable_is_seen(self):
        self.add("file_changed",path="api.json")
        (self.service.workspace(self.rid)/"api.json").write_text("v1",encoding="utf8")
        triggers.tick(self.service)
        self.assertEqual(len(self.log()),1)

    def test_waiting_user_confirmation_is_not_a_model_stall(self):
        self.add("stalled",seconds=4)
        self.add("waiting",seconds=4)
        now = time.time()
        with self.service.tx() as db:
            run_id = db.execute("INSERT INTO runs(room_id,actor,role,status,source_id,visibility,invoked_ms)"
                                " VALUES(?, 'gpt','direct','running',1,'public',?)", (self.rid,int(now*1000))).lastrowid
            qid = framework.tagged(db,self.rid,"message","gpt","please confirm",event_type="native_approval",run_id=run_id)
            self.service.framework.native_approvals[qid]={}
            try:
                triggers.tick(self.service, now+5)
                triggers.tick(self.service, now+8)
            finally:
                self.service.framework.native_approvals.pop(qid)
                db.execute("UPDATE runs SET status='completed' WHERE room_id=?", (self.rid,))
        self.assertEqual([row["event"] for row in self.log()],["waiting"])

    def test_matching_failure_aliases_only_once_and_no_retry_or_child_reply_loop(self):
        for event in ("failed","limited","reply"):
            self.add(event,action=dict(type="invoke_agent",target="gpt",prompt="handle"))
        ids = []
        def action(service, db, rid, config, event):
            source = framework.tagged(db,rid,"command","user","check")
            ids.append(db.execute("INSERT INTO runs(room_id,role,actor,status,source_id) "
                                  "VALUES(?, 'direct','gpt','completed',?)",(rid,source)).lastrowid)
            return "sent"
        with patch("backend.triggers.perform",side_effect=action):
            with self.service.tx() as db:
                task = db.execute("INSERT INTO runs(room_id,role,actor,status,source_id) "
                                  "VALUES(?, 'direct','gpt','running',1)",(self.rid,)).lastrowid
                db.execute("UPDATE runs SET status='failed',error='429' WHERE id=?", (task,))
                triggers.tick(self.service)
                self.assertEqual(len(ids),1)
                ref=framework.tagged(db,self.rid,"message","gpt","answer",run_id=ids[0])
                for src,parent in ((ref,None),(1,ids[0])):
                    child=db.execute("INSERT INTO runs(room_id,role,actor,status,source_id,retry_of) "
                                     "VALUES(?, 'direct','gpt','completed',?,?)",(self.rid,src,parent)).lastrowid
                    framework.tagged(db,self.rid,"message","gpt","second reply",run_id=child)
                triggers.tick(self.service)
        self.assertEqual(len(ids),1)

    def test_does_not_restore_on_manual_pause(self):
        self.add("external",action=dict(type="retry"))
        self.add("external",action=dict(type="invoke_agent",target="gpt"))
        with self.service.tx() as db:
            db.execute("UPDATE rooms SET phase='paused' WHERE id=?",(self.rid,))
        self.api("POST","/signals",dict(text="retry", request_id="pause-1"))
        with patch("backend.triggers.perform") as execute:
            triggers.tick(self.service)
            execute.assert_not_called()

    def test_no_old_message_replayed_when_adding_or_enabling_rule(self):
        old=self.add("user_message",enabled=False)
        self.add("reply")
        with self.service.tx() as db:
            framework.tagged(db,self.rid,"user","user","old")
        self.api("PATCH",f"/triggers/{old['id']}",dict(enabled=True))
        self.add("user_message")
        triggers.tick(self.service)
        self.assertEqual(self.log(),[])

    def test_role_change_and_recovery_without_publishing_profile_or_private_activity(self):
        self.add("role_changed")
        self.add("seat_changed")
        self.add("agent_recovered")
        self.add("fallback_exhausted")
        with self.service.tx() as db:
            db.execute("UPDATE agents SET role_prompt='profile' WHERE id='gpt'")
            db.execute("UPDATE chat_participants SET role_in_chat='qa' WHERE room_id=? AND id='gpt'",(self.rid,))
            for status,visibility in (("failed","public"),("completed","private"),("completed","public")):
                task = db.execute("INSERT INTO runs(room_id,actor,role,status,visibility,source_id,params)"
                                  """ VALUES(?, 'gpt','direct','running',?,1,'{"_attempted":["claude"]}')""",
                                  (self.rid,visibility)).lastrowid
                db.execute("UPDATE runs SET status=?,error=? WHERE id=?",(status,"429" if status=="failed" else None,task))
        triggers.tick(self.service)
        self.assertCountEqual([row["event"] for row in self.log()],
                             ["role_changed","seat_changed","agent_recovered","fallback_exhausted"])
        self.assertNotIn("profile",str(self.log()))

    def test_retries_never_override_rejection_or_manual_pause(self):
        self.add("failed",action=dict(type="retry"))
        with self.service.tx() as db:
            for error in ("security policy blocked, 429", "429"):
                task=db.execute("INSERT INTO runs(room_id,actor,role,status,source_id) "
                                "VALUES(?, 'gpt','review','running',1)", (self.rid,)).lastrowid
                db.execute("UPDATE runs SET status='failed',error=? WHERE id=?", (error,task))
            db.execute("UPDATE rooms SET phase='paused',pause_through=? WHERE id=?", (task,self.rid))
        with patch("backend.triggers.perform") as execute:
            triggers.tick(self.service)
            execute.assert_not_called()

    def test_external_signal_requests_one_response_without_cascading_into_another_rule(self):
        self.add("external",action=dict(type="invoke_agent",target="gpt",prompt="review"))
        self.add("agent_reply",action=dict(type="invoke_agent",target="claude"))
        self.add("succeeded",action=dict(type="create_task",target="gpt",prompt="feedback"))
        self.api("POST","/signals",dict(name="build",text="ci-ok",request_id="ci-126"))
        triggers.tick(self.service)
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"]=="completed")
        triggers.tick(self.service)
        self.assertEqual(len(self.calls),1)
        self.assertIn("ci-ok",self.calls[0][2])
        data=self.api("GET","/coordination")
        self.assertEqual(data["requests"][0]["status"],"answered")
        self.assertFalse(data["tasks"])
        self.assertEqual([row["status"] for row in self.log()],["done"])

    def test_task_ready_assigns_only_when_the_prerequisite_is_done(self):
        self.add("task_ready",action=dict(type="assign_task",target="gpt"))
        first=self.api("POST","/coordination",dict(action="create_task",title="one"))["tasks"][0]
        self.api("POST","/coordination",dict(action="create_task",title="two",dependencies=[first["id"]]))
        triggers.tick(self.service)
        self.assertEqual(self.log(),[])
        self.api("POST","/coordination",dict(action="update_task",id=first["id"],status="completed"))
        triggers.tick(self.service)
        second=self.api("GET","/coordination")["tasks"][-1]
        self.assertEqual((second["owner"],second["status"]),("gpt","pending"))
        self.assertEqual([row["status"] for row in self.log()],["done"])

    def test_native_and_workflow_receipts_not_counted_twice(self):
        self.add("tool_finished")
        self.add("tool_failed")
        self.add("tool_repeated")
        with self.service.tx() as db:
            task=db.execute("INSERT INTO runs(room_id,actor,role,status,source_id) "
                            "VALUES(?, 'gpt','direct','completed',1)", (self.rid,)).lastrowid
            for call_id in ("a","b"):
                for status,event_type in (("started","tool"),("started","workflow_tool"),
                                          ("failed","tool"),("failed","workflow_tool")):
                    framework.tagged(db,self.rid,"tool","gpt",dict(name="pytest",call_id=call_id,status=status),
                                     run_id=task,event_type=event_type)
            framework.tagged(db,self.rid,"tool","gpt",dict(name="read",call_id="c",status="DONE"),run_id=task)
        triggers.tick(self.service)
        self.assertCountEqual([r["event"] for r in self.log()],["tool_finished"]*3+["tool_failed"]*2+["tool_repeated"])

    def test_manual_gate_does_not_report_review_passed(self):
        draft=graph()
        draft["nodes"][2].update(module="approval",agents=[])
        draft["edges"][-1]["outcome"]="rejected"
        self.api("PUT","/workflow",dict(graph=draft,revision=self.api("GET","/workflow")["revision"]))
        self.add("review_approved")
        self.add("workflow_completed")
        self.service.runner = lambda *a,**k: ('ok\n[[WORKFLOW_RESULT {"outcome":"completed"}]]',str(uuid.uuid4()))
        run = self.api("POST","/workflow/runs",dict(request_id=uuid.uuid4().hex))
        path=f"/workflow/runs/{run['id']}"
        self.wait(lambda _:self.api("GET",path)["status"]=="waiting_human")
        self.api("POST",path+"/actions",dict(request_id=uuid.uuid4().hex,entry_id=self.api("GET",path)["current_entry_id"],
                                             action="select", outcome="approved", note="人工确认"))
        triggers.tick(self.service)
        self.assertEqual([row["event"] for row in self.log()],["workflow_completed"])

    def test_queue_ack_and_dispatch_roll_back_together(self):
        self.add("external",action=dict(type="notify_user"))
        self.api("POST","/signals",dict(text="update",request_id="retry-atomic"))
        with self.service.tx() as db:
            db.execute("CREATE TEMP TRIGGER simulate_crash BEFORE INSERT ON trigger_log "
                       "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "write failed"):
            triggers.tick(self.service)
        with self.service.tx() as db:
            db.execute("DROP TRIGGER simulate_crash")
            self.assertEqual(db.execute("SELECT count(*) FROM trigger_queue").fetchone()[0],1)
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE event_type='trigger_notification'").fetchone())
        triggers.tick(self.service)
        self.assertEqual(len(self.log()),1)
