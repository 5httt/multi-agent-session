import json
import unittest
from datetime import datetime

from backend.workbench import ApiError
from tests import test_workflows as canvas
from tests.test_framework import FrameworkFixture


def approved(reason="目标已逐项核对", **values):
    detail = dict(reason=reason, evidence=["回归 12 项通过"], remaining=[], unverified=["线上联调"])
    detail.update(values)
    return "审查结论\n[[WORKFLOW_RESULT " + json.dumps(dict(outcome="approved", completion=detail)) + "]]"


class CompletionReports(FrameworkFixture, unittest.TestCase):
    save = canvas.WorkflowTests.save
    state = canvas.WorkflowTests.state
    done = canvas.WorkflowTests.done
    start = canvas.WorkflowTests.start

    def run_turn(self, actor, role, prompt, native, cwd, callback, cancel, **options):
        self.calls.append((actor, role, prompt))
        if role == "direct":
            return '[[WORKFLOW_RESULT {"edge_id":"write","reason":"继续修改实现"}]]', native or actor
        if role == "single":
            return '实现了订单查询\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', native or "build"
        return approved(actor + " 已核对接口", remaining=["低优先级样式调整"]), native or actor

    def test_workflow_clock_uses_the_trigger_message_and_stops_at_each_delivery(self):
        self.use_http()
        self.api("PATCH", "/discussion", dict(manual_approval=True))
        self.save(canvas.graph())
        first = self.send("订单列表增加 CSV 导出")
        run = {"id": first["workflow_run_id"]}
        delivery = self.done(run)["completion"]
        # Older reports have no embedded timing. Use stable event timestamps, not
        # the chat creation time, a referenced document or a worker's first tool.
        with self.service.tx() as db:
            db.execute("UPDATE events SET created_at='2026-12-25T07:53:35.193Z' WHERE id=?", (first["seq"],))
            db.execute("UPDATE events SET created_at='2026-12-25T08:19:16.193Z' WHERE id=?", (delivery["id"],))
        timing = self.state(run)["completion"]["timing"]
        self.assertEqual(timing["finished_ms"] - timing["started_ms"], 1541000)
        followup = self.send("继续修改")
        # The previous delivery remains completed until the liaison chooses a step.
        self.wait(lambda s: any(r["id"] == followup["selection_run_id"] and r["status"] == "completed"
                                for r in s["runs"]))
        again = self.done(run)
        self.assertNotEqual(again["completion"]["id"], delivery["id"])
        self.assertEqual(again["timing"], again["completion"]["timing"])
        self.assertEqual(len(again["completion"]["work_reports"]), 1)
        self.assertGreater(again["completion"]["work_reports"][0]["event_id"], delivery["id"])
        events = {e["id"]: e for e in self.api("GET", "/view")["events"]}
        sent = datetime.fromisoformat(events[followup["seq"]]["created_at"].replace("Z", "+00:00"))
        self.assertEqual(again["timing"]["started_ms"], round(sent.timestamp() * 1000))
        self.assertEqual(events[delivery["id"]]["timing"], timing)
        self.assertEqual(events[again["completion"]["id"]]["timing"], again["timing"])
        self.assertEqual(self.api("GET", "/completion-reports/" + str(delivery["id"]))["report"]["timing"], timing)
        self.assertEqual(followup["workflow_run_id"], run["id"])
        reports = self.api("GET", "/completion-reports")["reports"]
        self.assertEqual([r["timing"] for r in reports], [again["timing"], timing])
        restart = self.api("POST", "/workflow/runs", dict(request_id="fresh-clock", restart_from=run["id"],
                                                           entry_id=again["current_entry_id"]))
        created = datetime.fromisoformat(restart["created_at"] + "+00:00")
        self.assertEqual(restart["timing"], {"started_ms": round(created.timestamp() * 1000)})
        self.assertEqual(self.done(restart)["timing"]["started_ms"], restart["timing"]["started_ms"])

    def test_every_completion_has_attributed_report_and_idempotent_history(self):
        self.use_http()
        graph = canvas.graph()
        graph["nodes"][2].update(agents=["claude", "gpt"], route_policy="consensus")
        self.save(graph)
        flow = self.done(self.start())
        self.assertNotIn('必须为 [[WORKFLOW_RESULT {"outcome":"approved"}', self.calls[1][2])
        self.assertIn("未验证", self.calls[1][2])
        first = flow["completion"]
        self.assertEqual([v["agent"] for v in first["reviews"]], ["claude", "gpt"])
        self.assertEqual(first["reviews"][0]["unverified"], ["线上联调"])
        self.assertEqual(first["reviews"][1]["remaining"], ["低优先级样式调整"])
        self.assertEqual(first["reviews"][1]["evidence"], ["回归 12 项通过"])
        work, = first["work_reports"]
        self.assertEqual((work["agent"], work["text"]), ("gpt", "实现了订单查询"))
        self.assertEqual(work["event_id"], flow["entries"][0]["event_id"])
        self.assertEqual(self.api("GET", "/completion-reports/" + str(first["id"]))["report"], first)
        self.send("继续")
        again = self.done(flow)["completion"]
        self.assertGreater(again["id"], first["id"])
        self.assertEqual(again["workflow_id"], first["workflow_id"])
        self.assertEqual([r["id"] for r in self.api("GET", "/completion-reports")["reports"]],
                         [again["id"], first["id"]])
        events = self.api("GET", "/view")["events"]
        self.assertEqual([e["id"] for e in events if e["event_type"] == "workflow_completed"],
                         [first["id"], again["id"]])

    def test_bare_or_malformed_approval_does_not_close_flow(self):
        self.save(canvas.graph())
        def runner(actor, role, prompt, *args, **options):
            if role == "single":
                return self.run_turn(actor, role, prompt, *args, **options)
            self.calls.append(prompt)
            return ('完成\n[[WORKFLOW_RESULT {"outcome":"approved"}]]' if len(self.calls) == 2 else
                    approved(evidence=[], remaining="无")), "review"
        self.service.runner = runner
        state = self.done(self.start(), "waiting_human")
        self.assertIn("completion", self.calls[-1])
        self.assertIn("完成说明", state["error"])
        self.assertFalse(self.api("GET", "/completion-reports")["reports"])

    def test_no_reviewer_is_not_described_as_independently_reviewed(self):
        graph = canvas.graph()
        graph["nodes"].pop(2)
        graph["edges"] = graph["edges"][:2]
        graph["edges"][1]["target"] = "end"
        self.save(graph)
        report = self.done(self.start())["completion"]
        self.assertEqual(report["basis"], "execution")
        self.assertEqual(report["reviews"], [])
        self.assertIn("实现了订单查询", report["summary"])
        other = self.service.create()["id"]
        with self.assertRaises(ApiError):
            self.service.framework.route("GET", f"/api/chats/{other}/completion-reports/{report['id']}", {})
