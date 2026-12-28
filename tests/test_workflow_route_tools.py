"""Isolated stdio routing with disposable native clients and room data."""

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from backend.agents import drivers, local_agents, workflow_tools
from backend import workflow_presets, workflow_routes
from tests.test_framework import FrameworkFixture
from tests.test_workflows import graph, review_details


def options(mode="single", **overrides):
    return dict(workflow_step=True, workflow_route_mode=mode, workflow_routes=[
        dict(edge_id="back", outcome="changes_requested", label="修接口", target="api", target_name="后端",
             condition="缺失字段", terminal=False),
        dict(edge_id="end", outcome="approved", label="交付", target="done", target_name="完成",
             condition="已通过", terminal=True),
    ]) | overrides


def exchange(server, *calls):
    messages = [dict(jsonrpc="2.0", id=i, method=method, params=params) for i, (method, params) in enumerate(calls)]
    proc = subprocess.run([server["command"], *server["args"]], check=True, capture_output=True,
                          input="".join(json.dumps(m) + "\n" for m in messages), text=True, timeout=10)
    return [json.loads(line)["result"] for line in proc.stdout.splitlines()]


def select(**args):
    return "tools/call", dict(name="workflow_select_route", arguments=args)


def unpack(reply):
    return json.loads(reply["content"][0]["text"])


