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
    def test_coding_convention_only_defaults_on_implementation_and_never_writes_itself(self):
        work = self.service.workspace(self.rid) / "AGENTS.md"
        before = work.read_bytes() if work.exists() else None
        self.save(graph())
        self.done(self.start())
        writer, reviewer = [c[2] for c in self.calls]
        self.assertIn("编码前思考", writer)
        template = Path(__file__).resolve().parents[1] / "docx" / "AGENTS.md"
        self.assertIn("# 项目协作约定", writer)
        self.assertIn(template.read_text(encoding="utf-8").strip(), writer)
        self.assertNotIn("编码前思考", reviewer)
        self.assertEqual(work.read_bytes() if work.exists() else None, before)

    def test_existing_project_rules_override_default_on_the_canvas(self):
        path = self.service.workspace(self.rid) / "AGENTS.md"
        path.write_text("# 约定\n使用本项目的测试命令。", encoding="utf8")
        self.save(graph())
        self.done(self.start())
        for _, _, prompt, *_ in self.calls:
            self.assertIn("使用本项目的测试命令", prompt)
            self.assertNotIn("编码前思考", prompt)

    def test_empty_convention_opts_out_of_coding_defaults(self):
        (self.service.workspace(self.rid) / "AGENTS.md").write_text("", encoding="utf8")
        self.save(graph())
        self.done(self.start())
        self.assertNotIn("编码前思考", self.calls[0][2])

    def test_same_native_changes_block_without_repeating_unchanged_roles(self):
        self.use_http()
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "stable-global-card"})
        value = graph()
        value["nodes"][1]["agent_overrides"] = {"gpt": {"role_card": "only-for-write"}}
        value["nodes"][2].update(agents=["gpt"], route_agent="gpt", task="verify-only")
        self.save(value)
        self.done(self.start())
        writer, reviewer = [c[2] for c in self.calls]
        for prompt in (writer, reviewer):
            self.assertEqual(prompt.count("条件未变可复用本轮已通过的全量测试结果"), 1)
            self.assertIn("按需查阅代码", prompt)
            self.assertIn("审查须亲自核对，不能用他人回执代替。指定验收和复测必须执行", prompt)
        self.assertIn("stable-global-card", writer)
        self.assertIn("only-for-write", writer)
        self.assertIn("交接产物或改动位置、验证结果和遗留问题", writer)
        self.assertNotIn("stable-global-card", reviewer)
        self.assertNotIn("only-for-write", reviewer)
        self.assertIn("阶段角色卡已结束", reviewer)
        self.assertIn("verify-only", reviewer)
        self.assertIn("区分阻塞缺陷与可选建议", reviewer)
        self.assertIn("下一步要做什么、如何验收", reviewer)
        self.assertIn("changes_requested", reviewer)
        self.assertIn("completion", reviewer)

    def test_discussion_continuation_delivers_only_unseen_peer_messages(self):
        self.save(dict(nodes=[dict(id="start", kind="start"),
                              dict(id="talk", module="discussion", agents=["gemini","gpt","claude"], task="initial brief"),
                              dict(id="end", kind="end")],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        def discuss(actor, role, prompt, native, *args, **kw):
            number = len(self.calls) + 1
            self.calls.append(prompt)
            vote = dict(outcome="agree")
            if number == 2:
                vote.update(outcome="refine", proposal="revised version", proposal_version=3)
            return f"statement-{number}\n[[WORKFLOW_RESULT {json.dumps(vote)}]]", native or str(uuid.uuid4())
        self.service.runner = discuss
        entry, = self.done(self.start())["entries"]
        self.assertEqual((entry["proposal_version"], entry["corrections"]), (2, 0))
        self.assertEqual([vote["proposal_version"] for vote in entry["votes"]], [2, 2, 2])
        self.assertEqual(len(self.calls), 6)
        for i, (prompt, expected) in enumerate(zip(self.calls, [[], [1], [1,2], [2,3], [3,4], [4,5]])):
            self.assertNotIn("proposal_version", prompt)
            self.assertEqual([n for n in range(1,7) if f"statement-{n}" in prompt], expected)
            self.assertEqual(prompt.count("initial brief"), int(i < 3))
            self.assertEqual(prompt.count("本块讨论席位 @gemini、@gpt、@claude"), int(i < 3))
            self.assertEqual(prompt.count("只补充新证据或修订"), int(i < 3))
            if i >= 3:
                self.assertIn("无实质分歧用 agree", prompt)
            self.assertNotIn("条件未变可复用本轮已通过的全量测试结果", prompt)
            self.assertLessEqual(prompt.count("[[WORKFLOW_RESULT "), 1)
        self.assertNotIn("revised version", self.calls[4])
        self.assertIn("revised version", self.calls[2])
        self.assertIn("revised version", self.calls[3])

    def test_discussion_seats_share_a_card_without_global_roles_or_graph_changes(self):
        self.use_http()
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "建构者全局指引"})
        self.api("PATCH", "/api/agents/gemini", {"role_prompt": "审视者全局指引"})
        self.api("POST", "/participants", {"id": "pi-2", "agent_id": "claude", "role_in_chat": "核对边界"})
        seats = ["gemini", "gpt", "pi-2"]
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                              dict(id="talk", module="discussion", agents=seats, task="只讨论验收条件")],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        draft = self.api("GET", "/workflow")
        def discuss(actor, role, prompt, native, *args, **kw):
            self.calls.append(prompt)
            return self.result("agree"), native or str(uuid.uuid4())
        self.service.runner = discuss
        state = self.done(self.start())
        self.assertEqual(state["entries"][0]["members"], seats)
        self.assertEqual(self.api("GET", "/workflow")["graph"], draft["graph"])
        self.assertFalse(state["nodes"]["talk"].get("agent_overrides"))
        with self.service.tx() as db:
            cards = [json.loads(r[0])["stage_role_card"] for r in db.execute(
                "SELECT effective_params FROM runs WHERE workflow_entry_id=? ORDER BY id", (state["entries"][0]["id"],))]
        self.assertEqual(len(set(cards)), 1)
        self.assertIn("本块讨论席位 @gemini、@gpt、@pi-2", cards[0])
        self.assertIn("验收条件", cards[0])
        self.assertIn("反例", cards[0])
        for seat, prompt in zip(seats, self.calls):
            self.assertIn(f"本块 @{seat} 的阶段角色卡", prompt)
            self.assertEqual(prompt.count(cards[0]), 1)
        self.assertIn("审视者全局指引", self.calls[0])
        self.assertIn("建构者全局指引", self.calls[1])
        self.assertNotIn("全局指引", self.calls[2])
        self.assertIn("核对边界", self.calls[2])

    def test_clearing_a_live_role_restores_the_block_default_on_the_same_session(self):
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                              dict(id="talk", module="discussion", agents=["gpt"],
                                   agent_overrides={"gpt": {"role_card": "核对附件样例"}})],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        def discuss(actor, role, prompt, native, *args, **kw):
            self.calls.append((prompt, native))
            if len(self.calls) == 1:
                return self.result("refine", proposal="约定空文件处理方式"), str(uuid.uuid4())
            if len(self.calls) == 2:
                raise RuntimeError("暂停修改本席角色卡")
            return self.result("agree"), native
        self.service.runner = discuss
        run = self.start()
        self.done(run, "waiting_human")
        self.api("PUT", f"/workflow/runs/{run['id']}/role-card", dict(node_id="talk", seat_id="gpt", role_card=""))
        self.act(run, "resume")
        self.done(run)
        initial, paused, resumed = self.calls
        self.assertTrue(paused[1])
        self.assertEqual(paused[1], resumed[1])
        self.assertIn("核对附件样例", initial[0])
        self.assertNotIn("本块只有你一个讨论席位", initial[0])
        self.assertNotIn("核对附件样例", resumed[0])
        self.assertIn("本块只有你一个讨论席位", resumed[0])

    def test_stale_discussion_dispatch_cannot_vote_for_a_newer_round(self):
        self.save(dict(nodes=[dict(id="start", kind="start"), dict(id="end", kind="end"),
                              dict(id="talk", module="discussion", agents=["gpt"])],
                       edges=[dict(id="a", source="start", outcome="next", target="talk"),
                              dict(id="b", source="talk", outcome="consensus", target="end")]))
        def delayed(actor, role, prompt, *args, **kw):
            self.calls.append(prompt)
            if len(self.calls) == 1:
                with self.service.tx() as db:
                    db.execute("UPDATE workflow_entries SET proposal_version=2,round_no=2 WHERE node_id='talk'")
            return self.result("agree", proposal_version=2), str(uuid.uuid4())
        self.service.runner = delayed
        run = self.start()
        self.wait(lambda _: self.state(run)["status"] != "running")
        held = self.state(run)
        self.assertEqual(held["status"], "waiting_human")
        self.assertEqual(held["entries"][0]["votes"], [])
        self.assertEqual(len(self.calls), 1)
        self.act(run, "resume")
        entry, = self.done(run)["entries"]
        self.assertEqual(entry["votes"][0]["proposal_version"], 2)

    def test_final_revision_reaches_new_writer_without_replaying_to_an_existing_seat(self):
        value = graph()
        value["nodes"].append(dict(id="talk", module="discussion", agents=["gemini", "gpt"]))
        value["edges"][0]["target"] = "talk"
        value["edges"].append(dict(id="forward", source="talk", outcome="consensus", target="write"))
        value["nodes"][1]["agents"] = ["claude"]
        value["nodes"][2].update(agents=["gemini"], route_agent="gemini", inputs=["talk", "write"])
        self.save(value)
        def run(actor, role, prompt, native, *args, **kw):
            if "步骤 talk，" not in prompt:
                return self.run_turn(actor, role, prompt, native, *args, **kw)
            number = len(self.calls)
            self.calls.append((actor, role, prompt))
            vote = dict(outcome="agree", proposal_version=2)
            if number < 2:
                vote.update(outcome="refine", proposal_version=1, proposal="retain feature ABC")
            return f"comment-{number}\n[[WORKFLOW_RESULT {json.dumps(vote)}]]", native or str(uuid.uuid4())
        self.service.runner = run
        state = self.done(self.start())
        self.assertEqual(state["entries"][0]["proposal"], "retain feature ABC")
        writer, reviewer = [call[2] for call in self.calls[-2:]]
        self.assertEqual(writer.count("retain feature ABC"), 1)
        self.assertNotIn("retain feature ABC", reviewer)
        self.assertNotIn("comment-2", reviewer)
        self.assertEqual(reviewer.count("comment-3"), 1)

    def test_old_explicit_input_skips_self_even_after_an_intervening_step(self):
        value = graph()
        value["nodes"].extend([dict(id="bridge", module="write_frontend", agents=["claude"]),
                               dict(id="check", module="write_frontend", agents=["gpt"])])
        value["edges"][1]["target"] = "bridge"
        value["edges"].append(dict(id="via", source="bridge", outcome="completed", target="check"))
        value["edges"].append(dict(id="next", source="check", outcome="completed", target="review"))
        value["nodes"][2].update(agents=["gpt"], route_agent="gpt", inputs=["write", "check"])
        self.save(value)
        self.done(self.start())
        self.assertNotIn("本轮证据", self.calls[-1][2])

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
            self.assertEqual(prompt.count("peer-note-3"), 1)
            self.assertNotIn("peer-note-1", prompt)
            self.assertNotIn("original brief", prompt)
            self.assertNotIn("上次审查执行结果", prompt)
        self.assertIn("additional acceptance criterion", self.calls[4])
        self.assertIn("verify edge cases", self.calls[4])
        self.assertNotIn("本块讨论席位", self.calls[4])
        self.assertNotIn("本块讨论席位", self.calls[5])
        for text in ("peer-note-1", "peer-note-3", "original brief", "additional acceptance criterion", "current draft"):
            self.assertEqual(self.calls[5].count(text), 1, text)

    def test_role_cards_follow_the_next_dispatch_and_the_specific_seat(self):
        self.use_http()
        self.api("PATCH", "/api/agents/gpt", {"role_prompt": "global-v1"})
        self.api("POST", "/participants", {"id": "qa", "agent_id": "gpt"})
        value = graph()
        value["nodes"][1]["agent_overrides"] = {"gpt": {"role_card": "writer-card"}}
        value["nodes"][2].update(agents=["gpt", "qa"], route_agent="qa", agent_overrides={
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
        outcome = "completed" if "本次只交回执" in prompt else "approved"
        return self.result(outcome), native or str(uuid.uuid4())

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

    def test_sequential_writers_share_files_and_resume_at_failed_seat(self):
        value = graph()
        seats = ["gemini", "gpt", "claude"]
        value["nodes"][1].update(module="parallel_implement", mode="single", agents=seats,
                                 agent_overrides={"gpt": {"task": "核对第二段"}})
        self.save(value)
        self.assertTrue(self.api("POST", "/workflow/validate", {})["valid"])

        def relay(actor, role, prompt, native, cwd, *args, **kw):
            path = cwd / "relay.txt"
            prior = path.read_text("utf8") if path.exists() else ""
            self.calls.append((actor, role, prompt, prior))
            if len(self.calls) == 2:
                raise RuntimeError("模拟第二席中断")
            if role == "review":
                return self.result("approved"), native or str(uuid.uuid4())
            path.write_text(prior + actor, "utf8")
            return actor + "交付\n" + self.result("completed", handoff=actor + "交接"), native or str(uuid.uuid4())

        self.service.runner = relay
        run = self.start()
        paused = self.done(run, "waiting_human")["entries"][0]
        self.assertEqual([c[0] for c in self.calls], seats[:2])
        self.assertFalse(paused.get("base_commit"))
        self.assertEqual(paused["cursor"], 1)
        self.act(run, "resume")
        self.done(run)
        self.assertEqual([c[:2] for c in self.calls], [(s, "single") for s in ["gemini", "gpt", "gpt", "claude"]]
                         + [("claude", "review")])
        self.assertEqual([c[3] for c in self.calls], ["", "gemini", "gemini", "geminigpt", "geminigptclaude"])
        self.assertNotIn("在自己的 Git 工作树", self.calls[0][2])
        for prompt in [c[2] for c in self.calls[1:3]]:
            self.assertIn("核对第二段", prompt)
            self.assertIn("gemini交付", prompt)
        last = self.calls[3][2]
        self.assertIn("顺序接力", last)
        self.assertLess(last.index("gemini交接"), last.index("gpt交接"))
        self.assertEqual(last.count("[[WORKFLOW_RESULT "), 1)

    def test_sequential_branch_reviewer_only_runs_after_all_receipts(self):
        value = graph()
        value["nodes"][1].update(agents=["gemini", "gpt"], outputs=["completed", "more"], pause_outputs=["more"])

        def relay(actor, role, prompt, native, *args, **kw):
            self.calls.append((actor, role, prompt))
            outcome = "approved" if actor == "claude" else "completed"
            return actor + "本席成果\n" + self.result(outcome), native or str(uuid.uuid4())

        self.service.runner = relay
        self.save(value)
        self.done(self.start())
        self.assertEqual([c[:2] for c in self.calls], [("gemini", "single"), ("gpt", "single"),
                                                      ("gemini", "review"), ("claude", "review")])
        for seat in ("gemini", "gpt"):
            self.assertIn(seat + "本席成果", self.calls[2][2])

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

    def test_busy_codex_is_visible_and_resume_preserves_the_other_vote(self):
        self.use_http()
        sid = str(uuid.uuid4())
        error = f"Codex thread/resume 失败：thread {sid} already has an active writer"
        def run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw):
            self.calls.append((actor, native))
            if len(self.calls) == 1:
                return self.result("completed"), sid
            if len(self.calls) == 3:
                raise RuntimeError(error)
            return self.result("agree", proposal_version=1), native or str(uuid.uuid4())
        self.service.runner = run_turn
        value = graph()
        value["nodes"][2] = dict(id="talk", module="discussion", name="返工讨论", agents=["gemini", "gpt"])
        value["edges"][1]["target"] = "talk"
        value["edges"][2:] = [dict(id="c", source="talk", outcome="consensus", target="end")]
        self.save(value)
        run = self.start()
        held = self.done(run, "waiting_human")
        entry = held["entries"][-1]
        self.assertEqual((entry["round_no"], entry["cursor"], len(entry["votes"])), (1, 1, 1))
        self.assertIn("active writer", held["error"])
        reason = held["wait_reason"]
        self.assertEqual((reason["code"], reason["severity"], reason["label"]),
                         ("codex_busy", "error", "Codex 会话被占用"))
        self.assertEqual((reason["seat"], reason["node_name"], reason["task_id"]), ("gpt", "返工讨论", entry["task_id"]))
        self.assertIn("未发送", reason["message"])
        self.assertIn("继续", reason["action"])
        self.assertIn(error, reason["detail"])
        view = self.api("GET", "/view")
        self.assertEqual(view["stage_actions"]["wait_reason"], reason)
        self.assertEqual(self.api("GET", "/workflow/runs")["runs"][0]["wait_reason"], reason)
        chat = self.api("GET", "/api/sidebar")["chats"][0]
        self.assertEqual(chat["attention"], reason["label"])
        self.assertNotIn(sid, json.dumps(chat))
        self.act(run, "resume")
        self.assertFalse(self.done(run).get("wait_reason"))
        self.assertFalse(self.api("GET", "/view")["stage_actions"].get("wait_reason"))
        self.assertFalse(self.api("GET", "/api/sidebar")["chats"][0]["attention"])
        self.assertEqual(self.calls, [("gpt", None), ("gemini", None), ("gpt", sid), ("gpt", sid)])

    def test_local_access_failure_before_invocation_can_resume_the_same_step(self):
        from unittest.mock import patch
        self.use_http()
        self.save(graph())
        with patch.object(self.service, "file_state", side_effect=PermissionError(13, "Permission denied")):
            held = self.done(self.start(), "waiting_human")
        self.assertFalse(self.calls)
        self.assertEqual(held["wait_reason"]["code"], "local_access")
        self.assertEqual(self.api("GET", "/api/sidebar")["chats"][0]["attention"], "本地访问受限")
        self.act(held, "resume")
        self.done(held)
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])

    def test_authorized_contact_and_workflow_writers_never_overlap(self):
        editing, release, writing = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.use_http()
        self.save(graph())
        project = self.service.snapshot(self.rid)["room"]["project_id"]
        other = self.api("POST", f"/api/projects/{project}/chats", dict(title="同项目另一个群"))["id"]
        base = "/api/chats/" + other
        self.api("POST", base + "/coordination", dict(action="liaison_edit", seat="gpt", enabled=True))
        def runner(actor, role, prompt, native, cwd, *args, **kwargs):
            if role == "direct":
                if "本轮允许你直接修改代码" in prompt:
                    editing.set()
                    release.wait(5)
                    (cwd / "label.py").write_text("title = 'new'", encoding="utf8")
                return "已处理", native or str(uuid.uuid4())
            if role == "single":
                writing.set()
            return self.run_turn(actor, role, prompt, native, cwd, *args, **kwargs)
        self.service.runner = runner
        self.api("POST", base + "/messages", dict(text="改个标题", task="liaison", client_request_id=uuid.uuid4().hex))
        self.assertTrue(editing.wait(3))
        flow = self.start()
        self.assertFalse(writing.wait(0.15))
        release.set()
        self.assertTrue(writing.wait(3))
        self.done(flow)
        changes = [e for e in self.service.snapshot(other)["events"] if e["event_type"] == "liaison_reply"]
        self.assertEqual(changes[-1]["file_change_count"], 1)

    def test_failed_workflow_distinguishes_rejection_from_busy_resume(self):
        self.save(graph())
        for raw, code in (("Codex turn/start 失败：thread 123 already has an active writer", "busy"),
                          ("成员运行超时", "timeout"), ("服务 429", "limited"), ("quota exhausted", "quota"),
                          ("HTTP 401", "auth"), ("permission denied", "refused"), ("HTTP 503", "network"),
                          ("fault, api_key=do-not-display", "execution_failed")):
            with self.subTest(raw=raw):
                def fail(*args, **kw):
                    raise RuntimeError(raw)
                self.service.runner = fail
                held = self.done(self.start(), "waiting_human")
                reason = held["wait_reason"]
                self.assertEqual((reason["code"], reason["severity"]), (code, "error"))
                self.assertNotIn("未发送", reason["message"])
                self.assertNotIn("do-not-display", str(reason))
                self.act(held, "cancel")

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
        value["nodes"][2].update(agents=["gpt-review", "gpt"], route_agent="gpt")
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

    def test_queued_contact_resumes_writer_thread_without_becoming_a_workflow_result(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        writer_native = str(uuid.uuid4())
        def runner(actor, role, prompt, native, *args, **kw):
            self.calls.append((actor, role, prompt, native))
            if role == "single":
                started.set()
                release.wait(5)
                return self.result("completed"), writer_native
            if role == "direct":
                return "只是进度答复", native or str(uuid.uuid4())
            return self.result("approved"), native or str(uuid.uuid4())
        self.service.runner = runner
        self.save(graph())
        flow = self.start()
        self.assertTrue(started.wait(3))
        self.api("POST", "/coordination", dict(action="liaison", seat="gpt"))
        self.send("做到哪里了", task="liaison")
        self.assertEqual(self.state(flow)["status"], "running")
        release.set()
        self.done(flow)
        snap = self.wait(lambda s: any(e["event_type"] == "liaison_reply" for e in s["events"]))
        self.assertEqual(len({r["chat_id"] for r in snap["runs"] if r["actor"] == "gpt"}), 1)
        self.assertEqual([c[3] for c in self.calls if c[1] == "direct"], [writer_native])
        review = next(c[2] for c in self.calls if c[1] == "review")
        self.assertNotIn("做到哪里了", review)
        self.assertNotIn("只是进度答复", review)
        self.send("继续", task="liaison")
        self.wait(lambda s: sum(e["event_type"] == "liaison_reply" for e in s["events"]) == 2)
        self.assertEqual(self.state(flow)["status"], "completed")
        self.assertEqual(self.calls[-1][3], writer_native)
        self.assertEqual(sum(c[1] == "single" for c in self.calls), 1)
        self.assertNotIn("做到哪里了", self.calls[-1][2])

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
        self.assertEqual(state["wait_reason"]["code"], "invalid_result")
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
                    self.assertEqual(held["wait_reason"]["code"], "loop_limit")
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
        self.assertEqual(held["wait_reason"]["code"], "round_limit")
        self.assertIn("第 1 轮", held["wait_reason"]["message"])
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
        value["nodes"][3].update(agents=["gpt"], route_agent="gpt")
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
        self.assertIsNone(self.state(run)["wait_reason"])
        with self.assertRaises(room_app.ApiError) as error:
            self.api("POST", "/workflow/runs", restart)
        self.assertEqual(error.exception.code, 409)
        with self.assertRaises(room_app.ApiError):
            self.act(run, "select", outcome="completed")
        release.set()
        self.assertEqual(self.done(run, "waiting_human")["wait_reason"]["code"], "user_pause")
        self.assertEqual(len(self.api("GET", "/workflow/runs")["runs"]), 1)
        self.service.runner = self.run_turn
        self.act(run, "resume")
        self.done(run)
        self.assertEqual([c[1] for c in self.calls], ["single", "single", "review"])
        self.assertIn("追加一条兼容要求", self.calls[-1][2])
        receipts = [e for e in self.service.snapshot(self.rid)["events"] if e["event_type"] == "supplement_delivered"]
        self.assertTrue(any(supplement in e["refs"] for e in receipts))

    def test_paused_supplement_resumes_the_same_task_only_when_requested(self):
        self.use_http()
        started = threading.Event()

        def pause_first(actor, role, prompt, native, cwd, notify, cancel, **kw):
            started.set()
            cancel.wait(4)
            raise InterruptedError("取消")

        self.service.runner = pause_first
        self.save(graph())
        flow = self.start()
        self.assertTrue(started.wait(3))
        self.act(flow, "pause")
        entry = self.done(flow, "waiting_human")["entries"][0]
        state = self.api("GET", "/stage-actions")
        self.assertEqual(state.get("resume_task_id"), entry["task_id"])
        body = b"private bytes".ljust(8128, b".")
        attachment = self.api("POST", "/attachments?name=tasks.md", body, content_type="text/markdown")
        old = self.api("POST", "/attachments?name=outdated.md", b"old", content_type="text/markdown")
        seq = self.send("继续查看旧清单", attachment_ids=[old["id"]])["seq"]
        self.assertEqual(self.state(flow)["status"], "waiting_human")
        for key, code in [(True, 400), (entry["task_id"] + 1, 409)]:
            with self.assertRaises(HTTPError) as rejected:
                self.send("旧的停点", resume_task_id=key)
            with rejected.exception as response:
                self.assertEqual(response.code, code)
        self.assertEqual([m["id"] for m in self.api("GET", "/stage-actions")["pending_supplements"]], [seq])
        parts, initial = [], []

        def read_then_finish(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "single":
                if "本次工具回执\n" not in prompt:
                    initial.append(prompt)
                else:
                    parts.append(json.loads(prompt.rsplit("本次工具回执\n", 1)[1].splitlines()[0]))
                if not parts or not parts[-1]["eof"]:
                    offset = parts[-1]["next_offset"] if parts else 0
                    return f"[[READ_LIBRARY {attachment['id']} {offset} 3072]]", "fixture"
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)

        self.service.runner = read_then_finish
        request = dict(text="从这里开始", attachment_ids=[attachment["id"]],
                       resume_task_id=entry["task_id"], client_request_id="resume-and-send")
        sent = self.api("POST", "/messages", request)
        self.assertTrue(sent.get("resumed"))
        self.done(flow)
        self.assertEqual(self.api("POST", "/messages", request)["seq"], sent["seq"])
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])
        self.assertEqual([p["next_offset"] for p in parts], [3072, 6144, 8128])
        self.assertEqual("".join(p["data"] for p in parts).encode(), body)
        prompt, = initial
        self.assertNotIn("旧的停点", prompt)
        for call in [prompt, self.calls[-1][2]]:
            self.assertNotIn("继续查看旧清单", call)
            self.assertNotIn(old["id"], call)
        self.assertIn("从这里开始", prompt)
        self.assertIn(attachment["id"], prompt)
        self.assertIn(f'"event_id": {sent["seq"]}', prompt)
        self.assertNotIn("private bytes", prompt)
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_retry_only_latest_public_supplement_across_seats_and_retries(self):
        self.use_http()
        self.save(graph())
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def failed(actor, role, prompt, *args, **kw):
            entered.set()
            release.wait(5)
            raise RuntimeError("模拟中断")

        self.service.runner = failed
        flow = self.start()
        self.assertTrue(entered.wait(3))
        files, notes = [], []
        for i in range(4):
            f = self.api("POST", "/attachments?name=list.md", b"list", content_type="text/markdown")
            files.append(f["id"])
            notes.append(self.send(f"清单第{i}版", attachment_ids=[f["id"]])["seq"])
        release.set()
        self.done(flow, "waiting_human")
        # A pre-upgrade room may already be paused with a backlog, before
        # the first resume has a chance to stamp the old records.
        with self.service.tx() as db:
            db.execute("UPDATE events SET superseded_by=NULL WHERE room_id=?", (self.rid,))
        pending = self.api("GET", "/stage-actions")["pending_supplements"]
        self.assertEqual([s["id"] for s in pending], notes[-1:])
        self.act(flow, "resume")
        self.done(flow, "waiting_human")
        stage = self.api("GET", "/stage-actions")
        self.assertEqual([s["id"] for s in stage["pending_supplements"]], notes[-1:])
        self.assertEqual([s["id"] for s in stage["supplement_deliveries"] if s.get("superseded")], notes[:-1])
        self.service.runner = self.run_turn
        self.act(flow, "retry")
        self.done(flow)
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])
        for _, _, prompt, _ in self.calls:
            self.assertIn("清单第3版", prompt)
            self.assertIn(files[-1], prompt)
            for i in range(3):
                self.assertNotIn(f"清单第{i}版", prompt)
                self.assertNotIn(files[i], prompt)
        snap = self.service.snapshot(self.rid)
        self.assertTrue(set(notes) <= {e["id"] for e in snap["events"]})
        self.assertEqual([r["supplement_ids"] for r in snap["runs"][1:]], [notes[-1:]] * 3)
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_old_retry_with_repeated_uploads_does_not_repeat_the_batch_on_restart(self):
        self.use_http()
        self.save(graph())

        def disconnected(*args, **kw):
            raise RuntimeError("断开")

        self.service.runner = disconnected
        flow = self.start()
        self.done(flow, "waiting_human")
        notes, files = [], []
        for data in (b"distinct", b"same", b"same", b"same", b"same"):
            fid = self.api("POST", "/attachments?name=list.md", data, content_type="text/markdown")["id"]
            files.append(fid)
            notes.append(self.send("按这份清单执行", attachment_ids=[fid])["seq"])
        self.service.runner = self.run_turn
        self.act(flow, "resume")
        end = self.done(flow)
        # Reproduce a pre-upgrade retry. The old runner sent the entire backlog
        # together and recorded a successful reply for every file ID.
        with self.service.tx() as db:
            db.execute("UPDATE events SET superseded_by=NULL WHERE room_id=?", (self.rid,))
            db.execute("UPDATE runs SET supplement_ids=? WHERE room_id=? AND retry_of IS NOT NULL",
                       (json.dumps(notes), self.rid))
        self.calls.clear()
        restarted = self.api("POST", "/workflow/runs", dict(request_id="restart", restart_from=flow["id"],
                                                            entry_id=end["current_entry_id"]))
        self.done(restarted)
        for _, _, prompt, _ in self.calls:
            self.assertIn(files[0], prompt)
            self.assertIn(files[-1], prompt)
            self.assertEqual(prompt.count("按这份清单执行"), 2)
            self.assertFalse(any(f in prompt for f in files[1:-1]))
        previous = self.service.snapshot(self.rid)["runs"][1]
        self.assertEqual(previous["supplement_ids"], notes)

    def test_legacy_resume_is_an_exact_public_command(self):
        def disconnected(*args, **kw):
            raise RuntimeError("连接中断")

        self.service.runner = disconnected
        self.save(graph())
        flow = self.start()
        self.done(flow, "waiting_human")
        self.service.runner = self.run_turn
        self.send("过期补充")
        latest = self.send("继续修改")["seq"]
        self.assertEqual(self.state(flow)["status"], "waiting_human")
        self.send("  继续\n")
        self.done(flow)
        self.assertIn("继续修改", self.calls[0][2])
        self.assertNotIn("过期补充", self.calls[0][2])
        self.assertEqual(self.service.snapshot(self.rid)["runs"][1]["supplement_ids"], [latest])
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])

    def test_startup_supplement_rechecks_library_access_at_insertion(self):
        self.use_http()
        attachment = self.api("POST", "/attachments?name=tasks.md", b"private bytes", content_type="text/markdown")
        lib = "/api/projects/" + self.service.snapshot(self.rid)["room"]["project_id"] + "/file-library"
        started, ready = threading.Event(), threading.Event()
        self.addCleanup(ready.set)
        inserts = []

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "single":
                started.set()
                ready.wait(5)
                with notify.steering() as window:
                    inserts.append(window.take())
                    if inserts[-1]:
                        window.settle("accepted")
                    inserts.append(window.take())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)

        self.service.runner = worker
        self.save(graph())
        flow = self.start()
        self.assertTrue(started.wait(3))
        self.send("已追加说明", attachment_ids=[attachment["id"]])
        self.api("PATCH", lib + "/access", {"mode": "selected", "seats": []})
        ready.set()
        self.done(flow)
        self.assertIn("已追加说明", inserts[0] or "")
        self.assertIn("无权读取", inserts[0])
        self.assertNotIn(attachment["id"], inserts[0])
        self.assertNotIn("tasks.md", inserts[0])
        self.assertIsNone(inserts[1])
        self.assertEqual(self.service.snapshot(self.rid)["attachment_deliveries"][0]["status"], "restricted")

    def test_live_workflow_supplement_includes_only_authorized_file_reference(self):
        self.use_http()
        attachment = self.api("POST", "/attachments?name=tasks.md", b"private bytes", content_type="text/markdown")
        opened, take, accepted, release = (threading.Event() for _ in range(4))
        self.addCleanup(release.set)
        self.addCleanup(take.set)
        inserts = []

        def worker(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if role == "single":
                with notify.steering() as window:
                    opened.set()
                    take.wait(5)
                    inserts.append(window.take())
                    if inserts[-1]:
                        window.settle("accepted")
                    inserts.append(window.take())
                    accepted.set()
                    release.wait(5)
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)

        self.service.runner = worker
        self.save(graph())
        flow = self.start()
        self.assertTrue(opened.wait(3))
        request = dict(text="补充任务", attachment_ids=[attachment["id"]], client_request_id="live-insert")
        seq = self.api("POST", "/messages", request)["seq"]
        self.assertEqual(self.api("POST", "/messages", request)["seq"], seq)
        self.assertTrue(self.api("GET", "/stage-actions")["pending_supplements"])
        take.set()
        self.assertTrue(accepted.wait(3))
        self.assertIn(f"[user][#{seq}] 补充任务", inserts[0] or "")
        self.assertIn(attachment["id"], inserts[0])
        self.assertNotIn("private bytes", inserts[0])
        self.assertNotIn("对接人", inserts[0])
        self.assertIsNone(inserts[1])
        stage = self.api("GET", "/stage-actions")
        self.assertEqual(stage["pending_supplements"], [])
        self.assertEqual(stage["supplement_deliveries"][0]["recipients"][0]["status"], "included")
        self.assertEqual(self.service.snapshot(self.rid)["attachment_deliveries"][0]["status"], "referenced")
        release.set()
        self.done(flow)
        self.assertEqual([c[1] for c in self.calls], ["single", "review"])
        self.assertFalse(self.api("GET", "/stage-actions")["pending_supplements"])

    def test_write_review_use_native_policy_and_tool_receipts(self):
        value = graph()
        value["nodes"][2].update(agents=["gpt"], route_agent="gpt")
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

    def test_review_peers_get_the_verdict_without_a_dump_of_completed_tools(self):
        value = graph()
        value["nodes"][2].update(agents=["gemini", "claude"], route_agent="claude")
        self.save(value)
        def runner(actor, role, prompt, native, cwd, notify, cancel, **kw):
            if actor == "gemini":
                notify("workflow_tool", dict(call_id="peer-read-001", name="read_file", paths=["src/test.txt"],
                                             operation="read", status="completed"))
                return "reviewer's finding\n回归通过\n" + self.result("completed"), native or str(uuid.uuid4())
            return self.run_turn(actor, role, prompt, native, cwd, notify, cancel, **kw)
        self.service.runner = runner
        state = self.done(self.start())
        self.assertEqual(state["entries"][-1]["calls"][0]["call_id"], "peer-read-001")
        self.assertIn("reviewer's finding", self.calls[-1][2])
        self.assertIn("回归通过", self.calls[-1][2])
        self.assertNotIn("peer-read-001", self.calls[-1][2])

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
        value["nodes"][2].update(agents=["gpt"], route_agent="gpt")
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

    def test_resume_legacy_empty_review_keeps_the_completed_write_and_inputs(self):
        self.use_http()
        value = graph()
        value["nodes"][2].update(agents=["gpt"], route_agent="gemini", exclude_previous_writer=True)
        self.save(value)
        workflow = self.service.workflows
        original = workflow.entry_members

        def old_filter(*args):
            if args[-1]["mode"] == "review_panel":
                return [], "排除写入者后没有可用审查席位，执行席位 @gpt 均参与了上次实现"
            return original(*args)

        with patch.object(workflow, "entry_members", old_filter):
            run = self.start()
            self.done(run, "waiting_human")
        # Reopen the saved pause with the upgraded planner.
        state = self.state(run)
        self.assertEqual(state["entries"][-1]["members"], [])
        self.assertEqual(state["wait_reason"]["code"], "no_reviewer")
        self.assertIn("继续", state["wait_reason"]["action"])
        self.assertEqual(state["entries"][-1]["resume_members"], ["gpt"])
        self.assertEqual(state["entries"][-1]["reviewer"], "gemini")
        self.assertEqual(len(self.calls), 1)
        self.act(run, "resume")
        after = self.done(run)
        self.assertEqual(after["entries"][0], state["entries"][0])
        self.assertEqual(after["entries"][-1]["id"], state["current_entry_id"])
        self.assertEqual(after["entries"][-1]["inputs"], state["entries"][-1]["inputs"])
        self.assertEqual([r[:2] for r in self.calls], [("gpt", "single"), ("gpt", "review"), ("gemini", "review")])

    def test_unrelated_empty_review_still_requires_a_valid_seat(self):
        self.use_http()
        self.save(graph())
        with patch.object(self.service.workflows, "entry_members", side_effect=[(["gpt"], None), ([], "缺少席位")]):
            run = self.start()
            state = self.done(run, "waiting_human")
        with self.assertRaises(HTTPError) as error:
            self.act(run, "retry")
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.state(run)["current_entry_id"], state["current_entry_id"])
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
