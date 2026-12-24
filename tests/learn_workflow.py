"""源码课。仓库根目录执行 python -X utf8 -B -m tests.learn_workflow -v。

工作台在临时目录运行。借用现有测试夹具替换账号探测和原生执行，
保留本机 HTTP、SQLite、工作线程、选线、错误恢复和 SSE。
"""
import json
import threading
import unittest
import uuid
from urllib.error import HTTPError
from urllib.request import Request

from backend.room_app import make_server
from tests.test_framework import FrameworkFixture
from tests.test_room import workbench_browser
from tests.test_workflows import graph, review_details


class WorkflowLab(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        server = make_server(self.service, port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.browser = workbench_browser(server)
        self.url = f"http://127.0.0.1:{server.server_port}{self.base}"
        self.scenario = "pass"

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = Request(self.url + path, data=data, method=method,
                      headers={"Content-Type": "application/json"})
        with self.browser.open(req, timeout=5) as response:
            return json.load(response)

    def run_turn(self, actor, role, prompt, native, cwd, notify, cancel, **options):
        self.calls.append(actor)
        print(f"  RUN  {actor:<7} role={role}")
        if role == "single":
            call = dict(call_id="csv-1", name="Write", paths=["src/orders.csv"], operation="write")
            notify("delta", "正在导出")
            notify("workflow_tool", dict(call, status="started"))
            path = cwd / "src" / "orders.csv"
            path.parent.mkdir(exist_ok=True)
            missing = self.scenario == "limit" or (self.scenario == "rework" and self.calls.count("claude") == 0)
            path.write_text("" if missing else "id,total\n", encoding="utf8")
            notify("workflow_tool", dict(call, status="completed"))
            notify("workflow_tool", dict(call, status="started"))  # 模拟乱序重放
            text, result = "已生成文件", dict(outcome="completed")
        elif actor != "claude":
            self.assertNotIn("workflow_select_route", prompt)
            text = "文件已创建" if actor == "gemini" else "还要检查空表头"
            result = dict(outcome="completed")
        else:
            self.assertIn("文件已创建", prompt)
            self.assertIn("还要检查空表头", prompt)
            self.assertIn("workflow_select_route", prompt)
            if self.scenario == "retry" and self.calls.count("claude") == 1:
                raise RuntimeError("lab: reviewer offline")
            header = (cwd / "src" / "orders.csv").read_text(encoding="utf8")
            if header == "id,total\n":
                text, result = "表头正确", dict(edge_id="c", completion=review_details())
            else:
                text, result = "缺少表头", dict(edge_id="d", reason="空表缺列名")
        return text + "\n[[WORKFLOW_RESULT " + json.dumps(result) + "]]", native or str(uuid.uuid4())

    def start(self, scenario):
        self.scenario = scenario
        case = graph()
        case["nodes"][1]["task"] = "生成带有 id,total 表头的 src/orders.csv"
        case["nodes"][2].update(agents=["gemini", "gpt"], route_policy="reviewer", route_agent="claude")
        rev = self.request("GET", "/workflow")["revision"]
        saved = self.request("PUT", "/workflow", dict(graph=case, revision=rev))
        self.body = dict(request_id="lab-01", revision=saved["revision"], input="验证空订单导出")
        response = self.request("POST", "/workflow/runs", self.body)
        self.path = "/workflow/runs/" + str(response["id"])
        return self.settled()

    def settled(self):
        self.wait(lambda _: self.request("GET", self.path)["status"] != "running")
        state = self.request("GET", self.path)
        with self.service.tx() as db:
            rows = db.execute("""
                SELECT e.id, e.node_id, r.id, r.participant_id, r.status
                FROM workflow_entries e JOIN runs r ON r.workflow_entry_id = e.id
                WHERE e.workflow_run_id = ? ORDER BY r.id
            """, (state["id"],)).fetchall()
        print("  SQL ", " / ".join(f"{eid}:{node} #{rid} {pid} {status}" for eid,node,rid,pid,status in rows))
        print("  FLOW", state["status"], [e["edge_id"] for e in state["entries"]])
        return state

    def test_pass(self):
        state = self.start("pass")
        self.assertEqual(state["status"], "completed", state.get("error"))
        write, review = state["entries"]
        self.assertEqual([c["status"] for c in write["calls"]], ["completed"])
        self.assertEqual([r["agent"] for r in review["receipts"]], ["gemini", "gpt"])
        self.assertEqual(review["route_voters"], ["claude"])
        self.assertEqual([write["edge_id"], review["edge_id"]], ["b", "c"])
        again = self.request("POST", "/workflow/runs", self.body)
        self.assertEqual(again["id"], state["id"])
        with self.assertRaises(HTTPError) as raised:
            self.request("POST", "/workflow/runs", dict(self.body, input="改变输入"))
        with raised.exception as conflict:
            self.assertEqual(conflict.code, 409)
        self.assertEqual(len(self.calls), 4)
        print("  HTTP 同键同文复用，异文 409，总派发 4 次")
        with self.browser.open(self.url + "/events?after=0", timeout=4) as stream:
            self.assertEqual(stream.headers.get_content_type(), "text/event-stream")
            for raw in stream:
                if raw.startswith(b"data: "):
                    event = json.loads(raw[6:])
                    if event["event_type"] == "delta":
                        print("  SSE ", event["id"], event["event_type"], event["text"])
                        self.assertEqual(event["text"], "正在导出")
                        return
        self.fail("没有收到 delta")

    def test_retry(self):
        paused = self.start("retry")
        self.assertEqual(paused["status"], "waiting_human", paused.get("error"))
        entry = paused["current_entry_id"]
        self.assertEqual(len(paused["entries"][-1]["receipts"]), 2)
        body = dict(action="resume", entry_id=entry, request_id="retry-01")
        self.request("POST", self.path + "/actions", body)
        state = self.settled()
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(state["entries"][-1]["id"], entry)
        self.assertEqual(self.calls, ["gpt", "gemini", "gpt", "claude", "claude"])

    def test_rework(self):
        state = self.start("rework")
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual([e["edge_id"] for e in state["entries"]], ["b", "d", "b", "c"])
        self.assertEqual(state["loop_counts"]["d"], 1)
        self.assertEqual(len(self.calls), 8)

    def test_limit(self):
        state = self.start("limit")
        final = state["entries"][-1]
        print("  CHECK", state["status"], state["loop_counts"], final["route_state"], len(self.calls))
        print("  ERROR", state["error"])
        self.assertEqual(state["status"], "waiting_human")
        self.assertEqual([e["edge_id"] for e in state["entries"]], ["b", "d", "b", "d"])
        self.assertEqual(final["route_state"], "limited")
        self.assertEqual(state["loop_counts"]["d"], 1)
        self.assertEqual(len(self.calls), 8)


if __name__ == "__main__":
    unittest.main()