class RouteToolTests(unittest.TestCase):
    def test_staged_review_exposes_each_wire_and_only_end_accepts_completion(self):
        fields, edges = workflow_presets.staged_review()
        node = dict(id="review", mode="review_panel", **fields)
        snapshot = dict(graph=dict(edges=edges), nodes={"end": dict(mode="end")})
        routes = workflow_routes.routes(snapshot, node)
        for wire, outcome in (("next_stage", "stage_passed"), ("next_implement", "stage_passed"),
                              ("needs_human", "needs_human")):
            cfg = {}
            with self.subTest(wire=wire), workflow_tools.grant(options("review_panel", workflow_routes=routes), cfg) as finish:
                available, invalid, ok = exchange(
                    cfg["workflow_server"], ("tools/call", dict(name="workflow_list_routes")),
                    select(edge_id=wire, reason="premature", completion=review_details()),
                    select(edge_id=wire, reason="reviewed", handoff="next steps"))
                self.assertEqual({r["edge_id"] for r in unpack(available)["routes"]},
                                 {"next_stage", "next_implement", "rework", "clarify", "needs_human", "pass"})
                self.assertTrue(invalid["isError"])
                self.assertFalse(ok["isError"])
                vote = json.loads(finish("完成检查").split("[[WORKFLOW_RESULT ")[1][:-2])
                self.assertEqual((vote["edge_id"], vote["outcome"]), (wire, outcome))
                self.assertNotIn("completion", vote)

    def test_only_current_routes_once_and_expire_at_exit(self):
        cfg = {}
        opts = options()
        with workflow_tools.grant(opts, cfg) as finish:
            server = cfg["workflow_server"]
            methods, available, invalid, ok, duplicate, conflict = exchange(
                server, ("tools/list", {}), ("tools/call", dict(name="workflow_list_routes")),
                select(edge_id="unknown", reason="wrong block"), select(edge_id="back", reason="字段缺失", handoff="补上字段"),
                select(edge_id="back", reason="字段缺失", handoff="补上字段"), select(edge_id="end", reason="其他"))
            self.assertEqual([tool["name"] for tool in methods["tools"]], ["workflow_list_routes", "workflow_select_route"])
            self.assertEqual(unpack(available)["routes"], opts["workflow_routes"])
            self.assertTrue(invalid["isError"])
            self.assertFalse(ok["isError"])
            self.assertTrue(duplicate["isError"])
            self.assertTrue(conflict["isError"])
            self.assertTrue(exchange(server, select(edge_id="end", reason="other process"))[0]["isError"])
            output = finish("已核对")
            self.assertEqual(json.loads(output.split("[[WORKFLOW_RESULT ")[1][:-2]),
                             dict(outcome="changes_requested", edge_id="back", reason="字段缺失", handoff="补上字段"))
            self.assertEqual(finish('已核对\n[[WORKFLOW_RESULT {"edge_id":"back"}]]'), output)
            for text in ("", "[[ASK_USER]]", '[[WORKFLOW_RESULT {"edge_id":"end"}]]', output + "\n" + output,
                         '冲突\n[[WORKFLOW_RESULT {"edge_id":"end","edge_id":"back"}]]'):
                with self.assertRaises(ValueError):
                    finish(text)
        self.assertEqual(cfg, {})
        expired, = exchange(server, select(edge_id="back", reason="expired"))
        self.assertTrue(expired["isError"])
        self.assertIn("本次派发已结束", expired["content"][0]["text"])
        with workflow_tools.grant(opts, cfg) as finish:
            self.assertIsNone(finish("原始文字"))

    def test_invalid_choices_do_not_reserve_terminal_vote(self):
        cfg = {}
        with workflow_tools.grant(options("review_panel"), cfg) as finish:
            base = dict(edge_id="end", reason="核对", completion=review_details())
            invalid = [{"edge_id": ["back", "end"]}, {"edge_id": "end", "outcome": "other"}, {"proposal_version": 1},
                       {"reason": " "}, {"reason": "a" * 1001}, {"handoff": "a" * 4001},
                       {"completion": None}, {"completion": dict(review_details(), evidence=[])}]
            *bad, ok = exchange(cfg["workflow_server"], select(edge_id="end", reason="缺报告"),
                                *(select(**(base | patch)) for patch in invalid), select(**base))
            self.assertTrue(all(response["isError"] for response in bad))
            self.assertFalse(ok["isError"])
            self.assertIn('"completion"', finish("已通过"))

    def test_direct_tool_arguments_must_identify_one_edge_and_a_reason(self):
        context = dict(mode="single", routes=options()["workflow_routes"][:1])
        for edge in (None, "", " ", [], ["back"], {}, False, 1, "end"):
            with self.subTest(edge=edge), self.assertRaises(ValueError):
                workflow_tools.choice(context, dict(edge_id=edge, reason="需要修订"))
        for args in ({}, {"reason": "忘记选线"}, {"edge_id": "back"}, {"edge_id": "back", "reason": None}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                workflow_tools.choice(context, args)

    def test_discussion_version_is_internal_even_for_legacy_clients(self):
        cfg = {}
        opts = options("round_robin", workflow_proposal_version=2,
                       workflow_routes=[dict(edge_id="go", outcome="consensus"),
                                        dict(edge_id="timeout", outcome="round_limit"),
                                        dict(edge_id=None, outcome="pause")])
        for extra in ({}, {"proposal_version": 1}):
            with self.subTest(extra=extra), workflow_tools.grant(opts, cfg) as finish:
                methods, available, invalid, accepted = exchange(
                    cfg["workflow_server"], ("tools/list", {}), ("tools/call", dict(name="workflow_list_routes")),
                    select(edge_id="timeout", reason="不应手选"),
                    select(edge_id="go", reason="同意", **extra))
                self.assertTrue(invalid["isError"])
                self.assertFalse(accepted["isError"])
                self.assertNotIn("proposal_version", json.dumps(methods))
                self.assertNotIn("proposal_version", unpack(available))
                self.assertEqual([r["edge_id"] for r in unpack(available)["routes"]], ["go"])
                output = finish("已核对")
                self.assertEqual(json.loads(output.split("[[WORKFLOW_RESULT ")[1][:-2]),
                                 dict(edge_id="go", reason="同意", outcome="agree"))
                self.assertEqual(finish('已核对\n[[WORKFLOW_RESULT {"edge_id":"go","proposal_version":3}]]'), output)
                with self.assertRaises(ValueError):
                    finish('已核对\n[[WORKFLOW_RESULT {"edge_id":"timeout","proposal_version":3}]]')

    def test_no_tools_on_plain_dispatch_or_unsupported_runner(self):
        for opts, cfg in ((options(workflow_step=False), {}), (options(), None), (options(workflow_routes=[]), {})):
            with workflow_tools.grant(opts, cfg) as finish:
                self.assertIsNone(finish)
                self.assertFalse(cfg)

    def test_native_clients_receive_scoped_server_alongside_skill_reader(self):
        fixture = r"""
import json, sys
sid = sys.argv[1]
def emit(**m): print(json.dumps(m), flush=True)
def check(servers):
    assert set(servers) == {"workbenchskills","workbenchworkflow"}
    server = servers["workbenchworkflow"]
    assert server["args"][-1] == sys.argv[2]
for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg.get("method"), msg.get("params", {})
    if method == "initialize":
        emit(id=msg["id"], result={})
    elif method == "thread/resume":
        servers = params["config"]["mcp_servers"]
        check(servers)
        assert servers["workbenchworkflow"]["enabled_tools"] == ["workflow_list_routes","workflow_select_route"]
        assert servers["workbenchskills"]["enabled_tools"] == ["browse_skill"]
        emit(id=msg["id"], result={"thread":{"id":sid}})
    elif method == "session/load":
        check({s["name"]:s for s in params["mcpServers"]})
        emit(id=msg["id"], result={})
    elif msg.get("type") == "user":
        check(json.loads(sys.argv[sys.argv.index("--mcp-config")+1])["mcpServers"])
        emit(type="result",subtype="success",session_id=sid,result="ok")
    elif method == "session/prompt":
        emit(method="session/update",params={"sessionId":sid,"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"ok"}}})
        emit(id=msg["id"],result={"stopReason":"end_turn"})
    elif method == "turn/start":
        emit(id=msg["id"],result={"turn":{"id":"t"}})
        emit(method="item/completed", params={"threadId":sid,"turnId":"t","item":{"type":"agentMessage","text":"ok"}})
        emit(method="turn/completed", params={"threadId":sid,"turn":{"id":"t","status":"completed"}})
"""
        sid = str(uuid.uuid4())
        cwd = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for kind in ("gpt", "claude", "gemini", "account", "acp"):
            settings = dict(skill_read_dirs=[str(cwd)], workflow_step=True)
            if kind == "account":
                settings.update(connection_mode="account", model="fixture")
            with self.subTest(kind=kind), workflow_tools.grant(options(), settings):
                command = [sys.executable, "-u", "-c", fixture, sid, settings["workflow_server"]["args"][-1]]
                with (patch.object(drivers, "_launcher", return_value=command.copy()),
                      patch.object(drivers.antigravity, "launcher", return_value=command.copy()),
                      patch.object(drivers.antigravity, "ensure_project", return_value="fixture"),
                      patch.object(drivers, "gemini_auth_method", return_value="fixture")):
                    cancel = threading.Event()
                    timer = threading.Timer(10, cancel.set)
                    timer.start()
                    try:
                        if kind == "acp":
                            response = local_agents.call(dict(kind="acp", command=command), "go", sid, cwd,
                                                         settings, lambda *_: None, cancel)
                        else:
                            response = drivers.run_agent("gemini" if kind == "account" else kind, "review", "go",
                                                         sid, cwd, lambda *_: None, cancel, settings=settings)
                    finally:
                        timer.cancel()
                    self.assertEqual(response, ("ok", sid))


class RouteDispatchTests(FrameworkFixture, unittest.TestCase):
    def test_default_reviewer_alone_has_scoped_mcp_grant(self):
        value = graph()
        value["nodes"][2]["agents"] = ["gemini", "claude"]
        def respond(actor, role, prompt, native, cwd, callback, cancel, **options):
            server = options["settings"].get("workflow_server")
            self.calls.append((actor, bool(server)))
            if actor != "gemini":
                return '已核对\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', native or str(uuid.uuid4())
            result, = exchange(server, select(edge_id="c", reason="全量通过", completion=review_details()))
            self.assertFalse(result["isError"])
            return "已做最终确认", native or str(uuid.uuid4())
        self.service.runner = respond
        self.api("PUT", "/workflow", dict(graph=value, revision=0))
        run = self.api("POST", "/workflow/runs", dict(request_id="only-reviewer"))
        path = f'/workflow/runs/{run["id"]}'
        self.wait(lambda _: self.api("GET", path)["status"] in ("completed", "waiting_human"))
        final = self.api("GET", path)
        self.assertEqual(self.calls, [("gpt", False), ("claude", False), ("gemini", True)])
        self.assertEqual(final["status"], "completed", final["error"])
        self.assertEqual(final["entries"][-1]["route_actor"], "gemini")

    def run_turn(self, actor, role, prompt, native, cwd, callback, cancel, **options):
        server = options["settings"]["workflow_server"]
        self.calls.append(server)
        route = dict(edge_id="b", reason="页面已完成") if actor == "gpt" else dict(
            edge_id="c", reason="核对通过", completion=review_details())
        result, = exchange(server, select(**route))
        if result["isError"]:
            raise ValueError(result["content"][0]["text"])
        if self.interrupt:
            raise RuntimeError("模拟连接中断")
        return "派发已结束", native or str(uuid.uuid4())

    def drive(self, interrupted, status, value=None):
        self.interrupt = interrupted
        value = value or graph()
        # Legacy clients explicitly requesting a route grant on a single wire.
        for step in value["nodes"]:
            if step.get("module") in ("implement", "write_frontend"):
                step["route_policy"] = "auto"
        self.api("PUT", "/workflow", dict(graph=value, revision=0))
        run = self.api("POST", "/workflow/runs", dict(request_id=uuid.uuid4().hex))
        path = f'/workflow/runs/{run["id"]}'
        self.wait(lambda _: self.api("GET", path)["status"] == status)
        return self.api("GET", path)

    def test_success_only_advances_on_public_turn_completion(self):
        run = self.drive(False, "completed")
        self.assertEqual([r["node_id"] for r in run["entries"]], ["write", "review"])
        self.assertEqual(run["completion"]["basis"], "panel")
        self.assertEqual(len(self.calls), 2)

    def test_discussion_mcp_vote_gets_its_version_from_the_dispatch(self):
        value = graph()
        value["nodes"][1] = dict(id="write", module="discussion", agents=["gpt"], route_policy="auto")
        value["edges"][1]["outcome"] = "consensus"
        run = self.drive(False, "completed", value)
        vote, = run["entries"][0]["votes"]
        self.assertEqual((vote["outcome"], vote["proposal_version"]), ("agree", 1))
        self.assertNotIn("proposal_version", vote["text"])

    def test_interruption_does_not_advance_even_after_select(self):
        run = self.drive(True, "waiting_human")
        self.assertEqual(len(run["entries"]), 1)
        self.assertIsNone(run["entries"][0]["outcome"])
        self.assertIn("模拟连接中断", run["error"])
        self.assertEqual(len(self.calls), 1)

    def test_check_pending_native_tool_keeps_selection_and_does_not_repeat_handoff(self):
        turns = []

        def respond(actor, role, prompt, native, cwd, callback, cancel, **options):
            turns.append(prompt)
            if actor == "gpt":
                receipt = dict(name="read", call_id="read-1", paths=[], operation="read")
                if native is None:
                    callback("workflow_tool", dict(receipt, status="started"))
                else:
                    callback("workflow_tool", dict(receipt, status="completed"))
                    return "补充核对完成", native
            return self.run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)

        self.service.runner = respond
        run = self.drive(False, "completed")
        self.assertEqual([e["edge_id"] for e in run["entries"]], ["b", "c"])
        self.assertEqual((len(turns), len(self.calls)), (3, 2))
        self.assertIn("无需重复选线", turns[1])
        self.assertIn("补充核对完成", turns[2])

    def test_codex_resumes_same_thread_with_new_route_grant_after_correction(self):
        fixture = r"""
import json, subprocess, sys
from pathlib import Path
sid, state = sys.argv[1], Path(sys.argv[2])
def emit(**m): print(json.dumps(m), flush=True)
def invoke(server, name, **args):
    request = dict(id=1, method="tools/call", params=dict(name=name, arguments=args))
    p = subprocess.run([server["command"], *server["args"]], input=json.dumps(request)+"\n",
                       capture_output=True, text=True, check=True, timeout=5)
    return json.loads(p.stdout)["result"]
turn = 0
for line in sys.stdin:
    msg = json.loads(line)
    method, params = msg.get("method"), msg.get("params", {})
    if method == "initialize":
        emit(id=msg["id"], result={})
    elif method in ("thread/start","thread/resume"):
        server = params["config"]["mcp_servers"]["workbenchworkflow"]
        if state.exists():
            assert method == "thread/resume" and params["threadId"] == sid
            old = json.loads(state.read_text())
            assert server != old and invoke(old, "workflow_list_routes")["isError"]
            assert invoke(server, "workflow_select_route", edge_id="b", reason="old")["isError"]
            expected = "c"
        else:
            assert method == "thread/start"
            expected = "b"
            state.write_text(json.dumps(server))
        emit(id=msg["id"], result={"thread":{"id":sid}})
    elif method == "turn/start":
        turn += 1
        assert params["threadId"] == sid and turn <= 2
        available = invoke(server,"workflow_list_routes")
        assert [r["edge_id"] for r in json.loads(available["content"][0]["text"])["routes"]] == [expected]
        if expected == "b" and turn == 1:
            text = "missing result"
        else:
            assert turn == (2 if expected == "b" else 1)
            assert not invoke(server, "workflow_select_route", edge_id=expected, reason="ready")["isError"]
            text = "public receipt"
        emit(id=msg["id"],result={"turn":{"id":str(turn)}})
        emit(method="item/completed", params={"threadId":sid,"turnId":str(turn),"item":{"type":"agentMessage","text":text}})
        emit(method="turn/completed", params={"threadId":sid,"turn":{"id":str(turn),"status":"completed"}})
"""
        value = graph()
        value["nodes"][2] = dict(id="review", module="implement", agents=["gpt"])
        value["edges"][2]["outcome"] = "completed"
        value["edges"].pop()
        command = [sys.executable, "-X", "utf8", "-u", "-c", fixture, str(uuid.uuid4()), str(self.root / "previous-grant.json")]
        self.enterContext(patch.object(drivers, "_launcher", side_effect=lambda _: command.copy()))
        self.service.runner = drivers.run_agent
        run = self.drive(False, "completed", value)
        self.assertEqual([(e["edge_id"], e["corrections"]) for e in run["entries"]], [("b", 1), ("c", 0)])
