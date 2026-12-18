"""Executable canvas contracts, using the existing worker and native transport seam."""

import json
import sys
import threading
import unittest
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from backend import room_app
from backend.agents.native_turns import AcpSession
from tests.test_framework import FrameworkFixture
from tests.test_workflow_permissions import PROGRAM as PERMISSION_FIXTURE


def review_details():
    return dict(reason="已核对交付范围", evidence=["回归通过"], remaining=[], unverified=[])


def graph():
    return {
        "nodes": [
            {"id": "start", "kind": "start", "position": {"x": 0, "y": 0}},
            {"id": "write", "module": "write_frontend", "agents": ["gpt"], "task": "实现页面",
             "permissions": {"read": ["."], "write": ["src"], "terminal": False}},
            {"id": "review", "module": "review", "agents": ["claude"], "inputs": ["write"]},
            {"id": "end", "kind": "end"},
        ],
        "edges": [
            {"id": "a", "source": "start", "outcome": "next", "target": "write"},
            {"id": "b", "source": "write", "outcome": "completed", "target": "review"},
            {"id": "c", "source": "review", "outcome": "approved", "target": "end"},
            {"id": "d", "source": "review", "outcome": "changes_requested", "target": "write", "max_loops": 1},
        ],
    }


class WorkflowTests(FrameworkFixture, unittest.TestCase):
    def test_discussion_continuation_delivers_only_unseen_peer_messages(self):
        self.save(dict(nodes=[dict(id="start", kind="start"),
                              dict(id="talk", module="discussion", agents=["gemini","gpt","claude"], task="initial brief"),
                              dict(id="end", kind="end")],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        def discuss(actor, role, prompt, native, *args, **kw):
            number = len(self.calls) + 1
            self.calls.append(prompt)
            version = (number - 1) // 3 + 1
            vote = dict(outcome="agree", proposal_version=version)
            if number == 2:
                vote.update(outcome="refine", proposal="revised version")
            return f"statement-{number}\n[[WORKFLOW_RESULT {json.dumps(vote)}]]", native or str(uuid.uuid4())
        self.service.runner = discuss
        self.done(self.start())
        self.assertEqual(len(self.calls), 6)
        for i, (prompt, expected) in enumerate(zip(self.calls, [[], [1], [1,2], [2,3], [3,4], [4,5]])):
            self.assertEqual([n for n in range(1,7) if f"statement-{n}" in prompt], expected)
            self.assertEqual("initial brief" in prompt, i < 3)
        self.assertNotIn("revised version", self.calls[4])

    def test_discussion_retries_keep_unconfirmed_messages_and_rebuild_a_new_session(self):
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                              dict(id="talk", module="discussion", agents=["gpt","claude"], task="original brief")],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        def runner(actor, role, prompt, native, *args, **kw):
            number = len(self.calls) + 1
            self.calls.append(prompt)
            if number in (4, 5):
                raise RuntimeError("temporary disconnect")
            version = 1 if number <= 2 else 2
            return f"peer-note-{number}\n" + self.result("refine" if number == 2 else "agree",
                proposal_version=version, proposal="current draft"), native or str(uuid.uuid4())
        self.service.runner = runner
        run = self.start()
        self.done(run, "waiting_human")
        self.api("PUT", f"/workflow/runs/{run['id']}/role-card",
                 dict(node_id="talk", seat_id="claude", role_card="verify edge cases"))
        self.api("POST", "/messages", dict(text="additional acceptance criterion", mode="note", client_request_id="late-note"))
        self.act(run, "resume")
        self.done(run, "waiting_human")
        with self.service.tx() as db:
            db.execute("UPDATE session_routes SET native=? WHERE binding_id=(SELECT chat_id FROM runs "
                       "WHERE workflow_entry_id IS NOT NULL AND participant_id='claude' ORDER BY id DESC LIMIT 1)",
                       (str(uuid.uuid4()),))
        self.act(run, "resume")
        self.done(run)
        for prompt in self.calls[3:5]:
            self.assertIn("peer-note-3", prompt)
            self.assertNotIn("peer-note-1", prompt)
            self.assertNotIn("original brief", prompt)
        self.assertIn("additional acceptance criterion", self.calls[4])
        self.assertIn("verify edge cases", self.calls[4])
        for text in ("peer-note-1", "peer-note-3", "original brief", "additional acceptance criterion", "current draft"):
            self.assertIn(text, self.calls[5])

    def test_role_cards_follow_the_next_dispatch_and_the_specific_seat(self):
        self.use_http()
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "global-v1"})
        self.api("POST", "/participants", {"id": "qa", "agent_id": "gpt"})
        value = graph()
        value["nodes"][1]["agent_overrides"] = {"gpt": {"role_card": "writer-card"}}
        value["nodes"][2].update(agents=["gpt", "qa"], agent_overrides={
            "gpt": {"role_card": "old-review"}, "qa": {"role_card": "test-review", "task": "verify-cases"}})
        self.save(value)
        entered, release = threading.Event(), threading.Event()
        def runner(actor, role, prompt, *args, **kw):
            if role == "single":
                entered.set()
                release.wait(5)
            return self.run_turn(actor, role, prompt, *args, **kw)
        self.service.runner = runner
        run = self.start()
        try:
            self.assertTrue(entered.wait(3))
            self.api("PATCH", "/api/agents/gpt", {"role_prompt": "global-v2"})
            path = f"/workflow/runs/{run['id']}/role-card"
            for bad in ({"seat_id": "missing", "role_card": "x"}, {"seat_id": "qa", "role_card": 5}):
                with self.assertRaises(HTTPError):
                    self.api("PUT", path, dict(node_id="review", **bad))
            self.api("PUT", path, dict(node_id="review", seat_id="gpt", role_card="api-review"))
        finally:
            release.set()
        self.done(run)
        writer, reviewer, qa = [c[2] for c in self.calls]
        self.assertIn("global-v1", writer)
        self.assertIn("writer-card", writer)
        for prompt in (reviewer, qa):
            self.assertIn("global-v2", prompt)
            self.assertNotIn("writer-card", prompt)
            self.assertNotIn("old-review", prompt)
        self.assertIn("api-review", reviewer)
        self.assertNotIn("test-review", reviewer)
        self.assertIn("test-review", qa)
        self.assertIn("verify-cases", qa)
        self.assertNotIn("api-review", qa)
        for visibility in ("directed", "private"):
            self.send("单独问一个问题", targets=["gpt"], visibility=visibility)
            self.wait(lambda _: len(self.calls) == (4 if visibility == "directed" else 5))
            self.assertIn("global-v2", self.calls[-1][2])
            self.assertNotIn("api-review", self.calls[-1][2])

    def result(self, outcome, **values):
        if outcome == "approved":
            values.setdefault("completion", review_details())
        return "本轮证据\n[[WORKFLOW_RESULT " + json.dumps(dict(outcome=outcome, **values)) + "]]"

    def run_turn(self, actor, role, prompt, native, cwd, callback, cancel, **options):
        self.calls.append((actor, role, prompt, native))
        if role == "single":
            (cwd / "src").mkdir(exist_ok=True)
            (cwd / "src" / "test.txt").write_text("done", "utf8")
            return self.result("completed"), native or str(uuid.uuid4())
        return self.result("approved"), native or str(uuid.uuid4())

    def save(self, value):
        prior = self.api("GET", "/workflow")
        return self.api("PUT", "/workflow", dict(graph=value, revision=prior["revision"]))

    def start(self):
        return self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))

    def state(self, run):
        return self.api("GET", f'/workflow/runs/{run["id"]}')

    def done(self, run, status="completed"):
        self.wait(lambda _: self.state(run)["status"] == status)
        return self.state(run)

    def act(self, run, action, **data):
        return self.api("POST", f'/workflow/runs/{run["id"]}/actions', dict(request_id=uuid.uuid4().hex,
            entry_id=self.state(run)["current_entry_id"], action=action, **data))

    def restart(self):
        self.service.close()
        self.service = room_app.RoomService(self.root, runner=self.run_turn, native_store=False)
        self.addCleanup(self.service.close)

    def test_draft_validation_http_and_execution(self):
        self.use_http()
        value = graph()
        self.assertEqual(self.save(value)["graph"], value)
        self.assertEqual(self.api("GET", "/workflow")["graph"], value)
        self.assertTrue(self.api("POST", "/workflow/validate", {})["valid"])
        state = self.done(self.start())
        self.assertEqual([e["node_id"] for e in state["entries"]], ["write", "review"])
        self.assertIn("实现页面", self.calls[0][2])
        self.assertIn("本轮证据", self.calls[1][2])
        self.assertNotEqual(self.calls[0][3], "inherited-old-thread")

    def test_cancel_preserves_final_native_receipt_without_advancing_the_node(self):
        self.save(graph())
        def interrupted(actor, role, prompt, native, cwd, notify, cancel, **options):
            call = dict(call_id="cancel-test", name="Write", paths=["src/file"], operation="write")
            notify("workflow_tool", dict(call, status="started"))
            cancel.set()
            notify("workflow_tool", dict(call, status="failed"))
            notify("tool", dict(call, status="failed", exit_code=1))
            notify("delta", "discarded-after-cancel")
            raise RuntimeError("fixture cancellation")
        self.service.runner = interrupted
        run = self.start()
        self.wait(lambda _: self.state(run)["status"] == "waiting_human")
        entry, = self.state(run)["entries"]
        self.assertEqual([(c["call_id"], c["status"]) for c in entry["calls"]], [("cancel-test", "failed")])
        events = self.service.snapshot(self.rid)["events"]
        self.assertTrue(any((e.get("tool_receipt") or {}).get("exit_code") == 1 for e in events))
        self.assertFalse(any(e["text"] == "discarded-after-cancel" for e in events))

    def test_chat_replays_native_worker_calls_in_dispatch_order(self):
        from backend.agents.drivers import Turn
        self.use_http()
        def runner(actor, role, prompt, native, cwd, notify, cancel, **options):
            if role != "single":
                return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **options)
            turn = Turn(actor, role, cwd, notify)
            turn.public("先验证")
            turn.receive(dict(type="item.started",item=dict(id="tool-A",type="command_execution",command="python -V")))
            turn.receive(dict(type="item.completed",item=dict(id="tool-A",type="command_execution",status="completed",
                              aggregated_output="Python fixture",exit_code=0)))
            turn.public("版本已确认")
            return self.result("completed"), str(uuid.uuid4())
        self.service.runner = runner
        self.save(graph())
        self.done(self.start())
        snapshot = self.api("GET","")
        rid = next(r["id"] for r in snapshot["runs"] if r["role"]=="single")
        def process(data):
            return [e for e in data["events"] if e["run_id"]==rid and e["kind"] in ("delta","tool")]
        events = process(snapshot)
        self.assertEqual([e["kind"] for e in events], ["delta","tool","tool","delta"])
        start, end = [e["tool_receipt"] for e in events if e["kind"]=="tool"]
        self.assertEqual((start["command"],end["output"],end["exit_code"]), ("python -V","Python fixture",0))
        self.assertEqual(start["call_id"],end["call_id"])
        self.assertEqual(events, process(self.api("GET","")))

    def test_chat_and_run_detail_label_discussion_from_its_locked_graph(self):
        self.use_http()
        self.service.runner = lambda actor, role, *args, **kw: (
            self.result("agree", proposal_version=1) if actor == "gpt" else self.result("approved"),
            str(uuid.uuid4()),
        )
        value = dict(nodes=[dict(id="start", kind="start"),
                            dict(id="talk.v1", module="discussion", agents=["gpt"], name="讨论方案"),
                            dict(id="check", module="review", agents=["claude"], name="验收代码"),
                            dict(id="end", kind="end")],
                     edges=[dict(id="a", source="start", outcome="next", target="talk.v1"),
                            dict(id="b", source="talk.v1", outcome="consensus", target="check"),
                            dict(id="c", source="check", outcome="approved", target="end"),
                            dict(id="d", source="check", outcome="changes_requested", target="end")])
        self.save(value)
        self.done(self.start())
        value["nodes"][1]["name"] = "下一版名称"
        self.save(value)
        runs = self.api("GET", "")["runs"]
        self.assertTrue(all(r["role"] == "review" for r in runs))
        self.assertEqual([r["workflow_node_name"] for r in runs], ["讨论方案", "验收代码"])
        for r in runs:
            detail = self.api("GET", f'/api/runs/{r["id"]}')
            self.assertEqual((detail["workflow_entry_id"], detail["workflow_node_name"]),
                             (r["workflow_entry_id"], r["workflow_node_name"]))

    def test_room_identity_and_reconnect_resume_the_interrupted_seat(self):
        self.save(graph())
        sid = str(uuid.uuid4())
        entered, release = threading.Event(), threading.Event()
        seen = []
        def runner(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if actor == "gpt":
                seen.append(native)
                notify("session", sid)
                if len(seen) == 1:
                    raise RuntimeError("原生连接断开")
                if len(seen) == 2:
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("恢复超时")
                return self.result("completed"), sid
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)
        self.service.runner = runner
        self.addCleanup(release.set)
        run = self.start()
        paused = self.done(run, "waiting_human")
        gid = self.api("GET", "/workflow")["workflow_id"]
        self.assertEqual(paused["workflow_id"], gid)
        eid = paused["current_entry_id"]
        action = dict(request_id="reconnect-1", entry_id=eid, action="reconnect")
        path = f'/workflow/runs/{run["id"]}/actions'
        first = self.api("POST", path, action)
        self.assertTrue(entered.wait(3))
        self.assertEqual(self.api("POST", path, action), first)
        self.api("POST", path, dict(action, request_id="reconnect-2"))
        live = self.state(run)
        self.assertEqual((live["workflow_id"], live["current_entry_id"], seen), (gid, eid, [None, sid]))
        release.set()
        self.done(run)
        self.restart()
        self.service.runner = runner
        newer = self.start()
        self.done(newer)
        self.assertEqual(newer["workflow_id"], gid)
        self.assertNotEqual(newer["id"], run["id"])
        self.assertEqual(seen, [None, sid, sid])
        self.assertEqual({r["workflow_id"] for r in self.api("GET", "/workflow/runs")["runs"]}, {gid})
        with self.service.condition:
            count = self.service.db.execute("SELECT count(DISTINCT chat_id) FROM runs WHERE room_id=? AND "
                                            "workflow_entry_id IS NOT NULL AND participant_id='gpt'", (self.rid,)).fetchone()[0]
            bindings = self.service.db.execute("SELECT actor FROM chats WHERE id IN (SELECT chat_id FROM runs WHERE room_id=? "
                                               "AND workflow_entry_id IS NOT NULL AND participant_id='gpt')", (self.rid,)).fetchall()
        self.assertEqual(count, 1)
        self.assertEqual([b[0] for b in bindings], ["gpt"])
        other = self.service.create()["id"]
        self.assertNotEqual(self.service.framework.route("GET", f"/api/chats/{other}/workflow", {})[1]["workflow_id"], gid)

    def test_workflow_keeps_main_session_across_blocks_seats_and_default_account_aliases(self):
        self.use_http()
        self.api("POST", "/participants", {"id": "gpt-review", "agent_id": "gpt"})
        self.save(graph())
        self.done(self.start())
        value = graph()
        value["nodes"][2]["agents"] = ["gpt-review", "gpt"]
        self.api("PATCH", "/participants/gpt-review", {"overrides": {"account_id": "gpt"}})
        self.save(value)
        self.calls.clear()
        self.done(self.start())
        main = self.calls[0][3]
        self.assertIsNotNone(main)
        self.assertEqual(self.calls[1][3], main)
        self.assertIsNone(self.calls[2][3])
        with self.service.condition:
            extra = self.service.db.execute(
                "SELECT native FROM session_routes WHERE binding_id=(SELECT chat_id FROM runs "
                "WHERE room_id=? AND workflow_entry_id IS NOT NULL ORDER BY id DESC LIMIT 1)", (self.rid,)).fetchone()[0]
        self.assertNotEqual(extra, main)
        self.calls.clear()
        self.done(self.start())
        self.assertEqual([call[3] for call in self.calls], [main, main, extra])

    def test_workflow_does_not_resume_a_different_native_account(self):
        self.save(graph())
        self.done(self.start())
        account = self.service.framework.route("POST", "/api/accounts",
                                               {"runner": "gpt", "label": "Isolated"})[1]
        with self.service.tx() as db:
            db.execute("UPDATE auth_accounts SET status='logged_in' WHERE id=?", (account["id"],))
        self.api("PATCH", "/participants/gpt", {"overrides": {"account_id": account["id"]}})
        self.calls.clear()
        self.done(self.start())
        self.assertIsNone(self.calls[0][3])

    def test_existing_groups_keep_their_earliest_workflow_number_after_upgrade(self):
        self.save(graph())
        first = self.start()
        self.done(first)
        self.done(self.start())
        other = self.service.create()["id"]
        with self.service.tx() as db:
            db.execute("DROP TABLE workflow_sessions")
        self.restart()
        self.assertEqual(self.api("GET", "/workflow")["workflow_id"], first["id"])
        other_id = self.service.framework.route("GET", f"/api/chats/{other}/workflow", {})[1]["workflow_id"]
        self.assertNotEqual(first["id"], other_id)
        self.assertEqual({r["workflow_id"] for r in self.api("GET", "/workflow/runs")["runs"]}, {first["id"]})

    def test_public_mention_during_workflow_only_dispatches_the_addressed_seat(self):
        running, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def runner(actor, role, prompt, native, cwd, notify, cancel, **kw):
            self.calls.append((actor, role, prompt))
            if role == "direct":
                return "建议分两次验收，@gemini 可参阅。", native or str(uuid.uuid4())
            if actor == "gpt":
                running.set()
                release.wait(6)
            return self.result("agree", proposal_version=1), native or str(uuid.uuid4())
        self.service.runner = runner
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="talk", module="discussion", agents=["gpt", "gemini"]),
                              dict(id="end", kind="end")],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        run = self.start()
        self.assertTrue(running.wait(3))
        eid = self.state(run)["current_entry_id"]
        data = dict(text="@claude 验收怎么安排？", client_request_id="public-question")
        try:
            posted = self.api("POST", "/messages", data)
            self.assertEqual(self.api("POST", "/messages", data)["seq"], posted["seq"])
            snap = self.wait(lambda s: any(e["event_type"] == "direct" for e in s["events"]))
            reply = next(e for e in snap["events"] if e["event_type"] == "direct")
            self.assertEqual((reply["actor"], reply["refs"], reply["visibility"]), ("claude", [posted["seq"]], "directed"))
            current = self.state(run)
            self.assertEqual((current["status"], current["current_entry_id"], current["entries"][0]["votes"]), ("running", eid, []))
            self.assertEqual([(a, r) for a, r, _ in self.calls if r == "direct"], [("claude", "direct")])
        finally:
            release.set()
        self.done(run)

    def test_public_mention_at_human_gate_preserves_private_history_and_gate(self):
        self.api("PATCH", "/participants/claude", {"display_tag": "前端评审"})
        def runner(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "direct":
                return "私聊内容" if "私聊样本" in prompt else "暂停只是发言", native or str(uuid.uuid4())
            raise RuntimeError("连接中断")
        self.service.runner = runner
        self.send("私聊样本", targets=["claude"], visibility="private")
        self.wait(lambda _: any(e["text"] == "私聊内容" for e in self.api("GET", "/participants/claude/private")["events"]))
        self.save(graph())
        run = self.start()
        gate = self.done(run, "waiting_human")
        before = len(gate["entries"])
        seq = self.send("  @前端评审，怎么看？")["seq"]
        self.wait(lambda s: any(e["event_type"] == "direct" and seq in e["refs"] for e in s["events"]))
        posted = self.api("POST", "/participants/claude/command", dict(text="暂停", client_request_id="to-claude"))
        snap = self.wait(lambda s: any(e["event_type"] == "direct" and posted["seq"] in e["refs"] for e in s["events"]))
        self.assertNotIn("私聊内容", str(snap["events"]))
        other_run = next(r["id"] for r in snap["runs"] if r["role"] == "direct")
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/participants/gpt/stop", dict(run_id=other_run))
        for command in (dict(text="@未知，谁会收到？"), dict(text="@claude @gpt ask")):
            with self.assertRaises(room_app.ApiError):
                self.send(**command)
        sent = self.send("写入时参考这条要求", targets=["gpt"], task="write")["seq"]
        self.assertEqual(len(self.state(run)["entries"]), before)
        self.assertFalse(any(r["source_id"] == sent for r in self.service.snapshot(self.rid)["runs"]))
        state = self.state(run)
        self.assertEqual((state["status"], state["current_entry_id"], len(state["entries"])),
                         ("waiting_human", gate["current_entry_id"], before))
        self.service.runner = self.run_turn
        self.api("POST", "/participants/gpt/retry", {"run_id": gate["entries"][0]["task_id"]})
        self.done(run)
        self.assertIn("写入时参考这条要求", self.calls[0][2])
        self.assertNotIn("写入时参考这条要求", self.calls[-1][2])

    def test_ended_workflow_keeps_number_on_explicit_start(self):
        self.service.runner = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("断开"))
        self.save(graph())
        run = self.start()
        self.done(run, "waiting_human")
        self.act(run, "cancel")
        self.assertEqual(self.state(run)["status"], "cancelled")
        self.service.runner = self.run_turn
        next_run = self.start()
        self.done(next_run)
        self.assertEqual(self.state(run)["workflow_id"], next_run["workflow_id"])
        with self.assertRaises(room_app.ApiError):
            self.act(run, "retry")

    def test_legacy_permission_limits_do_not_block_a_native_workflow(self):
        value = graph()
        value["nodes"][1]["permissions"] = dict(read=["."], write=["@old-alias"], terminal=True)
        value["nodes"][1]["agent_overrides"] = {"gpt":{"permissions":{"write":[]}}}
        value["nodes"][2]["permissions"] = dict(read=[], write=["."], terminal=True)
        self.save(value)
        check = self.api("POST", "/workflow/validate")
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(check["effective"]["write"]["gpt"]["permission_source"], "native")
        self.assertEqual(check["effective"]["review"]["claude"]["access_level"], "native")
        self.done(self.start())
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])
        self.assertFalse(any("最终生效权限" in c[2] for c in self.calls))

    def test_retry_of_an_old_snapshot_uses_native_permissions(self):
        self.save(graph())
        def disconnect(*args, **kwargs):
            raise RuntimeError("原生客户端断开")
        self.service.runner = disconnect
        run = self.start()
        self.done(run, "waiting_human")
        with self.service.tx() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM workflow_runs WHERE id=?", (run["id"],)).fetchone()[0])
            agent = snapshot["agents"]["write"]["gpt"]
            agent.pop("permission_source", None)
            agent.update(permissions=dict(read=["."], write=[], terminal=False), restricted_by=["seat_setting"])
            agent["options"].update(permissions="read_only", tools=["Read"])
            db.execute("UPDATE workflow_runs SET snapshot=? WHERE id=?", (json.dumps(snapshot), run["id"]))
        def retry(actor, role, prompt, native, cwd, notify, cancel, **opts):
            self.assertNotIn("workflow_policy", opts["settings"])
            self.assertNotIn("permission", opts["settings"])
            self.assertNotIn("tool_allowlist", opts["settings"])
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **opts)
        self.api("PATCH", "/participants/gpt/native-permissions", dict(scope="seat", client="codex", mode="workspace-write"))
        def check_mode(actor, *args, **kw):
            self.assertEqual(kw["settings"].get("native_permissions"), {"mode": "workspace-write"} if actor == "gpt" else None)
            return retry(actor, *args, **kw)
        self.service.runner = check_mode
        self.act(run, "retry")
        self.done(run)
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])

    def test_incomplete_draft_cannot_start_but_rework_needs_no_bound(self):
        value = graph()
        value["nodes"][1]["agents"] = []
        value["edges"][-1].pop("max_loops")
        self.save(value)
        check = self.api("POST", "/workflow/validate")
        self.assertFalse(check["valid"])
        self.assertTrue(any(e.get("node_id") == "write" for e in check["errors"]))
        with self.assertRaises(room_app.ApiError):
            self.start()
        self.assertFalse(self.calls)
        value["nodes"][1]["agents"] = ["gpt"]
        self.assertTrue(self.api("POST", "/workflow/validate", {"graph": value})["valid"])

    def test_missing_outcome_corrected_once_then_manual_idempotent(self):
        self.service.runner = lambda *a, **kw: ("未给出结果", str(uuid.uuid4()))
        self.save(graph())
        run = self.start()
        state = self.done(run, "waiting_human")
        self.assertEqual(state["entries"][0]["corrections"], 1)
        action = dict(request_id="choice-1", entry_id=state["current_entry_id"], action="select", outcome="completed")
        first = self.api("POST", f'/workflow/runs/{run["id"]}/actions', action)
        second = self.api("POST", f'/workflow/runs/{run["id"]}/actions', action)
        self.assertEqual(first, second)
        self.done(run, "waiting_human")
        self.assertEqual(len(self.state(run)["entries"]), 2)

    def test_review_rework_unlimited_or_paused_at_explicit_cap(self):
        def reject(actor, role, prompt, native, cwd, notify, cancel, **kw):
            self.calls.append((actor, role, prompt, native))
            outcome = "completed" if role == "single" else "approved" if len(self.calls) == 6 else "changes_requested"
            return "修复边界 bug\n" + self.result(outcome), str(uuid.uuid4())
        self.service.runner = reject
        for limit in (None, 1):
            with self.subTest(limit=limit):
                self.calls.clear()
                value = graph()
                edge = value["edges"][-1]
                edge.update(loop=True, max_loops=limit)
                self.save(value)
                run = self.start()
                if limit:
                    held = self.done(run, "waiting_human")
                    self.assertEqual((len(held["entries"]), held["loop_counts"]["d"]), (4, 1))
                    self.act(run, "resume")
                state = self.done(run)
                self.assertEqual([e["node_id"] for e in state["entries"]], ["write", "review"] * 3)
                self.assertEqual(state["loop_counts"]["d"], 2)
                self.assertIn("修复边界 bug", self.calls[2][2])
                self.assertEqual(state["entries"][-1]["outcome"], "approved")

    def test_default_discussion_requires_same_version_all_agree(self):
        for refinements in (False, True):
            with self.subTest(refinements=refinements):
                value = graph()
                value["nodes"].insert(1, dict(id="talk", module="discussion", agents=["gpt", "claude", "gemini"]))
                value["edges"][0]["target"] = "talk"
                value["edges"].append(dict(id="talk-write", source="talk", outcome="consensus", target="write"))
                self.save(value)
                self.calls.clear()
                def talk(actor, role, prompt, native, cwd, notify, cancel, **kw):
                    self.calls.append((actor, role, prompt, native))
                    if "步骤 talk，" in prompt:
                        version = sum("步骤 talk，" in c[2] and c[0] == "gpt" for c in self.calls)
                        answer = self.result("refine" if version < 3 and refinements and actor == "gemini" else "agree",
                                             proposal_version=version, proposal="修订后的共同方案")
                    else:
                        answer = self.result("completed" if role == "single" else "approved")
                    return answer, str(uuid.uuid4())
                self.service.runner = talk
                run = self.start()
                state = self.done(run)
                self.assertEqual(len([c for c in self.calls if "步骤 talk，" in c[2]]), 9 if refinements else 3)
                self.assertEqual(state["entries"][0]["outcome"], "consensus")

    def test_discussion_waits_for_a_public_acp_vote_after_a_denied_tool(self):
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="talk", module="discussion", agents=["gemini", "gpt"]),
                              dict(id="end", kind="end")],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        for mode, status in (("recover", "completed"), ("deny", "waiting_human")):
            with self.subTest(mode=mode):
                self.calls.clear()
                def discuss(actor, role, prompt, native, cwd, notify, cancel, *, settings):
                    self.calls.append((actor, prompt))
                    if actor == "gpt":
                        return self.result("agree", proposal_version=1), str(uuid.uuid4())
                    with ExitStack() as stack:
                        session = AcpSession(stack, [sys.executable, "-u", "-c", PERMISSION_FIXTURE, "acp-" + mode],
                                             None, role, native, cwd,
                                             lambda k, v: 1 if k == "native_approval" else notify(k, v), cancel, settings, gemini=True)
                        return session.turn(prompt, native, notify)
                self.service.runner = discuss
                state = self.done(self.start(), status)
                entry, = state["entries"]
                self.assertEqual(entry["calls"][0]["status"], "denied")
                if mode == "recover":
                    self.assertEqual([seat for seat, _ in self.calls], ["gemini", "gpt"])
                    self.assertIn("A public conclusion", self.calls[1][1])
                    self.assertEqual([v["agent"] for v in entry["votes"]], ["gemini", "gpt"])
                    self.assertEqual(entry["outcome"], "consensus")
                else:
                    self.assertEqual([seat for seat, _ in self.calls], ["gemini"])
                    self.assertEqual(entry["votes"], [])
                    self.assertIn("用户拒绝", state["error"])

    def test_unlimited_discussion_inherits_module_and_ends_on_consensus(self):
        self.use_http()
        module = self.api("POST", "/api/workflow-modules", dict(name="持续讨论", module=dict(
            mode="round_robin", outputs=["consensus", "round_limit"], max_rounds=None)))
        self.assertIsNone(module["max_rounds"])
        value = dict(nodes=[dict(id="start", kind="start"), dict(id="talk", module=module["id"], agents=["gpt"]),
                            dict(id="end", kind="end")],
                     edges=[dict(id="a", source="start", outcome="next", target="talk"),
                            dict(id="b", source="talk", outcome="consensus", target="end")])
        self.save(value)
        versions = []

        def talk(actor, role, prompt, *args, **kw):
            version = len(versions) + 1
            versions.append(version)
            return self.result("agree" if version == 5 else "refine", proposal_version=version,
                               proposal="下一版方案"), str(uuid.uuid4())

        self.service.runner = talk
        state = self.done(self.start())
        entry, = state["entries"]
        self.assertEqual((entry["outcome"], entry["round_no"], len(versions)), ("consensus", 5, 5))
        value["nodes"][1]["max_rounds"] = 1
        self.save(value)
        versions.clear()
        run = self.start()
        held = self.done(run, "waiting_human")
        self.assertEqual((held["entries"][0]["outcome"], versions), ("round_limit", [1]))
        self.act(run, "resume")
        held = self.done(run, "waiting_human")
        self.assertEqual((held["entries"][0]["round_no"], versions), (2, [1, 2]))
        self.act(run, "cancel")
        versions.clear()
        value["edges"].append(dict(id="limit-end", source="talk", target="end", outcome="round_limit"))
        self.save(value)
        ended = self.done(self.start())
        self.assertEqual((ended["entries"][0]["outcome"], versions), ("round_limit", [1]))

    def test_snapshot_freezes_modules_agents_and_graph_during_human_gate(self):
        value = graph()
        value["nodes"].insert(2, dict(id="gate", module="approval"))
        value["edges"][1]["target"] = "gate"
        value["edges"] += [dict(id="approve", source="gate", outcome="approved", target="review"),
                           dict(id="reject", source="gate", outcome="rejected", target="end")]
        self.save(value)
        old = self.start()
        pending = self.done(old, "waiting_human")
        self.act(old, "reconnect")
        self.assertEqual(self.state(old)["current_entry_id"], pending["current_entry_id"])
        self.assertEqual(self.state(old)["status"], "waiting_human")
        self.assertEqual(len(self.calls), 1)
        with self.service.tx() as db:
            task = db.execute("SELECT * FROM runs WHERE id=?", (pending["entries"][0]["task_id"],)).fetchone()
            self.service.workflows.failed(db, task, "上一节点迟到的断线", "failed")
            self.service.workflows.finish(db, task, self.result("completed"), None)
            self.assertEqual(db.execute("SELECT status FROM runs WHERE id=?", (task["id"],)).fetchone()[0], "succeeded")
        self.assertEqual(self.state(old)["error"], pending["error"])
        value["nodes"][3]["agents"] = ["gpt"]
        self.save(value)
        modules = self.service.framework.route("GET", "/api/workflow-modules", {})[1]["modules"]
        review = next(m for m in modules if m["id"] == "review")
        revision = review.pop("revision")
        review.pop("id")
        review["prompt"] = "新的审查规则"
        self.service.framework.route("PUT", "/api/workflow-modules/review", dict(revision=revision, module=review))
        self.act(old, "select", outcome="approved")
        self.done(old)
        self.assertEqual(self.calls[-1][0], "claude")
        self.assertNotIn("新的审查规则", self.calls[-1][2])
        new = self.start()
        self.done(new, "waiting_human")
        self.act(new, "select", outcome="approved")
        self.done(new)
        self.assertEqual(self.calls[-1][0], "gpt")
        self.assertIn("新的审查规则", self.calls[-1][2])

    def test_finished_tasks_are_retired_before_publishing_next_step(self):
        # Observe the transaction boundary directly instead of racing a worker with a sleep.
        transaction = self.service.tx
        stale = []

        @contextmanager
        def observe():
            with transaction() as db:
                yield db
                stale.extend(row[0] for row in db.execute(
                    "SELECT id FROM runs WHERE room_id=? AND status IN ('succeeded','interrupted','failed')",
                    (self.rid,)) if row[0] in self.service.active)

        with patch.object(self.service, "tx", observe):
            self.save(graph())
            self.done(self.start())
        self.assertFalse(stale)

    def test_stop_waits_for_exit_and_supplement_does_not_start_legacy_flow(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def stalled(actor, role, prompt, native, cwd, notify, cancel, **kw):
            self.calls.append((actor, role, prompt, native))
            entered.set()
            release.wait(4)
            return self.result("completed"), str(uuid.uuid4())
        self.service.runner = stalled
        self.save(graph())
        run = self.start()
        self.assertTrue(entered.wait(3))
        self.send("暂停", mode="note")
        self.assertEqual(self.state(run)["status"], "running")
        supplement = self.send("追加一条兼容要求")["seq"]
        self.assertEqual(len(self.calls), 1)
        restart = dict(request_id="not-queued", restart_from=run["id"], entry_id=run["current_entry_id"])
        with self.assertRaises(room_app.ApiError) as error:
            self.api("POST", "/workflow/runs", restart)
        self.assertEqual(error.exception.code, 409)
        self.act(run, "pause")
        self.assertEqual(self.state(run)["status"], "stopping")
        with self.assertRaises(room_app.ApiError) as error:
            self.api("POST", "/workflow/runs", restart)
        self.assertEqual(error.exception.code, 409)
        with self.assertRaises(room_app.ApiError):
            self.act(run, "select", outcome="completed")
        release.set()
        self.done(run, "waiting_human")
        self.assertEqual(len(self.api("GET", "/workflow/runs")["runs"]), 1)
        self.service.runner = self.run_turn
        self.act(run, "resume")
        self.done(run)
        self.assertEqual([c[1] for c in self.calls], ["single", "single", "review"])
        self.assertIn("追加一条兼容要求", self.calls[-1][2])
        receipts = [e for e in self.service.snapshot(self.rid)["events"] if e["event_type"] == "supplement_delivered"]
        self.assertTrue(any(supplement in e["refs"] for e in receipts))

    def test_write_review_use_native_policy_and_tool_receipts(self):
        value = graph()
        value["nodes"][2]["agents"] = ["gpt"]
        self.save(value)
        def execute(actor, role, prompt, native, cwd, notify, cancel, **kw):
            self.assertTrue(kw["settings"]["workflow_step"])
            self.assertNotIn("workflow_policy", kw["settings"])
            receipt = dict(call_id="native-call", name="Write", paths=["note"], operation="write")
            notify("workflow_tool", dict(receipt, status="started"))
            (cwd / "note").write_text(role, encoding="utf8")
            notify("workflow_tool", dict(receipt, status="completed"))
            notify("workflow_tool", dict(receipt, status="started"))  # A replay cannot overwrite the terminal receipt.
            return self.result("completed" if role == "single" else "approved"), str(uuid.uuid4())
        self.service.runner = execute
        run = self.start()
        state = self.done(run, "waiting_human")
        self.assertIn("版本已变化", state["error"])
        self.assertEqual((self.service.workspace(self.rid) / "note").read_text("utf8"), "review")
        self.assertTrue(all(e["calls"][0]["status"] == "completed" for e in state["entries"]))
        self.act(run, "resume")
        self.done(run)  # The same contents are now stable throughout the second review.

    def test_missing_tool_receipt_is_checked_by_the_agent_in_its_original_dispatch(self):
        self.save(graph())
        write_turns = []
        def verify(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "review":
                return self.result("approved"), native
            delivered = cwd / "deliverable.txt"
            write_turns.append(prompt)
            if len(write_turns) == 1:
                notify("workflow_tool", dict(call_id="write-no-end", name="Write", operation="write",
                                             paths=["deliverable.txt"], status="started"))
                delivered.write_text("finished", encoding="utf8")
            else:
                self.assertIn("先核对", prompt)
                self.assertIn("write-no-end", prompt)
                self.assertEqual(delivered.read_text(encoding="utf8"), "finished")
            return self.result("completed"), native or str(uuid.uuid4())
        self.service.runner = verify
        state = self.done(self.start())
        self.assertEqual(len(write_turns), 2)
        write, review = state["entries"]
        self.assertEqual((write["outcome"], review["outcome"]), ("completed", "approved"))
        self.assertEqual([(c["call_id"], c["status"], c["task_id"]) for c in write["calls"]],
                         [("write-no-end", "started", write["task_id"])])

    def test_restart_after_committed_write_only_starts_review(self):
        self.save(graph())
        enqueue = self.service.workflows.enqueue
        def stop_at_review(db, entry_id):
            enqueue(db, entry_id)
            if self.service.workflows.context(db, entry_id)[3]["id"] == "review":
                self.service.stop.set()
        with patch.object(self.service.workflows, "enqueue", side_effect=stop_at_review):
            run = self.start()
            self.wait(lambda _: len(self.state(run)["entries"]) == 2)
            self.restart()
        self.done(run)
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])

    def test_second_write_uncertain_call_cannot_reuse_first_entry_receipt(self):
        self.save(graph())
        write_count = 0
        def interrupted(actor, role, prompt, native, cwd, notify, cancel, **kw):
            nonlocal write_count
            if role == "single":
                write_count += 1
                notify("workflow_tool", dict(call_id="same-native-id", name="Write", operation="write", paths=["src/file"], status="started"))
                if write_count == 2:
                    raise RuntimeError("simulated interruption before receipt")
                notify("workflow_tool", dict(call_id="same-native-id", name="Write", operation="write", paths=["src/file"], status="completed"))
                return self.result("completed"), str(uuid.uuid4())
            return self.result("approved" if write_count >= 3 else "changes_requested"), str(uuid.uuid4())
        self.service.runner = interrupted
        run = self.start()
        state = self.done(run, "waiting_human")
        entry = state["entries"][-1]
        with self.service.tx() as db:
            db.execute("UPDATE runs SET status='running' WHERE id=?", (entry["task_id"],))
            db.execute("UPDATE workflow_runs SET status='running' WHERE id=?", (run["id"],))
        self.restart()
        state = self.state(run)
        self.assertEqual(state["status"], "waiting_human")
        self.assertEqual(state["entries"][-1]["id"], entry["id"])
        self.assertEqual(state["entries"][-1]["calls"][0]["status"], "started")
        prompts = []
        def resumed(*args, **kw):
            prompts.append(args[2])
            return interrupted(*args, **kw)
        self.service.runner = resumed
        action = dict(request_id="continue-crashed-write", entry_id=entry["id"], action="resume")
        path = f'/workflow/runs/{run["id"]}/actions'
        accepted = self.api("POST", path, action)
        self.assertEqual(self.api("POST", path, action), accepted)
        latest = self.done(run)
        self.assertEqual(write_count, 3)
        self.assertIn("same-native-id", prompts[0])
        self.assertIn("先核对", prompts[0])
        self.assertEqual(latest["entries"][2]["calls"][0]["status"], "started")

    def test_restart_recovers_exact_native_receipt_and_final_without_rewriting(self):
        value = graph()
        value["nodes"][1]["agents"] = ["claude"]
        value["nodes"][2]["agents"] = ["gpt"]
        self.save(value)
        sid = str(uuid.uuid4())
        def crash(actor, role, prompt, native, cwd, notify, cancel, **kw):
            notify("session", sid)
            notify("workflow_tool", dict(call_id="native-exact", name="Write", paths=["src/file"], operation="write", status="started"))
            raise RuntimeError("receipt not yet received by workbench")
        self.service.runner = crash
        run = self.start()
        entry = self.done(run, "waiting_human")["entries"][0]
        home = self.root / "native-fixture"
        history = home / "projects" / "fixture" / (sid + ".jsonl")
        history.parent.mkdir(parents=True)
        work = str(self.service.workspace(self.rid))
        history.write_text("\n".join(json.dumps(record) for record in [
            dict(cwd=work, sessionId=sid, type="user", message=dict(role="user", content=[])),
            dict(type="user", message=dict(role="user", content=[dict(type="tool_result", tool_use_id="native-exact", content="done")])),
            dict(type="result", subtype="success", result=self.result("completed")),
        ]), "utf8")
        with self.service.tx() as db:
            bind = db.execute("SELECT chat_id FROM runs WHERE id=?", (entry["task_id"],)).fetchone()[0]
            db.execute("INSERT INTO native_mirrors VALUES(?,?,?,?,?,?,?)", (bind, "fixture", "claude", str(home), sid, work, "fixture"))
            db.execute("UPDATE runs SET status='running' WHERE id=?", (entry["task_id"],))
            db.execute("UPDATE workflow_runs SET status='running' WHERE id=?", (run["id"],))
        self.restart()
        state = self.done(run)
        self.assertEqual(state["entries"][0]["calls"][0]["status"], "completed")
        self.assertTrue(state["entries"][0]["calls"][0]["reconciled"])
        self.assertEqual([c[1] for c in self.calls], ["review"])

    def test_free_review_step_and_antigravity_accept_archived_permission_settings(self):
        with self.service.condition:
            pid = self.service.find(self.service.db, self.rid)["project_id"]
        self.service.framework.route("PUT", f"/api/projects/{pid}/workflow-policy",
            dict(permissions=dict(read=["."], write=["src"], terminal=True), aliases={"@frontend":"src"}))
        value = graph()
        value["nodes"][1].pop("permissions")
        value["nodes"][1]["permissions"] = dict(read=["."], write=["@frontend"], terminal=True)
        value["nodes"][2].pop("module")
        value["nodes"][2].update(mode="review_panel", outputs=["approved", "changes_requested"], task="自由步骤审查")
        self.save(value)
        check = self.api("POST", "/workflow/validate")
        self.assertTrue(check["valid"], check)
        self.assertEqual(check["effective"]["write"]["gpt"]["access_level"], "native")
        self.done(self.start())
        value["nodes"][1]["agents"] = ["gemini"]
        self.save(value)
        self.service.workbench.gemini_mode = "account"
        check = self.api("POST", "/workflow/validate")
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(check["effective"]["write"]["gemini"]["adapter"], "antigravity")

    def test_invalid_inputs_conflicting_revision_and_duplicate_start(self):
        value = graph()
        value["edges"][0]["source"] = {"bad":"type"}
        self.save(value)
        self.assertFalse(self.api("POST", "/workflow/validate")["valid"])
        value = graph()
        value["nodes"][1]["permissions"]["write"] = ["../outside"]
        self.save(value)
        self.assertTrue(self.api("POST", "/workflow/validate")["valid"])
        value = graph()
        value["nodes"][1] = dict(id="write", module="approval")
        value["edges"][1]["outcome"] = "approved"
        value["edges"].append(dict(id="no", source="write", outcome="rejected", target="end"))
        current = self.save(value)
        with self.assertRaises(room_app.ApiError):
            self.api("PUT", "/workflow", dict(revision=current["revision"] - 1, graph=value))
        first = self.api("POST", "/workflow/runs", dict(request_id="same-click"))
        second = self.api("POST", "/workflow/runs", dict(request_id="same-click"))
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(second["entries"]), 1)

    def test_explicit_plan_messages_are_frozen_and_private_refs_rejected(self):
        first = self.send("方案正文版本一", mode="note")["seq"]
        self.save(graph())
        run = self.api("POST", "/workflow/runs", dict(request_id="with-plan", refs=[first], input="本轮只实施方案"))
        self.done(run)
        self.assertIn("方案正文版本一", self.calls[0][2])
        self.assertIn("本轮只实施方案", self.calls[1][2])
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "/workflow/runs", dict(request_id="with-plan", refs=[first], input="更换任务"))
        with self.service.tx() as db:
            db.execute("UPDATE events SET visibility='private' WHERE id=?", (first,))
        value = graph()
        value["nodes"][1]["message_refs"] = [first]
        self.save(value)
        check = self.api("POST", "/workflow/validate")
        self.assertFalse(check["valid"])
        self.assertIn("公开材料", check["errors"][0]["message"])

    def test_completed_flow_continues_at_last_executed_node_with_deliverables(self):
        self.use_http()
        self.save(graph())
        run = self.start()
        previous = self.done(run)
        # A later draft edit must not change the continuation of this execution.
        changed = graph()
        changed["nodes"][2]["task"] = "DRAFT-ONLY"
        self.save(changed)
        note = self.send("公开背景", mode="note")["seq"]
        data = dict(text="继续", refs=[note], client_request_id="followup")
        msg = self.api("POST", "/messages", data)
        state = self.done(run)
        self.assertEqual(self.api("POST", "/messages", data)["seq"], msg["seq"])
        self.assertEqual([e["node_id"] for e in state["entries"]], ["write", "review", "review"])
        self.assertEqual(state["workflow_id"], previous["workflow_id"])
        self.assertEqual(state["entries"][:2], previous["entries"])
        self.assertEqual([(actor, role) for actor, role, *_ in self.calls],
                         [("gpt", "single"), ("claude", "review"), ("claude", "review")])
        self.assertNotIn("DRAFT-ONLY", self.calls[2][2])
        for entry in previous["entries"]:
            self.assertIn(entry["event_id"], [i["event_id"] for i in state["entries"][2]["inputs"]])
        self.assertIn("公开背景", self.calls[2][2])
        self.assertIn("继续", self.calls[2][2])

    def test_explicit_restart_reuses_locked_graph_from_the_beginning(self):
        self.use_http()
        self.save(graph())
        ref = self.send("原始公开方案", mode="note")["seq"]

        def fail_review(actor, role, *args, **kwargs):
            if role == "review":
                raise ValueError("审查中断")
            return self.run_turn(actor, role, *args, **kwargs)

        self.service.runner = fail_review
        old = self.api("POST", "/workflow/runs", dict(request_id="initial", input="原始任务", refs=[ref]))
        paused = self.done(old, "waiting_human")
        saved = self.service.workspace(self.rid) / "已验收.txt"
        saved.write_text("保留实现", encoding="utf8")
        self.send("后续要求保留")
        changed = graph()
        changed["nodes"][1]["agents"] = ["gemini"]
        self.save(changed)
        self.service.runner = self.run_turn
        body = dict(request_id="from-pause", restart_from=old["id"], entry_id=paused["current_entry_id"])
        with self.assertRaises(HTTPError) as stale:
            self.api("POST", "/workflow/runs", dict(body, entry_id=paused["entries"][0]["id"]))
        self.assertEqual(stale.exception.code, 409)
        current = self.done(self.api("POST", "/workflow/runs", body))
        self.assertEqual(self.state(old)["status"], "cancelled")
        self.assertEqual(self.state(old)["entries"][0], paused["entries"][0])
        self.assertNotEqual(old["id"], current["id"])
        self.assertEqual(self.api("POST", "/workflow/runs", body)["id"], current["id"])
        with self.assertRaises(HTTPError) as stale:
            self.api("POST", "/workflow/runs", dict(body, request_id="old-button"))
        self.assertEqual(stale.exception.code, 409)
        self.assertEqual(current["workflow_id"], old["workflow_id"])
        self.assertEqual((current["input"], current["graph"]), (old["input"], old["graph"]))
        self.assertEqual([e["node_id"] for e in current["entries"]], ["write", "review"])
        self.assertEqual(self.calls[-2][0], "gpt")
        for expected in ("原始任务", "原始公开方案", "后续要求保留"):
            self.assertIn(expected, self.calls[-2][2])
        latest = self.done(self.api("POST", "/workflow/runs", dict(request_id="from-end",
                           restart_from=current["id"], entry_id=current["current_entry_id"])))
        self.assertEqual(latest["entries"][0]["node_id"], "write")
        self.assertEqual(latest["revision"], old["revision"])
        self.assertEqual(len(self.api("GET", "/workflow/runs")["runs"]), 3)
        self.assertEqual(saved.read_text(encoding="utf8"), "保留实现")

    def test_restart_validation_and_empty_workflow(self):
        value = dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end")],
                     edges=[dict(id="a", source="start", outcome="next", target="end")])
        self.save(value)
        run = self.done(self.start())
        body = dict(request_id="again", restart_from=run["id"], entry_id=None)
        for invalid in (dict(restart_from=True), dict(restart_from=-1), dict(entry_id=False), dict(input="换任务")):
            with self.subTest(invalid=invalid), self.assertRaises(room_app.ApiError) as error:
                self.api("POST", "/workflow/runs", dict(body, **invalid))
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(room_app.ApiError) as error:
            self.api("POST", "/workflow/runs", dict(request_id="again", restart_from=run["id"]))
        self.assertEqual(error.exception.code, 400)
        self.assertEqual(self.api("POST", "/workflow/runs", body)["status"], "completed")
        self.assertEqual(self.calls, [])

    def test_workflow_file_references_follow_run_and_node_inputs(self):
        from tests.test_workbench_media import PNG
        self.use_http()
        files, messages = [], []
        for name in ("plan.png", "node.png", "unrelated.png"):
            item = self.api("POST", "/attachments?name=" + name, PNG, content_type="image/png")
            files.append(item["id"])
            messages.append(self.send(name, mode="note", attachment_ids=[item["id"]])["seq"])
        value = graph()
        value["nodes"][1]["message_refs"] = messages[:2]
        self.save(value)
        run = self.api("POST", "/workflow/runs", dict(request_id="files", refs=messages[:1]))
        self.done(run)
        writer, reviewer = self.calls[0][2], self.calls[1][2]
        self.assertIn(files[0], writer)
        self.assertIn(files[1], writer)
        self.assertNotIn(files[2], writer)
        self.assertIn(files[0], reviewer)
        self.assertNotIn(files[1], reviewer)
        self.assertNotIn("iVBORw0KGgo", writer)
        deliveries = self.service.snapshot(self.rid)["attachment_deliveries"]
        self.assertEqual({(d["participant_id"], d["attachment_id"], d["event_id"], d["status"]) for d in deliveries},
                         {("gpt", files[0], messages[0], "referenced"),
                          ("gpt", files[1], messages[1], "referenced"),
                          ("claude", files[0], messages[0], "referenced")})
        self.assertEqual(len(deliveries), 3)

    def test_workflow_file_references_respect_seat_access_at_dispatch(self):
        from tests.test_workbench_media import PNG
        self.use_http()
        item = self.api("POST", "/attachments?name=restricted.png", PNG, content_type="image/png")
        seq = self.send("引用此图", mode="note", attachment_ids=[item["id"]])["seq"]
        project = self.service.snapshot(self.rid)["room"]["project_id"]
        lib = "/api/projects/" + project + "/file-library"
        self.api("PATCH", lib + "/access", {"mode":"selected", "seats":[]})
        value = graph()
        value["nodes"][1]["message_refs"] = [seq]
        self.save(value)
        self.done(self.api("POST", "/workflow/runs", dict(request_id="restricted-files", refs=[])))
        self.assertNotIn(item["id"], self.calls[0][2])
        deliveries = self.service.snapshot(self.rid)["attachment_deliveries"]
        self.assertEqual([(d["participant_id"], d["attachment_id"], d["status"]) for d in deliveries],
                         [("gpt", item["id"], "restricted")])

    def test_retry_without_review_members_returns_conflict_and_keeps_pause(self):
        self.use_http()
        value = graph()
        value["nodes"][2]["agents"] = ["gpt"]
        value["nodes"][2]["exclude_previous_writer"] = True
        self.save(value)
        run = self.start()
        state = self.done(run, "waiting_human")
        self.assertEqual(state["entries"][-1]["members"], [])
        with self.assertRaises(HTTPError) as error:
            self.act(run, "retry")
        self.assertEqual(error.exception.code, 409)
        self.assertIn("席位", error.exception.read().decode("utf-8"))
        after = self.state(run)
        self.assertEqual(after["status"], "waiting_human")
        self.assertEqual(after["current_entry_id"], state["current_entry_id"])
        self.assertEqual(len(self.calls), 1)
        self.act(run, "select", outcome="approved", note="人工完成审查")
        self.assertEqual(self.state(run)["status"], "completed")


if __name__ == "__main__":
    unittest.main()
