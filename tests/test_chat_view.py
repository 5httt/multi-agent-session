"""Public workbench reads stay independent of runner and private histories."""

import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from backend import room_app
from backend.framework import tagged
from tests.test_framework import FrameworkFixture


class ChatViewTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()

    def test_control_receipts_point_to_the_original_user_event_on_retry(self):
        legacy = self.send("只讨论")
        self.assertTrue(legacy["ok"])
        self.assertGreater(legacy["seq"], 0)
        self.api("PATCH", "/discussion", {"manual_approval": True})
        for i, text in enumerate(("恢复自动开发", "新聊天 gpt receipt", "切换聊天 gpt receipt", "暂停")):
            with self.subTest(text=text):
                body = dict(text=text, client_request_id=f"control-{i}")
                receipt = self.api("POST", "/messages", body)
                if text == "暂停":
                    self.assertIn("pause_state", receipt)
                self.assertTrue(receipt["ok"])
                events = self.api("GET", "/view")["events"]
                self.assertEqual([e["id"] for e in events if e["kind"] == "control" and e["text"] == text],
                                 [receipt["seq"]])
                replay = self.api("POST", "/messages", body)
                self.assertEqual(replay, {"ok": True, "seq": receipt["seq"]})
                with self.assertRaises(HTTPError) as exc:
                    self.api("POST", "/messages", dict(body, text="只讨论"))
                self.assertEqual(exc.exception.code, 409)

    def test_chat_list_keeps_the_seat_map_without_repeating_records_on_retry(self):
        self.api("PATCH", "/discussion", {"manual_approval": True})
        body = dict(text="聊天列表", client_request_id="list")
        result = self.api("POST", "/messages", body)
        self.assertIn("gpt", result)
        self.assertTrue(all(isinstance(group["sessions"], list) for group in result.values()))
        events = self.api("GET", "/view")["events"]
        command = next(e for e in events if e["kind"] == "control" and e["text"] == "聊天列表")
        retry = self.api("POST", "/messages", body)
        self.assertEqual(retry, {"ok": True, "seq": command["id"]})
        self.assertEqual(events, self.api("GET", "/view")["events"])

    def test_view_groups_only_consecutive_public_text_and_preserves_cursor(self):
        with self.service.tx() as db:
            def emit(kind, text, run=1, **kwargs):
                return tagged(db, self.rid, kind, "gpt", text, run_id=run, **kwargs)

            emit("message", "start")
            for _ in range(400):
                last = emit("delta", "字")
            emit("delta", "next", 2)
            emit("tool", "read_file · 完成")
            emit("delta", "end")
            cursor = emit("message", "finish")
            emit("reasoning_delta", "hidden")
            emit("message", "private", visibility="private", targets=["gpt"])
        view = self.api("GET", "/view")
        legacy = self.api("GET", "")
        self.assertEqual(len([e for e in legacy["events"] if e["kind"] == "delta"]), 402)
        self.assertEqual(view["cursor"], cursor)
        self.assertEqual([e["text"] for e in view["events"]], ["start", "字"*400, "next", "read_file · 完成", "end", "finish"])
        self.assertEqual(view["events"][1]["id"], last)
        self.assertEqual(view["events"][3]["tool_receipt"]["status"], "完成")
        for key, path in (("discussion", "/discussion"), ("stage_actions", "/stage-actions"),
                          ("execution_trace", "/execution/trace")):
            self.assertEqual(view[key], self.api("GET", path))
        self.assertLess(len(json.dumps(view)), len(json.dumps(legacy)) // 3)
        tail = self.api("GET", f"/view?after={cursor}")
        self.assertEqual((tail["events"], tail["cursor"]), ([], cursor))
        with self.service.tx() as db:
            seq = emit("message", "new")
        tail = self.api("GET", f"/view?after={cursor}")
        self.assertEqual([e["id"] for e in tail["events"]], [seq])
        self.assertEqual(tail["cursor"], seq)

    def test_history_pages_preserve_text_groups_privacy_and_forward_cursor(self):
        with self.service.tx() as db:
            for n in range(7):
                tagged(db, self.rid, "message", "gpt", str(n), run_id=n + 1)
                for _ in range(6):
                    tagged(db, self.rid, "delta", "gpt", "片", run_id=n + 1)
                tagged(db, self.rid, "message", "gpt", "秘密", visibility="private", targets=["gpt"])
                tagged(db, self.rid, "reasoning_delta", "gpt", "不可见")
        legacy = self.api("GET", "/view")
        page = self.api("GET", "/view?limit=3")
        self.assertEqual(page["cursor"], legacy["cursor"])
        self.assertLess(len(page["events"]), len(legacy["events"]))
        events = page["events"]
        with self.service.tx() as db:
            new = tagged(db, self.rid, "message", "gpt", "新消息")
        for _ in range(10):
            if not page["history_before"]:
                break
            page = self.api("GET", f"/view?limit=3&before={page['history_before']}")
            events = page["events"] + events
        self.assertEqual(events, legacy["events"])
        tail = self.api("GET", f"/view?after={legacy['cursor']}&limit=3")
        self.assertEqual([e["id"] for e in tail["events"]], [new])
        for query in ("limit=-1", "limit=0", "limit=xyz", "limit=3&before=-2", "before=2&after=1"):
            with self.subTest(query=query), self.assertRaises(HTTPError) as exc:
                self.api("GET", "/view?" + query)
            self.assertEqual(exc.exception.code, 400)

    def test_compact_history_keeps_live_events_and_fetches_one_public_trace(self):
        other = self.service.create()["id"]
        with self.service.tx() as db:
            source = tagged(db, self.rid, "user", "user", "测试")
            runs = []
            for status in ("succeeded", "waiting_user"):
                run = db.execute("INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?, 'direct',? ,?,?)",
                                 (self.rid, "gpt", status, source)).lastrowid
                runs.append(run)
                tagged(db, self.rid, "delta", "gpt", "检查中", run_id=run)
                for n in range(3):
                    for state in ("started", "completed"):
                        tagged(db, self.rid, "tool", "gpt", dict(name="command", status=state, call_id=str(n),
                               command="echo " + str(n), output="详情" + str(n)), run_id=run)
                tagged(db, self.rid, "message", "gpt", "不公开", run_id=run, visibility="private", targets=["gpt"])
                tagged(db, self.rid, "reasoning_delta", "gpt", "不公开", run_id=run)
                tagged(db, self.rid, "message", "gpt", "已回复", run_id=run)
        full = self.api("GET", "/view")
        compact = self.api("GET", "/view?limit=20&compact=1")
        self.assertEqual(compact["cursor"], full["cursor"])
        done, active = runs
        select = lambda view, run: [e for e in view["events"] if e["run_id"] == run]
        self.assertEqual(select(compact, active), select(full, active))
        preview = select(compact, done)
        self.assertEqual([e["kind"] for e in preview], ["tool", "message"])
        self.assertEqual(preview[0]["worker_preview"]["count"], 3)
        self.assertNotIn("详情0", str(preview))
        trace = self.api("GET", f"/runs/{done}/activity")
        self.assertEqual(trace["events"], select(full, done))
        self.assertNotIn("不公开", str(trace))
        for path in (f"/api/chats/{other}/runs/{done}/activity", "/runs/99999999/activity"):
            with self.assertRaises(HTTPError) as exc:
                self.api("GET", path)
            self.assertEqual(exc.exception.code, 404)

    def test_refresh_repairs_earlier_questions_and_addenda(self):
        with self.service.tx() as db:
            user = tagged(db, self.rid, "user", "user", "补充")
            ask = tagged(db, self.rid, "message", "gpt", "问题", event_type="agent_question")
            hidden = tagged(db, self.rid, "message", "gpt", "secret", event_type="native_approval", visibility="private")
            q = tagged(db, self.rid, "message", "gpt", "授权", event_type="native_approval")
        self.service.framework.native_approvals[q] = {"options": ["允许"]}
        self.assertTrue(self.api("GET", "/view")["events"][-1]["native_approval"])
        with self.service.tx() as db:
            db.execute("UPDATE events SET kind='note',event_type='proposal_addendum' WHERE id=?", (user,))
            db.execute("UPDATE events SET event_type='question_deferred' WHERE id=?", (ask,))
        self.service.framework.native_approvals.pop(q)
        tail = self.api("GET", f"/view?after={q}")
        updates = {e["id"]: e for e in tail["updates"]}
        self.assertEqual(updates[user]["kind"], "note")
        self.assertEqual(updates[ask]["event_type"], "question_deferred")
        self.assertIsNone(updates[q]["native_approval"])
        self.assertNotIn(hidden, updates)

    def test_idle_reads_do_not_wake_workers_but_committing_a_message_does(self):
        service = self.service
        with service.condition, patch.object(service.condition, "notify_all") as notify:
            service.framework.chat_view(self.rid, {})
            service.workbench.sidebar()
            service.framework.route("GET", self.base + "/participants/gpt/private?compact=1", {})
            notify.assert_not_called()
            with service.tx() as db:
                with service.tx():
                    tagged(db, self.rid, "message", "gpt", "new")
            notify.assert_called_once()

    def test_idle_view_work_does_not_scale_with_old_fragments_or_unrelated_rooms(self):
        service = self.service
        other = service.create()["id"]
        with service.tx() as db:
            contract = tagged(db, self.rid, "contract", "user", "contract")
            db.execute("UPDATE rooms SET phase='done',contract_id=? WHERE id=?", (contract, self.rid))
            db.executemany("INSERT INTO proposals(room_id,version,event_id,summary_text,status,contract_id) "
                           "VALUES(?,?,?,'summary','approved',?)",
                           [(self.rid, n, contract, contract) for n in range(1, 9)])
            note = tagged(db, self.rid, "note", "user", "one", event_type="proposal_addendum")
            db.execute("UPDATE events SET proposal_version=2 WHERE id=?", (note,))

        def measure(after):
            # Count query work, independent of machine speed or test runner load.
            ticks = []
            with service.condition:
                db.set_progress_handler(lambda: ticks.append(1), 100)
                try:
                    view = service.framework.chat_view(self.rid, {"after": str(after)})
                finally:
                    db.set_progress_handler(None, 0)
            self.assertEqual(view["events"], [])
            self.assertEqual(view["proposals"][1]["addenda"], [{"id": note, "text": "one"}])
            self.assertEqual(view["proposals"][2]["addenda"], [])
            return len(ticks)

        initial = measure(note)
        with service.tx():
            db.executemany("INSERT INTO events(room_id,kind,actor,text) VALUES(?,'delta','gpt','x')",
                           [(self.rid,)] * 4000)
            db.executemany("INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?,'direct','gpt','completed',1)",
                           [(other,)] * 1000)
            last = tagged(db, self.rid, "message", "gpt", "done")
        self.assertLess(measure(last), initial + 50)

    def test_stream_heartbeats_keep_their_deadline_when_another_room_is_active(self):
        service = self.service
        server = self.enterContext(room_app.make_server(service, port=0))
        reply = Mock()
        reply.wfile.write.side_effect = [None, BrokenPipeError]
        # Simulate a stream woken every 4s by unrelated commits. No wall-clock wait.
        with service.condition, patch.object(service.condition, "wait", side_effect=[True] * 4) as wait, \
                patch.object(room_app, "time") as clock:
            clock.monotonic.side_effect = range(0, 30, 4)
            with self.assertRaises(BrokenPipeError):
                server.RequestHandlerClass.events(reply, self.rid, 0, None)
        reply.wfile.write.assert_called_with(b": heartbeat\n\n")
        self.assertEqual([call.kwargs["timeout"] for call in wait.call_args_list], [8, 4])

    def test_stream_skips_already_scanned_private_tail_and_sends_next_visible_event(self):
        service = self.service
        server = self.enterContext(room_app.make_server(service, port=0))
        with service.tx() as db:
            db.executemany("INSERT INTO events(room_id,kind,actor,text,visibility,targets) "
                           "VALUES(?,'delta','gemini','secret','private',?)",
                           [(self.rid, '["gemini"]')] * 2000)
        for seat in (None, "gpt"):
            with self.subTest(seat=seat), service.condition:
                ticks, scans = [], []
                reply = Mock()
                reply.wfile.write.side_effect = [None, BrokenPipeError]

                def wake(timeout):
                    scans.append(len(ticks))
                    ticks.clear()
                    if len(scans) == 2:
                        tagged(db, self.rid, "message", "gpt", "visible",
                               visibility="private" if seat else "public", targets=[seat] if seat else [])
                    self.assertLessEqual(len(scans), 2)
                    return True

                with patch.object(service.condition, "wait", side_effect=wake):
                    db.set_progress_handler(lambda: ticks.append(1), 100)
                    try:
                        with self.assertRaises(BrokenPipeError):
                            server.RequestHandlerClass.events(reply, self.rid, 0, seat)
                    finally:
                        db.set_progress_handler(None, 0)
                        db.commit()
                self.assertIn(b"visible", reply.wfile.write.call_args.args[0])
                self.assertLess(scans[1], 5)

    def test_compact_whisper_cursor_belongs_only_to_requested_seat(self):
        with self.service.tx() as db:
            tagged(db, self.rid, "whisper", "gpt", "hello", visibility="private", targets=["gpt"])
            tagged(db, self.rid, "message", "gpt", "hidden", visibility="private", targets=["gpt"],
                   event_type="reasoning_delta")
            last = tagged(db, self.rid, "delta", "gpt", "partial", visibility="private", targets=["gpt"])
            tagged(db, self.rid, "whisper", "gemini", "elsewhere", visibility="private", targets=["gemini"])
            tagged(db, self.rid, "user", "user", "public")
        path = "/participants/gpt/private"
        original = self.api("GET", path)
        self.assertEqual([e["text"] for e in original["events"]], ["hello", "hidden", "partial"])
        view = self.api("GET", path + "?compact=1")
        self.assertEqual([e["text"] for e in view["events"]], ["hello"])
        self.assertEqual(view["cursor"], last)
        self.assertEqual(self.api("GET", "/participants/claude/private?compact=1")["cursor"], 0)

    def test_waiting_workflow_controls_and_sidebar_remain_consistent_across_refresh(self):
        graph = dict(nodes=[dict(id="start", kind="start"), dict(id="gate", module="approval"),
                            dict(id="end", kind="end")],
                     edges=[dict(id="a", source="start", outcome="next", target="gate"),
                            dict(id="b", source="gate", outcome="approved", target="end"),
                            dict(id="c", source="gate", outcome="rejected", target="end")])
        self.api("PUT", "/workflow", dict(graph=graph, revision=self.api("GET", "/workflow")["revision"]))
        run = self.api("POST", "/workflow/runs", dict(request_id="wait"))
        first = self.api("GET", "/view")
        view = self.api("GET", f'/view?after={first["cursor"]}')
        self.assertEqual(view["stage_actions"], first["stage_actions"])
        self.assertEqual(view["stage_actions"]["workflow_status"], "waiting_human")
        self.assertEqual(view["stage_actions"]["workflow_run_id"], run["id"])
        self.assertEqual(view["stage_actions"]["actions"], [])
        chat = self.api("GET", "/api/sidebar")["chats"][0]
        self.assertEqual(chat["attention"], "待人工确认")
        self.assertEqual(view["stage_actions"]["wait_reason"]["code"], "human_confirmation")
        self.assertEqual(view["stage_actions"]["wait_reason"]["severity"], "info")
        self.assertFalse(chat["busy"])
        body = dict(key=chat["attention_key"], ignored=True)
        self.api("POST", "/attention", body)
        hidden = self.api("GET", "/api/sidebar")["chats"][0]
        self.assertIsNone(hidden["attention"])
        self.assertEqual(hidden["ignored_attention"], "待人工确认")
        after = self.api("GET", "/view")
        self.assertEqual(after["stage_actions"], first["stage_actions"])
        self.assertEqual(after["cursor"], first["cursor"])
        self.assertEqual(after["runs"], first["runs"])
        self.api("POST", "/attention", dict(body, ignored=False))
        self.assertEqual(self.api("GET", "/api/sidebar")["chats"][0], chat)

    def test_ignore_attention_is_scoped_to_one_public_stop(self):
        def sidebar():
            return {c["id"]: c for c in self.api("GET", "/api/sidebar")["chats"]}

        other = self.service.create()["id"]
        with self.service.tx() as db:
            db.execute("UPDATE rooms SET phase='paused'")
            tagged(db, self.rid, "error", "gpt", "超时", event_type="member_status")
        old = dict(key=sidebar()[self.rid]["attention_key"], ignored=True)
        for invalid, expected in (({}, 400), (dict(old, ignored="false"), 400),
                                  (dict(old, action="approve"), 400), (dict(old, key=""), 400),
                                  (dict(old, key=sidebar()[other]["attention_key"]), 409)):
            with self.subTest(invalid=invalid), self.assertRaises(HTTPError) as exc:
                self.api("POST", "/attention", invalid)
            self.assertEqual(exc.exception.code, expected)
        self.api("POST", "/attention", old)
        with self.service.tx() as db:
            tagged(db, self.rid, "error", "gpt", "私聊", visibility="private")
            tagged(db, self.rid, "tool", "gpt", "普通进度")
        current = sidebar()
        self.assertEqual(current[other]["attention"], "已暂停")
        self.assertEqual(current[self.rid]["ignored_attention"], "已暂停")
        with self.service.tx() as db:
            tagged(db, self.rid, "error", "gpt", "超时", event_type="member_status")
        self.assertEqual(sidebar()[self.rid]["attention"], "已暂停")
        with self.assertRaises(HTTPError) as exc:
            self.api("POST", "/attention", old)
        self.assertEqual(exc.exception.code, 409)
        self.assertEqual(sidebar()[self.rid]["attention"], "已暂停")

    def test_invalid_or_unrelated_cursor(self):
        for invalid in ["-1", "1.2", "true", "9"*30]:
            with self.subTest(invalid=invalid), self.assertRaises(HTTPError) as exc:
                self.api("GET", "/view?after=" + invalid)
            self.assertEqual(exc.exception.code, 400)
        other = self.service.create()["id"]
        with self.service.tx() as db:
            tagged(db, self.rid, "user", "user", "my room")
            seq = tagged(db, other, "user", "user", "other")
        view = self.api("GET", f"/view?after={seq}")
        self.assertEqual(view["after"], 0)
        self.assertEqual([e["text"] for e in view["events"]], ["my room"])

    def test_sidebar_has_folders_and_public_attention_without_opening_any_project(self):
        pid = self.api("GET", "")["chat"]["project_id"]
        folder = self.api("POST", "/api/sidebar-folders", {"project_id": pid, "name": "设计"})
        self.api("PATCH", "/folder", {"folder_id": folder["id"]})
        with self.service.tx() as db:
            q = tagged(db, self.rid, "message", "gpt", "private", event_type="native_approval", visibility="private")
        self.service.framework.native_approvals[q] = {"options": ["secret"]}
        with patch.object(self.service.workbench, "project", side_effect=AssertionError):
            sidebar = self.api("GET", "/api/sidebar")
        self.assertEqual(sidebar["folders"][0]["name"], "设计")
        self.assertEqual(sidebar["projects"][0]["id"], pid)
        self.assertEqual(sidebar["chats"][0]["folder_id"], folder["id"])
        self.assertFalse(sidebar["chats"][0]["attention"])
        self.assertNotIn("secret", json.dumps(sidebar))
        with self.service.tx() as db:
            q = tagged(db, self.rid, "message", "gpt", "confirm", event_type="native_approval")
        self.service.framework.native_approvals[q] = {"options": ["允许"]}
        self.assertEqual(self.api("GET", "/api/sidebar")["chats"][0]["attention"], "待授权")
        key = self.api("GET", "/api/sidebar")["chats"][0]["attention_key"]
        self.api("POST", "/attention", dict(key=key, ignored=True))
        self.assertIn(q, self.service.framework.native_approvals)
        self.assertIsNone(self.api("GET", "/api/sidebar")["chats"][0]["attention"])
        with self.service.tx() as db:
            new = tagged(db, self.rid, "message", "gpt", "confirm", event_type="native_approval")
        self.service.framework.native_approvals[new] = {"options": ["允许"]}
        self.assertEqual(self.api("GET", "/api/sidebar")["chats"][0]["attention"], "待授权")
