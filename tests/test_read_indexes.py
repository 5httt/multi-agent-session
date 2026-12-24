"""Regression budgets count SQL work, independent of wall clock or filesystem speed."""

import json
import unittest

from backend import deliveries, framework, plan_history, room_context
from tests.test_framework import FrameworkFixture


class ReadIndexTests(FrameworkFixture, unittest.TestCase):
    def measure(self, action):
        queries, ticks = [], []
        with self.service.condition:
            db = self.service.db
            db.set_trace_callback(queries.append)
            db.set_progress_handler(lambda: ticks.append(1), 100)
            try:
                result = action()
            finally:
                db.set_trace_callback(None)
                db.set_progress_handler(None, 0)
        return result, len(queries), len(ticks)

    def test_compact_view_keeps_first_metadata_and_last_cursor_at_every_boundary(self):
        with self.service.tx() as db:
            for n, (kind, actor, run, visibility) in enumerate([
                ("delta", "gpt", 1, "public"), ("delta", "gpt", 1, "public"),
                ("delta", "gpt", 1, "private"), ("reasoning_delta", "gpt", 1, "public"),
                ("delta", "gpt", 1, "public"), ("delta", "claude", 1, "public"),
                ("delta", "claude", 2, "public"), ("tool", "claude", 2, "public"),
                ("delta", "claude", None, "public"), ("delta", "claude", None, "public"),
                ("message", "claude", 2, "public"), ("delta", "gpt", 3, "public"),
                ("delta", "gpt", 3, "public"),
            ]):
                db.execute("INSERT INTO events(room_id,actor,kind,text,run_id,visibility,author_tag) VALUES(?,?,?,?,?,?,?)",
                           (self.rid, actor, kind, f"文本{n}", run, visibility, f"标签{n}"))
            raw = self.service.snapshot(self.rid)["events"]
            for after in [0] + [item["id"] for item in raw]:
                expected = []
                for row in raw:
                    if row["id"] <= after or row["kind"] == "reasoning_delta":
                        continue
                    if (expected and row["kind"] == "delta" and
                            all(row[k] == expected[-1][k] for k in ("kind", "actor", "run_id"))):
                        expected[-1]["text"] += row["text"]
                        expected[-1]["seq"] = expected[-1]["id"] = row["id"]
                    else:
                        expected.append(row.copy())
                self.assertEqual(self.service.framework.view_events(db, self.rid, after), expected)

    def test_list_filters_before_loading_graphs(self):
        with self.service.tx() as db:
            pid = self.service.find(db, self.rid)["project_id"]
            db.execute("INSERT INTO projects(id,name,path) VALUES('other','other','other')")
            db.executemany("INSERT INTO workflow_templates(id,name,scope,project_id,graph) VALUES(?,?,'project',?,?)",
                           [(f"wf_{i:02}", str(i), pid if i < 15 else "other", '{"nodes":[{},{}],"edges":[]}')
                            for i in range(50)])
        result, queries, _ = self.measure(lambda: self.service.framework.route(
            "GET", "/api/workflows?project_id=" + pid + "&scope=project", {})[1]["workflows"])
        self.assertEqual([w["name"] for w in result], [str(i) for i in range(15)])
        self.assertTrue(all(w["builtin"] is False and w["node_count"] == 2 and "graph" not in w for w in result))
        self.assertLessEqual(queries, 2)

    def test_all_proposal_notes_are_batched_and_keep_versions_and_visibility(self):
        with self.service.tx() as db:
            rid = self.rid
            seq = framework.tagged(db, rid, "message", "gpt", "确认？")
            db.executemany("INSERT INTO proposals(room_id,version,event_id,summary_text,sections,status) "
                           "VALUES(?,?,?,'历史','{}','approved')", [(rid, i, seq) for i in range(1, 81)])
            for kind, text, version, visibility in [
                ("proposal_addendum", "先做导出", 8, "public"), ("proposal_addendum", "另一版", 1, "public"),
                ("proposal_addendum", "私聊", 8, "private"), ("question_answer", "同意", 8, "public"),
            ]:
                db.execute("INSERT INTO events(room_id,actor,kind,text,event_type,proposal_version,visibility,refs) "
                           "VALUES(?,'user','note',?,?,?,?,?)", (rid, text, kind, version, visibility, json.dumps([seq])))
            notes = framework.proposal_notes(db, rid, 8)
            entries, queries, _ = self.measure(lambda: framework.proposals(db, rid))
        self.assertEqual(entries[7]["addenda"], notes)
        self.assertEqual(entries[7]["user_addendum"], f"先做导出\n对齐提问 #{seq} 确认？\n用户答复：同意")
        self.assertEqual(entries[0]["user_addendum"], "另一版")
        self.assertEqual(entries[-1]["addenda"], [])
        self.assertLessEqual(queries, 2)

    def test_status_and_history_skip_old_runs_and_non_message_fragments(self):
        with self.service.tx() as db:
            room = self.service.find(db, self.rid)
            framework.tagged(db, self.rid, "user", "user", "题目")
            db.executemany("INSERT INTO events(room_id,kind,actor,text) VALUES(?,'delta','gpt','x')",
                           [(self.rid,)] * 5000)
            db.executemany("INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?,'direct','gpt','completed',1)",
                           [(self.rid,)] * 3000)
            last = framework.tagged(db, self.rid, "message", "gpt", "已完成")
            task = dict(participant_id="gpt", cutoff=last, visibility="public", supplement_ids="[]", params="{}")
            status, _, status_work = self.measure(lambda: framework.pause_state(db, room))
            history, _, history_work = self.measure(lambda: framework.history_receipt(db, room, task, None, 1))
        self.assertEqual(status, "idle")
        self.assertEqual([e["excerpt"] for e in history["messages"]], ["题目", "已完成"])
        self.assertLess(status_work, 15)
        self.assertLess(history_work, 15)

    def test_public_directory_and_retry_do_not_include_private_messages(self):
        with self.service.tx() as db:
            rid = self.rid
            seq = framework.tagged(db, rid, "user", "user", "题目")
            failed = db.execute("INSERT INTO runs(room_id,role,actor,status,source_id) "
                                "VALUES(?,'review','gpt','failed',?)", (rid, seq)).lastrowid
            framework.tagged(db, rid, "message", "gpt", "公开说明", run_id=failed)
            framework.tagged(db, rid, "message", "gpt", "私信", visibility="private", run_id=failed)
            directory = room_context.list_messages(db, rid, 1)
            retry = dict(actor="gpt", role="backend", source_id=seq, retry_of=failed)
            prompt = room_context.build_prompt(db, retry, self.service.find(db, rid))[0]
        self.assertEqual([e["excerpt"] for e in directory["messages"]], ["题目", "公开说明"])
        self.assertNotIn("私信", prompt)

    def test_legacy_plans_and_prompt_skip_stream_fragments_and_other_seats(self):
        with self.service.tx() as db:
            rid = self.rid
            first = framework.tagged(db, rid, "user", "user", "题目")
            db.executemany("INSERT INTO events(room_id,kind,actor,text) VALUES(?,'delta','gpt','x')", [(rid,)] * 5000)
            db.executemany("INSERT INTO runs(room_id,role,actor,chat_id,status,source_id) "
                           "VALUES(?,'direct','claude',2,'completed',?)", [(rid, first)] * 3000)
            current = framework.tagged(db, rid, "decision", "user", "曾经拍板")
            frozen = framework.tagged(db, rid, "progress", "system", "旧定稿", event_type="contract_frozen")
            framework.tagged(db, rid, "contract", "user", "隐藏", visibility="private")
            stage = framework.tagged(db, rid, "decision", "user", "变更阶段", event_type="stage_advance")
            db.execute("UPDATE rooms SET contract_id=? WHERE id=?", (current, rid))
            room = self.service.find(db, rid)
            history, _, work = self.measure(lambda: plan_history.history(db, room))
            self.assertEqual({p["event_id"] for p in history["plans"]}, {current, frozen})
            self.assertLess(work, 20)
            turn = dict(actor="gpt", role="backend", source_id=first, retry_of=None)
            chat = dict(id=1, native="first-session", native_client="codex", since=0, task_id=first)
            (prompt, cursor, _), _, work = self.measure(lambda: room_context.build_prompt(db, turn, room, chat))
            self.assertEqual(cursor, stage)
            self.assertIn("变更阶段", prompt)
            self.assertNotIn("隐藏", prompt)
            self.assertNotIn("旧定稿", prompt)
            self.assertLess(work, 15)

    def test_compiling_repeated_seats_reuses_profiles_only_inside_the_current_request(self):
        step = dict(agents=["gpt"], module="implement")
        nodes = [dict(id="start", kind="start"), dict(id="talk", agents=["gpt"], module="discussion"),
                 *[dict(step, id=f"s{i}") for i in range(30)], dict(id="end", kind="end")]
        graph = dict(nodes=nodes, edges=[dict(id=f"e{i}", source=a["id"], target=b["id"],
                     outcome=("next", "consensus")[i] if i < 2 else "completed")
                     for i, (a, b) in enumerate(zip(nodes, nodes[1:]))])
        with self.service.tx() as db:
            room = self.service.find(db, self.rid)
            compile_graph = lambda: self.service.workflows.compile(db, room, graph)
            (check, snap), queries, _ = self.measure(compile_graph)
            self.assertTrue(check["valid"], check["errors"])
            self.assertLess(queries, 20)
            self.assertFalse(snap["agents"]["talk"]["gpt"]["options"]["ask_user"])
            self.assertTrue(snap["agents"]["s0"]["gpt"]["options"]["ask_user"])
            nodes[-2]["parameters"] = {"model": "fixture"}
            (_, updated), second, _ = self.measure(compile_graph)
            self.assertGreater(second, queries)
            self.assertEqual(updated["agents"]["s29"]["gpt"]["options"]["model"], "fixture")

    def test_sidebar_and_seat_status_batch_public_results_only(self):
        with self.service.tx() as db:
            rid = self.rid
            db.executemany("INSERT INTO runs(room_id,role,actor,status,source_id,visibility)"
                           " VALUES(?,'direct','gpt',?,1,?)", [(rid, "succeeded", "public"), (rid, "failed", "private")])
            for i in range(30):
                seq = framework.tagged(db, rid, "message", "gpt", str(i), event_type="native_approval")
                self.service.framework.native_approvals[seq] = dict(options=["本次允许"])
            sidebar, queries, _ = self.measure(self.service.workbench.sidebar)
            self.assertEqual(sidebar["chats"][0]["attention"], "待授权")
            self.assertLessEqual(queries, 4)
            seats, queries, _ = self.measure(lambda: self.service.framework.seat_rows(db, rid))
            self.assertEqual({s["id"]: s["status"] for s in seats}, {"gpt":"succeeded", "gemini":"idle", "claude":"idle"})
            self.assertEqual(queries, 1)

    def test_revisiting_many_blocks_batches_peer_messages_and_keeps_session_boundaries(self):
        with self.service.tx() as db:
            wid = db.execute("INSERT INTO workflow_runs(room_id,request_id,revision,snapshot,status) "
                             "VALUES(?,'revisit',1,'{}','running')", (self.rid,)).lastrowid
            chat = db.execute("SELECT id FROM chats WHERE room_id=? LIMIT 1", (self.rid,)).fetchone()[0]
            inputs = []
            for n in range(30):
                eid = db.execute("INSERT INTO workflow_entries(workflow_run_id,node_id,status,members,inputs,votes) "
                                 "VALUES(?,?,'completed','[]','[]','[{}]')", (wid, f"n{n}")).lastrowid
                inputs.append(dict(entry_id=eid, text="own-argument"))
                for seat in ("gpt", "gemini"):
                    params = json.dumps(dict(_discussion_native="native", _discussion_route="route"))
                    task = db.execute("INSERT INTO runs(room_id,role,actor,participant_id,status,marker,source_id,"
                                      "workflow_entry_id,chat_id,params,cutoff) VALUES(?,'review',?,?,'succeeded',"
                                      "'workflow',1,?,?,?,0)", (self.rid, seat, seat, eid, chat, params)).lastrowid
                    framework.tagged(db, self.rid, "message", seat, "own-argument" if seat == "gpt" else f"peer-{n}",
                                     run_id=task, event_type="workflow_result")
            entry = dict(workflow_run_id=wid, inputs=json.dumps(inputs))
            def dispatch(route):
                return deliveries.workflow_inputs(db, entry, True, "gpt", "native", chat, (route, route))
            actual, queries, _ = self.measure(lambda: dispatch("route"))
            self.assertEqual(dispatch("other-route"), inputs)
        self.assertEqual([item["text"].splitlines()[-1] for item in actual], [f"peer-{n}" for n in range(30)])
        self.assertLessEqual(queries, 2)

    def test_workflow_detail_batches_calls_and_tasks_without_crossing_runs(self):
        with self.service.tx() as db:
            snap = dict(graph={"edges": []}, nodes={"split": dict(id="split", mode="worktree", outputs=[])}, agents={})
            for i in range(2):
                wid = db.execute("INSERT INTO workflow_runs(room_id,request_id,revision,snapshot,status) "
                                 "VALUES(?,?,1,?,'completed')", (self.rid, str(i), json.dumps(snap))).lastrowid
                for n in range(30):
                    eid = db.execute("INSERT INTO workflow_entries(workflow_run_id,node_id,status,members,inputs) "
                                     "VALUES(?,'split','completed','[]','[]')", (wid,)).lastrowid
                    run = db.execute("INSERT INTO runs(room_id,role,actor,status,source_id,workflow_entry_id) "
                                     "VALUES(?,'worktree','gpt','succeeded',1,?)", (self.rid, eid)).lastrowid
                    db.executemany("INSERT INTO workflow_calls VALUES(?,?,?,?,'completed')",
                                   [(eid, run, k, json.dumps(dict(name=f"{i}-{n}-{k}"))) for k in ("b", "a")])
            state, queries, _ = self.measure(lambda: self.service.workflows.state(db, self.rid, wid))
        self.assertEqual(len(state["entries"]), 30)
        for n, entry in enumerate(state["entries"]):
            self.assertEqual([c["name"] for c in entry["calls"]], [f"1-{n}-a", f"1-{n}-b"])
            self.assertEqual([t["id"] for t in entry["tasks"]], [entry["calls"][0]["task_id"]])
        self.assertLessEqual(queries, 5)
