"""HTTP-level room regressions. Uses real persistence and controlled model adapters."""

import gzip
import hashlib
import io
import json
import multiprocessing
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
from urllib.error import HTTPError
from unittest.mock import patch

from backend import room_app
from backend.agents import antigravity


def workbench_browser(server):
    browser = build_opener(HTTPCookieProcessor(CookieJar()))
    with browser.open(server.workbench_url, timeout=5):
        pass
    return browser


def fixture_runner_info(actor):
    models = (
        {"gemini-2.5-pro": {"low": 1024, "high": 8192}}
        if actor == "gemini"
        else {"fixture": {"low": "low", "high": "high"}}
    )
    return dict(
        runner=actor,
        path="fixture",
        version="1.0.0",
        installed=True,
        login="configured",
        model_source="fixture",
        models=models,
    )


def serve_until_killed(root, pipe):
    """Expose the gap between dispatch to a provider and saving its answer."""
    def runner(actor, role, prompt, session_id, cwd, on_event, cancel, **options):
        folder = str(cwd / ".agents/skills/recovery")
        pipe.send(("sent", role, folder in prompt and "恢复测试技能正文" not in prompt
                   and options["settings"]["skill_read_dirs"] == [folder]))
        threading.Event().wait(30)
        raise AssertionError("Expected test process to be stopped")

    with (patch("backend.agents.runner_catalog.login_status", return_value="configured"),
          patch("backend.agents.runner_catalog.inspect_runner", side_effect=fixture_runner_info)):
        service = room_app.RoomService(root, runner=runner, native_store=False)
        httpd = room_app.make_server(service, port=0)
        pipe.send(("port", httpd.server_port))
        httpd.serve_forever()


class RoomHTTPTests(unittest.TestCase):

    def setUp(self):
        mock_discovery = patch(
            "backend.agents.runner_catalog.discover",
            side_effect=lambda account=False: {
                a: antigravity.inspect() if a == "gemini" and account else fixture_runner_info(a)
                for a in ("gpt", "claude", "gemini")},
        )
        mock_discovery.start()
        self.addCleanup(mock_discovery.stop)
        mock_probe = patch("backend.agents.runner_catalog.inspect_runner", side_effect=fixture_runner_info)
        mock_probe.start()
        self.addCleanup(mock_probe.stop)
        self.enterContext(patch("backend.agents.runner_catalog.login_status", return_value="configured"))
        self.enterContext(patch("backend.agents.runner_catalog.scan_models", side_effect=lambda actor: ("fixture", fixture_runner_info(actor)["models"])))
        self.enterContext(patch("backend.agents.antigravity.model_catalog", return_value=({"gemini-fixture": {"medium": "medium"}}, "gemini-fixture-medium")))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "multi-agent-session" / ".room-data"
        self.calls = []
        self.block_role = None
        self.fail_role = None
        self.intake_answer = "建议取消订单时检查当前状态。plan-7gP2\n[[PLAN_READY]]"
        self.scripted_replies = []
        self.review_rejections = 0
        self.scope = "FULLSTACK"
        self.debate_extensions = 0
        self.skip_backend_edit = False
        self.skip_review_read = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.await_cancel = False
        self.peer_entered = threading.Event()
        self.peer_release = threading.Event()
        self.start_server()
        self.addCleanup(self.stop_server)
        self.room = self.request("/api/rooms", {})["id"]

    def runner(self, actor, role, prompt, session_id, cwd, on_event, cancel):
        self.calls.append((actor, role, prompt, session_id))
        if self.await_cancel and "room-slow-62" in prompt:
            self.await_cancel = False
            self.entered.set()
            if not cancel.wait(8):
                raise AssertionError("Timed out waiting for room cancellation")
            raise RuntimeError("fixture runner observed cancellation")
        if "room-fast-93" in prompt and not self.peer_entered.is_set():
            self.peer_entered.set()
            if not self.peer_release.wait(8) or cancel.is_set():
                raise RuntimeError("Other room was interrupted")
        if role == self.block_role:
            self.entered.set()
            if not self.release.wait(timeout=10):
                raise RuntimeError("Test gate timed out")
        if role == self.fail_role:
            raise RuntimeError("provider quota exhausted [fixture-402]")
        if self.scripted_replies:
            reply = self.scripted_replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply, session_id or f"native-{actor}-{len(self.calls)}"
        if role == "synthesis" and self.debate_extensions:
            self.debate_extensions -= 1
            return "请 Claude 再核实边界。\n[[DEBATE_MORE]]", session_id
        if role == "backend":
            on_event("tool", "读取后端接口 fixture-tool-77")
            backend_pass = sum(call[1] == "backend" for call in self.calls)
            if not self.skip_backend_edit:
                (Path(cwd) / "api.py").write_text(f"revision = {backend_pass}\n", encoding="utf-8")
        if role == "frontend":
            (Path(cwd) / "index.html").write_text("<title>Fixture</title>\n", encoding="utf-8")
        if role == "review" and not self.skip_review_read:
            (Path(cwd) / "api.py").read_text(encoding="utf-8")
            on_event("tool", "Read · 返回")
            on_event("read", "api.py")
        review = "已检查后端变更 review-87kA\n[[APPROVED]]"
        if role == "review" and sum(c[1] == "review" for c in self.calls) <= self.review_rejections:
            review = "请修复状态冲突 fix-5pnL\n[[CHANGES_REQUESTED]]"
        answers = {
            "intake": self.intake_answer,
            "debate": "应处理已发货状态。critique-9Q4m",
            "synthesis": "实现必须返回约定的 409。contract-21cH\n"
                         + (f"[[SCOPE:{self.scope}]]\n" if self.scope else "")
                         + "[[CONSENSUS]]",
            "backend": "后端变更记录 backend-64tH\n[[IMPLEMENTED]]",
            "review": review,
            "frontend": "前端接入订单接口 frontend-53sK\n[[IMPLEMENTED]]",
        }
        return answers[role], session_id or f"native-{actor}-{len(self.calls)}"

    def start_server(self):
        self.service = room_app.RoomService(self.root, runner=self.runner, native_store=False)
        self.httpd = room_app.make_server(self.service, port=0)
        self.server_thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.server_thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.browser = workbench_browser(self.httpd)

    def stop_server(self):
        self.release.set()
        self.peer_release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=5)
        self.service.close()

    def request(self, path, body=None, method=None):
        payload = None if body is None else json.dumps(body).encode()
        req = Request(
            self.base_url + path,
            data=payload,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with self.browser.open(req, timeout=5) as response:
            return json.load(response)

    def send(self, text, client_id=None):
        return self.request(
            f"/api/rooms/{self.room}/messages",
            {"text": text, "client_id": client_id or str(uuid.uuid4())},
        )

    def snapshot(self):
        return self.request(f"/api/rooms/{self.room}")

    def wait_idle(self):
        return self.wait_until(lambda s: all(
            run["status"] not in ("queued", "running", "stopping") for run in s["runs"]
        ))

    def wait_until(self, condition):
        deadline = time.monotonic() + 8
        while True:
            snapshot = self.snapshot()
            if condition(snapshot):
                return snapshot
            if time.monotonic() >= deadline:
                self.fail(f"Condition not met. Last snapshot: {snapshot!r}")
            time.sleep(0.03)

    @staticmethod
    def has_event(snapshot, kind, text):
        return any(e["kind"] == kind and text in e["text"] for e in snapshot["events"])

    def test_visible_debate_live_interjection_then_development(self):
        self.block_role = "debate"
        self.send("只讨论。请为订单取消拟一份方案。")
        self.assertTrue(self.entered.wait(5), self.snapshot())
        self.send("补充：已发货时提示 ORDER_SHIPPED_341。")
        during = self.snapshot()
        self.assertTrue(self.has_event(during, "user", "ORDER_SHIPPED_341"))
        self.assertTrue(self.has_event(during, "message", "plan-7gP2"))
        self.assertTrue(any(e["kind"] == "handoff" for e in during["events"]))
        self.release.set()
        self.wait_until(lambda s: self.has_event(s, "message", "contract-21cH"))
        self.assertEqual([(c[0], c[1]) for c in self.calls], [
            ("gemini", "intake"), ("claude", "debate"), ("gemini", "synthesis"),
        ])
        self.assertIn("plan-7gP2", self.calls[1][2])
        self.assertIn("critique-9Q4m", self.calls[2][2])
        self.assertIn("ORDER_SHIPPED_341", self.calls[2][2])
        self.assertEqual("native-gemini-1", self.calls[2][3])

        ready = self.snapshot()
        self.send("恢复自动开发")
        restored = self.snapshot()
        self.assertEqual((restored["room"]["auto_dev"], restored["room"]["phase"]), (1, "ready"))
        self.assertEqual(restored["room"]["contract_id"], ready["room"]["contract_id"])
        self.assertEqual(len(restored["runs"]), len(ready["runs"]))
        self.send("开始开发")
        result = self.wait_until(lambda s: self.has_event(s, "message", "frontend-53sK"))
        delivered = {role: prompt for _, role, prompt, _ in self.calls}
        self.assertIn("实现定稿范围中的前端", delivered["frontend"])
        self.assertNotIn("本轮工具支持查找、读取与编辑文件", delivered["frontend"])
        self.assertIn("[[APPROVED]]", delivered["review"])
        self.assertIn("无需文件权限", delivered["intake"])
        self.assertEqual([(c[0], c[1]) for c in self.calls[3:]], [
            ("gpt", "backend"), ("claude", "review"), ("claude", "frontend"),
        ])
        self.assertIn("contract-21cH", self.calls[3][2])
        self.assertIn("backend-64tH", self.calls[4][2])
        self.assertIn("contract-21cH", self.calls[5][2])
        self.assertIn("review-87kA", self.calls[5][2])
        self.assertTrue(self.has_event(result, "tool", "fixture-tool-77"))

    def test_concurrent_repost_and_reload_keep_one_delivery(self):
        self.block_role = "intake"
        text = "只讨论。请设计分页 cursor-fixture-42"
        key = str(uuid.uuid4())
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.send, text, key) for _ in range(2)]
            for future in futures:
                future.result(timeout=5)
        self.assertTrue(self.entered.wait(5), self.snapshot())
        self.release.set()
        old = self.wait_until(lambda s: self.has_event(s, "message", "contract-21cH"))
        self.assertEqual([e["text"] for e in old["events"] if e["kind"] == "user"], [text])
        self.assertEqual([c[1] for c in self.calls].count("intake"), 1)
        self.stop_server()
        self.start_server()
        self.send(text, key)
        reloaded = self.snapshot()
        self.assertEqual(old["events"], reloaded["events"])
        self.assertEqual([c[1] for c in self.calls].count("intake"), 1)

    def test_provider_error_remains_visible_and_stops_chain(self):
        self.fail_role = "debate"
        self.send("只讨论。设计一个筛选方案。")
        snapshot = self.wait_until(lambda s: self.has_event(s, "error", "fixture-402"))
        self.assertEqual([c[1] for c in self.calls], ["intake", "debate"])
        failed = [r for r in snapshot["runs"] if r["role"] == "debate"]
        self.assertEqual(len(failed), 1)
        self.assertIn("fixture-402", failed[0]["error"])
        self.assertFalse(self.has_event(snapshot, "message", "contract-21cH"))
        self.fail_role = None
        self.send("继续")
        recovered = self.wait_until(lambda s: self.has_event(s, "message", "contract-21cH"))
        self.assertEqual([c[1] for c in self.calls], ["intake", "debate", "debate", "synthesis"])
        self.assertTrue(self.has_event(recovered, "error", "fixture-402"))
        self.assertIn("fixture-402", self.calls[2][2])

    def test_classic_group_inserts_into_first_running_turn(self):
        received = []

        def live(actor, role, prompt, native, cwd, callback, cancel):
            if role == "intake":
                with callback.steering() as inbox:
                    self.entered.set()
                    self.release.wait(5)
                    received.append(inbox.take())
                    if received[-1]:
                        inbox.settle("accepted")
                    received.append(inbox.take())
            return self.runner(actor, role, prompt, native, cwd, callback, cancel)

        self.service.runner = live
        self.send("只讨论。起草订单设计。")
        self.assertTrue(self.entered.wait(4))
        note = self.send("补一个分页", "classic-insert")["seq"]
        self.send("补一个分页", "classic-insert")
        self.release.set()
        state = self.wait_idle()
        self.assertEqual(received, ["补一个分页", None])
        self.assertEqual(state["runs"][0]["supplement_ids"], [note])

    def test_interjection_on_final_vote_is_seen_before_dispatch(self):
        self.block_role = "synthesis"
        self.send("只讨论。起草订单设计。")
        self.assertTrue(self.entered.wait(5), self.snapshot())
        self.send("在定稿中加入 reminder-late-14。")
        self.release.set()
        self.wait_until(lambda s: s["room"]["phase"] == "ready")
        self.assertEqual([c[1] for c in self.calls], ["intake", "debate", "synthesis"])
        proposal, = self.request("/api/chats/" + self.room + "/proposals")["proposals"]
        self.assertEqual(proposal["contract_text"].count("reminder-late-14"), 1)
        self.send("开始开发")
        self.wait_idle()
        self.assertIn("reminder-late-14", self.calls[3][2])

    def test_default_development_hands_review_changes_back_to_gpt(self):
        self.review_rejections = 1
        self.send("设计并实现订单取消。")
        self.wait_until(lambda s: self.has_event(s, "message", "frontend-53sK"))
        roles = [c[1] for c in self.calls]
        self.assertEqual(roles, [
            "intake", "debate", "synthesis", "backend", "review", "backend", "review", "frontend",
        ])
        self.assertIn("fix-5pnL", self.calls[5][2])
        for _, role, prompt, _ in self.calls:
            self.assertEqual(prompt.count("条件未变可复用本轮已通过的全量测试结果"), int(role in ("backend", "frontend", "review")))

    def test_single_layer_scopes_run_only_required_roles(self):
        for scope, expected in (("BACKEND", ["backend", "review"]), ("FRONTEND", ["frontend"])):
            with self.subTest(scope=scope):
                self.scope = scope
                self.room = self.request("/api/rooms", {})["id"]
                start = len(self.calls)
                self.send("请按定稿范围实现订单功能。")
                result = self.wait_idle()
                self.assertEqual(result["room"]["phase"], "done")
                self.assertEqual([c[1] for c in self.calls[start:]], ["intake", "debate", "synthesis"] + expected)

    def test_consensus_without_scope_waits_for_clarification(self):
        self.scope = None
        self.send("请讨论订单接口。")
        result = self.wait_idle()
        self.assertFalse(any(r["role"] in ("backend", "review", "frontend") for r in result["runs"]))
        self.assertIsNone(result["room"]["contract_id"])
        self.scope = "BACKEND"
        self.send("纯后端")
        done = self.wait_idle()
        self.assertEqual([r["role"] for r in done["runs"]], ["intake","debate","synthesis","synthesis","backend","review"])
        self.assertTrue(self.has_event(done, "system", "工作目录验收"))

    def test_review_execution_failure_can_resume_after_restart(self):
        self.scope = "BACKEND"
        self.fail_role = "review"
        self.send("实现后端接口")
        paused = self.wait_idle()
        self.assertEqual(paused["room"]["phase"], "paused")
        self.assertIsNone(paused["room"]["review_decision"])
        self.send("继续修改")
        self.assertEqual(len(self.wait_idle()["runs"]), len(paused["runs"]))
        self.stop_server()
        self.start_server()
        self.fail_role = None
        self.send("重建会话")
        self.send("继续")
        done = self.wait_idle()
        self.assertEqual([r["role"] for r in done["runs"]], ["intake","debate","synthesis","backend","review","review"])
        self.assertEqual(done["room"]["phase"], "done")
        self.assertIsNone(self.calls[-1][3])
        self.assertIn("fixture-402", self.calls[-1][2])

    def test_controls_do_not_title_room_restart_consensus_or_enter_prompt(self):
        self.send("只讨论")
        new = self.wait_idle()
        self.assertEqual(new["room"]["title"], "新题目")
        self.assertFalse(new["runs"])
        self.assertTrue(self.has_event(new, "control", "只讨论"))
        self.send("恢复自动开发")
        restored = self.snapshot()
        self.assertEqual(restored["room"]["auto_dev"], 1)
        self.assertEqual(restored["room"]["title"], "新题目")
        self.assertFalse(restored["runs"])
        self.assertTrue(self.has_event(restored, "control", "恢复自动开发"))
        self.block_role = "synthesis"
        self.send("设计订单分页。")
        self.assertTrue(self.entered.wait(5))
        self.send("只讨论")
        self.release.set()
        ready = self.wait_idle()
        self.assertEqual(ready["room"]["phase"], "ready")
        self.assertEqual([c[1] for c in self.calls], ["intake", "debate", "synthesis"])
        self.assertNotIn('"text": "只讨论"', self.calls[-1][2])
        self.send("只讨论")
        self.send("继续")
        self.send("暂停")
        stable = self.wait_idle()
        self.assertEqual(stable["room"]["contract_id"], ready["room"]["contract_id"])
        self.assertEqual(len(stable["runs"]), len(ready["runs"]))
        self.assertFalse(any(e["kind"] == "user" and e["text"] in {"只讨论", "继续", "暂停"} for e in stable["events"]))

    def test_paused_review_keeps_notes_and_requires_explicit_action(self):
        self.review_rejections = 2
        self.send("实现订单取消。")
        paused = self.wait_idle()
        self.assertEqual(paused["room"]["phase"], "paused")
        contract = paused["room"]["contract_id"]
        runs = len(paused["runs"])
        self.assertIsNotNone(contract)
        self.send("请修正过期订单路径 user-fix-837。")
        self.send("只讨论")
        self.send("恢复自动开发")
        self.send("重建会话")
        self.send("继续")
        parked = self.wait_idle()
        self.assertEqual(parked["room"]["phase"], "paused")
        self.assertEqual(parked["room"]["auto_dev"], 1)
        self.assertEqual(parked["room"]["contract_id"], contract)
        self.assertEqual(len(parked["runs"]), runs)
        self.send("修改后端")
        repaired = self.wait_idle()
        self.assertEqual(repaired["room"]["phase"], "done")
        self.assertEqual(repaired["room"]["contract_id"], contract)
        self.assertEqual([r["role"] for r in repaired["runs"][runs:]], ["backend", "review", "frontend"])
        for phrase in ("user-fix-837", "contract-21cH", "fix-5pnL"):
            self.assertIn(phrase, self.calls[runs][2])

    def test_restart_discussion_from_paused_review_resets_contract(self):
        self.review_rejections = 2
        self.send("实现订单取消。")
        paused = self.wait_idle()
        self.assertEqual(paused["room"]["phase"], "paused")
        self.assertIsNotNone(paused["room"]["contract_id"])
        self.intake_answer = "新讨论先确认哪些目标？"
        self.send("重新讨论")
        restarted = self.wait_idle()
        self.assertEqual(restarted["room"]["phase"], "intake")
        self.assertIsNone(restarted["room"]["contract_id"])
        self.assertEqual(restarted["room"]["fixes"], 0)
        self.assertEqual(restarted["room"]["rounds"], 0)
        self.assertEqual(restarted["runs"][-1]["role"], "intake")
        self.assertTrue(self.has_event(restarted, "control", "重新讨论"))

    def test_review_decision_resumes_once_from_chat_and_expires_with_the_review(self):
        self.scope = "BACKEND"
        self.review_rejections = 2
        def long_review(actor, role, prompt, session_id, cwd, callback, cancel, **kwargs):
            reply, native = self.runner(actor, role, prompt, session_id, cwd, callback, cancel)
            if role == "review" and "[[CHANGES_REQUESTED]]" in reply:
                reply = "审查依据" * 2200 + "middle-finding-904" + "核对记录" * 2200 + "\n" + reply
            return reply, native
        self.service.runner = long_review
        self.send("实现订单取消")
        paused = self.wait_idle()
        review_id = paused["runs"][-1]["id"]
        contract = paused["room"]["contract_id"]
        path = f"/api/chats/{self.room}/messages"
        self.send("继续修改时注意金额精度 supplement-801")
        self.request(path, {"text": "继续修改", "mode": "note", "client_request_id": "note"})
        self.assertEqual(len(self.snapshot()["runs"]), len(paused["runs"]))
        result = self.send("继续修改", "resume-review")
        done = self.wait_idle()
        self.assertEqual(done["room"]["phase"], "done")
        self.assertEqual(paused["room"]["review_decision"], {
            "run_id": review_id, "actions": [
                {"command": "修改后端", "label": "修改后端"}, {"command": "重新讨论", "label": "重新讨论"}]})
        self.assertIsNone(done["room"]["review_decision"])
        self.assertEqual(done["room"]["contract_id"], contract)
        self.assertEqual([r["role"] for r in done["runs"][len(paused["runs"]):]], ["backend", "review"])
        for fragment in ("fix-5pnL", "contract-21cH", "supplement-801", "middle-finding-904"):
            self.assertIn(fragment, self.calls[-2][2])
        self.assertEqual(self.send("继续修改", "resume-review")["seq"], result["seq"])
        with self.assertRaises(HTTPError) as stale:
            self.request(path, {"text": "重新讨论", "review_run_id": review_id, "client_request_id": "old-card"})
        self.assertEqual(stale.exception.code, 409)
        self.assertEqual(len(self.snapshot()["runs"]), len(done["runs"]))

    def test_classic_rework_applies_temporary_model_without_changing_the_next_reviewer(self):
        self.scope = "BACKEND"
        self.review_rejections = 2
        self.send("实现订单取消")
        paused = self.wait_idle()
        observed = []
        def run_with_settings(*args, **kwargs):
            observed.append((args[1], kwargs.get("settings", {})))
            return self.runner(*args)
        self.service.runner = run_with_settings
        self.request(f"/api/chats/{self.room}/messages", dict(text="继续修改", client_id="classic-options",
                     overrides=dict(model="fixture", effort="high")))
        done = self.wait_idle()
        self.assertEqual(done["room"]["phase"], "done")
        self.assertEqual([r["role"] for r in done["runs"][len(paused["runs"]):]], ["backend", "review"])
        self.assertEqual((observed[0][1]["model"], observed[0][1]["native_effort"]), ("fixture", "high"))
        self.assertNotEqual(observed[1][1].get("effort"), "high")
        self.assertIn("fix-5pnL", self.calls[-2][2])

    def test_discussion_only_during_review_prevents_frontend_dispatch(self):
        self.block_role = "review"
        self.send("实现订单功能。")
        self.assertTrue(self.entered.wait(5))
        self.send("只讨论")
        self.release.set()
        result = self.wait_idle()
        self.assertNotIn("frontend", [r["role"] for r in result["runs"]])
        self.assertEqual(result["room"]["phase"], "ready")
        self.assertIsNotNone(result["room"]["contract_id"])

    def test_restore_auto_dev_during_synthesis_runs_the_next_stage_once(self):
        self.block_role = "synthesis"
        self.scope = "BACKEND"
        self.send("只讨论，设计一个后端接口")
        self.assertTrue(self.entered.wait(5))
        self.send("恢复自动开发", "mode-switch")
        self.send("恢复自动开发", "mode-switch")
        pending = self.snapshot()
        self.assertEqual((pending["room"]["phase"], pending["room"]["auto_dev"]), ("synthesis", 1))
        self.release.set()
        done = self.wait_idle()
        self.assertEqual(done["room"]["phase"], "done")
        self.assertEqual([r["role"] for r in done["runs"]], ["intake", "debate", "synthesis", "backend", "review"])

    def test_start_debate_requires_a_gemini_source_and_retires_old_contract(self):
        self.fail_role = "intake"
        self.send("设计订单接口。")
        paused = self.wait_idle()
        self.assertEqual(paused["room"]["phase"], "paused")
        self.send("开始答辩")
        self.assertEqual(len(self.wait_idle()["runs"]), 1)
        self.fail_role = None
        self.send("继续")
        finished = self.wait_idle()
        self.assertEqual(finished["room"]["phase"], "done")
        self.block_role = "debate"
        self.send("开始答辩")
        self.assertTrue(self.entered.wait(5))
        debating = self.snapshot()
        self.assertIsNone(debating["room"]["contract_id"])
        source = next(e for e in debating["events"] if e["id"] == debating["runs"][-1]["source_id"])
        self.assertEqual((source["actor"], source["kind"]), ("gemini", "message"))
        self.release.set()
        self.wait_idle()

    def test_default_relay_can_request_four_revisions_before_consensus(self):
        self.debate_extensions = 4
        self.send("只讨论")
        self.send("先讨论清楚接口。")
        self.wait_until(lambda snap: snap["room"]["phase"] == "ready")
        self.assertEqual([c[1] for c in self.calls].count("synthesis"), 5)

    def test_interjection_during_last_stage_is_listed_at_delivery_until_explicit_restart(self):
        self.block_role = "frontend"
        self.debate_extensions = 1
        self.review_rejections = 1
        self.send("实现订单功能。")
        self.assertTrue(self.entered.wait(5))
        prior = self.snapshot()["room"]
        self.assertIsNotNone(prior["contract_id"])
        self.assertGreater(prior["fixes"], 0)
        self.assertGreater(prior["rounds"], 0)
        self.intake_answer = "请说明新议题的边界。"
        self.send("下一个议题是权限模型 new-subject-409。")
        self.release.set()
        delivered = self.wait_idle()
        state = delivered["room"]
        self.assertEqual((state["phase"], state["contract_id"], state["rounds"], state["fixes"]),
                         ("done", prior["contract_id"], prior["rounds"], prior["fixes"]))
        self.assertTrue(any(e["event_type"] == "undelivered_supplements" and "new-subject-409" in e["text"]
                            for e in delivered["events"]))
        self.send("重新讨论")
        self.wait_idle()
        self.assertEqual(self.calls[-1][1], "intake")
        self.assertIn("new-subject-409", self.calls[-1][2])

    def test_soft_requirement_after_review_dispatch_reaches_next_frontend_without_restarting(self):
        self.block_role = "review"
        self.send("实现订单取消。")
        self.assertTrue(self.entered.wait(5))
        self.send("补充后端要求：API 必须支持 request_id=late-api-332。")
        self.release.set()
        result = self.wait_idle()
        self.assertEqual(result["room"]["phase"], "done")
        self.assertEqual([r["role"] for r in result["runs"]], ["intake", "debate", "synthesis", "backend", "review", "frontend"])
        self.assertIsNotNone(result["room"]["contract_id"])
        self.assertNotIn("late-api-332", self.calls[4][2])
        self.assertIn("late-api-332", self.calls[5][2])

    def test_classic_stage_advance_waits_for_a_single_confirmation_and_keeps_its_addendum(self):
        chat = "/api/chats/" + self.room
        self.block_role = "debate"
        self.send("用经典接力设计订单接口")
        self.assertTrue(self.entered.wait(3))
        try:
            act, = self.request(chat + "/stage-actions")["actions"]
            first = self.request(chat + "/advance", act)
            self.assertEqual(first["seq"], self.request(chat + "/advance", act)["seq"])
        finally:
            self.release.set()
        self.wait_until(lambda s: s["room"]["phase"] == "awaiting_approval")
        self.send("只要一种导出格式")
        confirm, = self.request(chat + "/stage-actions")["actions"]
        self.request(chat + "/advance", confirm)
        self.assertEqual(self.wait_idle()["room"]["phase"], "done")
        self.assertEqual([c[1] for c in self.calls], ["intake", "debate", "synthesis", "backend", "review", "frontend"])
        self.assertIn("只要一种导出格式", self.calls[3][2])

    def test_implementation_marker_without_changes_warns_and_continues_development(self):
        self.skip_backend_edit = True
        self.skip_review_read = True
        self.send("实现订单取消。")
        done = self.wait_idle()
        self.assertEqual(done["room"]["phase"], "done")
        self.assertEqual([c[1] for c in self.calls], ["intake", "debate", "synthesis", "backend", "review", "frontend"])
        messages = {e["run_id"]: e for e in done["events"] if e["kind"] == "message"}
        backend, review, frontend = [messages[r["id"]] for r in done["runs"][-3:]]
        self.assertEqual(backend["file_change_count"], 0)
        self.assertIn("0 个文件变更", backend["text"])
        self.assertIsNone(review["file_change_count"])
        self.assertEqual(frontend["file_change_count"], 1)
        self.assertNotIn("0 个文件变更", frontend["text"])

    def test_approved_review_without_read_receipts_advances_to_frontend(self):
        self.skip_review_read = True
        self.send("实现订单取消。")
        done = self.wait_idle()
        self.assertEqual(done["room"]["phase"], "done", done["runs"][-1]["error"])
        self.assertEqual([c[1] for c in self.calls[-3:]], ["backend", "review", "frontend"])
        self.assertIn("api.py", self.calls[-2][2])
        self.assertNotIn("逐一读取", self.calls[-2][2])

    def test_named_project_switches_member_or_team_and_keeps_history(self):
        self.room = self.request("/api/rooms", {"project_name": "订单台"})["id"]
        dirs = []
        runner = self.service.runner

        def record(*args):
            dirs.append(args[4])
            return runner(*args)

        self.service.runner = record
        self.send("只讨论。设计订单接口")
        ready = self.wait_idle()
        self.assertEqual({d.name for d in dirs}, {"订单台"})
        self.assertEqual(len(set(dirs)), 1)

        def active():
            return {s["actor"]: s for s in self.snapshot()["chats"] if s["active"]}

        original = active()
        self.assertTrue(original["gemini"]["native"] and original["claude"]["native"])
        self.send("新聊天 Claude 复核")
        self.assertEqual(active()["gemini"]["id"], original["gemini"]["id"])
        self.assertEqual(active()["gpt"], original["gpt"])
        self.assertIsNone(active()["claude"]["native"])
        before = active()
        with self.assertRaises(HTTPError) as error:
            self.send("切换聊天 全部 复核")
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        self.assertEqual(active(), before)
        self.assertEqual(
            ready["room"]["contract_id"], self.snapshot()["room"]["contract_id"]
        )
        self.send("新聊天 全部 第二版")
        self.assertEqual({s["name"] for s in active().values()}, {"第二版"})
        self.send("切换聊天 全部 初始")
        self.assertEqual(active(), original)
        self.stop_server()
        self.start_server()
        self.assertEqual(active(), original)

    def test_project_name_must_be_one_directory(self):
        before = self.request("/api/rooms")["rooms"]
        for invalid in ("../outside", "A/B", "CON", "trailing.", ""):
            with self.subTest(invalid=invalid), self.assertRaises(HTTPError) as error:
                self.request("/api/rooms", {"project_name": invalid})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
        self.assertEqual(self.request("/api/rooms")["rooms"], before)

    def test_project_chats_share_files_and_isolate_messages_and_sessions(self):
        project = self.request("/api/projects", {"name": "订单台", "instructions": "先核对接口"})
        pid = project["id"]
        common = Path(project["path"])
        self.assertEqual({m["runner"] for m in project["members"]}, {"claude", "gemini", "gpt"})
        self.assertEqual((common / "AGENTS.md").read_text("utf8"), "先核对接口")
        self.assertIn("@AGENTS.md", (common / "CLAUDE.md").read_text("utf8"))
        settings = json.loads((common / ".gemini/settings.json").read_text("utf8"))
        self.assertIn("AGENTS.md", settings["context"]["fileName"])
        group = f"/api/projects/{pid}/chats"
        # This fixture speaks the original intake/debate protocol.
        first, second = (self.request(group, {"title": name, "participants": []})["id"] for name in ("取消", "退款"))
        self.assertEqual({c["id"] for c in self.request(group)["chats"]}, {first, second})
        self.intake_answer = "请补充接口细节"

        def post(rid, value):
            self.room = rid
            self.request(f"/api/chats/{rid}/messages", {"text": value, "client_request_id": value})
            return self.wait_idle()

        a = post(first, "A-private-527")
        b = post(second, "B-private-621")
        self.assertEqual(a["room"]["workspace"], b["room"]["workspace"])
        self.assertNotIn("A-private-527", self.calls[-1][2])
        self.assertIsNone(self.calls[-1][3])
        post(first, "继续题目 A")
        self.assertEqual(
            self.calls[-1][3], next(c["native"] for c in a["chats"] if c["actor"] == "gemini")
        )
        self.assertNotIn("B-private-621", self.calls[-1][2])

    def test_scoped_agent_configuration_reaches_the_claimed_turn(self):
        profile = self.request(
            "/api/agents",
            {"name": "入口测试", "runner": "gemini", "model": "gemini-2.5-pro", "effort": "high"},
        )
        room = self.snapshot()["room"]
        pid = room["project_id"]
        url = f"/api/projects/{pid}/members/gemini"
        self.request(url, {"agent_id": profile["id"]}, "PATCH")
        chat_member = f"/api/chats/{self.room}/members/gemini"
        self.request(chat_member, {"effort": "low"}, "PATCH")
        with self.assertRaises(HTTPError) as error:
            self.request(chat_member, {"effort": "max"}, "PATCH")
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        observed = []

        def runner(actor, role, prompt, native, cwd, on_event, cancel, *, settings):
            observed.append(settings)
            on_event("model", "gemini-2.5-pro")
            return "请补充需求", native or "one"

        self.service.runner = runner
        self.send("讨论配置")
        turn = self.wait_idle()["runs"][-1]
        self.assertEqual(observed[0]["effort"], "low")
        self.assertEqual(turn["agent_id"], profile["id"])
        self.assertEqual(turn["model_used"], "gemini-2.5-pro")
        self.assertEqual(turn["model_requested"], observed[0]["model"])
        self.assertEqual(self.request(f"/api/runs/{turn['id']}")["effort_requested"], "low")
        self.request(chat_member, {"effort": None}, "PATCH")
        self.send("再测继承")
        self.wait_idle()
        self.assertEqual(observed[-1]["effort"], "high")

    def test_second_project_chat_waits_until_the_first_backend_is_reviewed(self):
        pid = self.snapshot()["room"]["project_id"]
        first = self.room
        other = self.request(f"/api/projects/{pid}/chats", {"title": "另一个需求", "participants": []})["id"]
        self.scope, self.block_role = "BACKEND", "backend"
        self.send("第一个后端需求")
        self.assertTrue(self.entered.wait(8))
        self.room = other
        self.send("第二个后端需求")
        self.wait_until(
            lambda s: any(r["role"] == "backend" and r["status"] == "queued" for r in s["runs"])
        )
        self.release.set()
        self.assertEqual(self.wait_idle()["room"]["phase"], "done")
        self.room = first
        self.assertEqual(self.wait_idle()["room"]["phase"], "done")
        roles = [c[1] for c in self.calls if c[1] in ("backend", "review")]
        self.assertEqual(roles, ["backend", "review", "backend", "review"])

    def test_sync_preserves_manual_settings_and_retries_one_runner(self):
        work = self.root.parent / "imported"
        (work / ".gemini").mkdir(parents=True)
        (work / "CLAUDE.md").write_text("已有说明\n", "utf8")
        (work / ".gemini/settings.json").write_text("invalid json", "utf8")
        project = self.request(
            "/api/projects",
            {
                "name": "接入",
                "path": str(work),
                "mcp_servers": {"docs": {"url": "http://localhost:9000/mcp"}},
            },
        )
        members = {m["runner"]: m for m in project["members"]}
        self.assertEqual(members["gemini"]["status"], "failed")
        self.assertEqual(members["claude"]["status"], "ready")
        self.assertEqual((work / ".gemini/settings.json").read_text("utf8"), "invalid json")
        self.assertIn("已有说明\n\n@AGENTS.md", (work / "CLAUDE.md").read_text("utf8"))
        (work / ".gemini/settings.json").write_text(
            '{"context":{"fileName":"TEAM.md"},"theme":"new"}', "utf8"
        )
        result = self.request(f"/api/projects/{project['id']}/sync", {"runner": "gemini"})
        self.assertNotEqual(
            next(m for m in result["members"] if m["runner"] == "gemini")["status"], "failed"
        )
        settings = json.loads((work / ".gemini/settings.json").read_text("utf8"))
        self.assertEqual(settings["context"]["fileName"], ["TEAM.md", "AGENTS.md"])
        self.assertEqual(settings["theme"], "new")
        self.assertEqual(settings["mcpServers"]["docs"]["httpUrl"], "http://localhost:9000/mcp")
        path = f"/api/projects/{project['id']}"
        self.request(
            path,
            {
                "name": "新名称",
                "instructions": "新说明",
                "mcp_servers": {"other": {"command": "example"}},
            },
            "PATCH",
        )
        updated = self.request(path)
        self.assertEqual(updated["path"], project["path"])
        self.assertEqual(updated["name"], "新名称")
        self.assertEqual((work / "AGENTS.md").read_text("utf8"), "新说明")
        for config in (work / ".mcp.json", work / ".gemini/settings.json"):
            self.assertEqual(
                json.loads(config.read_text("utf8"))["mcpServers"], {"other": {"command": "example"}}
            )

    def test_project_discovery_and_import_are_local_and_non_destructive(self):
        pid = self.snapshot()["room"]["project_id"]
        work = self.service.workspace(self.room)
        profiles = work / ".claude/agents"
        profiles.mkdir(parents=True)
        (profiles / "design.md").write_text("private-source-36", "utf8")
        result = self.request("/api/agents/discover", {"project_id": pid})
        self.assertIn(
            {"kind": "agent", "name": "design", "runner": "claude", "path": str(profiles / "design.md")},
            result["candidates"],
        )
        self.assertNotIn("private-source-36", json.dumps(result))
        with self.assertRaises(HTTPError) as error:
            self.request("/api/projects", {"name": "重复目录", "path": str(work)})
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        clone = self.request("/api/projects", {"name": "副本", "git_url": str(work)})
        self.assertNotEqual(clone["path"], str(work))
        self.assertEqual(
            (Path(clone["path"]) / "AGENTS.md").read_bytes(), (work / "AGENTS.md").read_bytes()
        )

    def test_choose_folders_and_reopen_the_same_external_project(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder).resolve()
            old = parent / "已经有代码"
            old.mkdir()
            (old / "AGENTS.md").write_text("已有规范", "utf8")
            (old / "source.txt").write_text("保留源码", "utf8")
            folders = self.request("/api/project-folders", {"path": str(parent)})
            self.assertEqual(folders["folders"], [old.name])
            self.assertEqual(folders["parent"], str(parent.parent))
            created = self.request("/api/projects", {"name": "新 项目", "parent_path": str(parent)})
            self.assertEqual(Path(created["path"]), parent / "新 项目")
            first = self.request("/api/projects/open", {"path": str(old)})
            self.assertTrue(first["created"])
            self.assertEqual((first["name"], first["path"]), (old.name, str(old)))
            chats = f"/api/projects/{first['id']}/chats"
            chat = self.request(chats, {"title": "原群聊"})
            (old / "CLAUDE.md").unlink()
            again = self.request("/api/projects/open", {"path": str(old), "instructions": "不应用"})
            self.assertFalse(again["created"])
            self.assertEqual(again["id"], first["id"])
            if old.drive and not str(old).startswith("\\\\"):
                alias = self.request("/api/projects/open", {"path": "\\\\?\\" + str(old)})
                self.assertEqual((alias["created"], alias["id"]), (False, first["id"]))
            self.assertEqual(self.request(chats)["chats"][0]["id"], chat["id"])
            self.assertEqual((old / "AGENTS.md").read_text("utf8"), "已有规范")
            self.assertEqual((old / "source.txt").read_text("utf8"), "保留源码")
            self.assertIn("@AGENTS.md", (old / "CLAUDE.md").read_text("utf8"))
            for path, data in [
                ("/api/projects/open", {"path": str(old / "missing")}),
                ("/api/projects/open", {"path": str(old / "source.txt")}),
                ("/api/projects", {"name": old.name, "parent_path": str(parent)}),
                ("/api/projects", {"parent_path": str(parent), "path": str(old)}),
                ("/api/project-folders", {"path": "relative"}),
            ]:
                with self.subTest(data=data), self.assertRaises(HTTPError) as error:
                    self.request(path, data)
                self.assertIn(error.exception.code, (400, 404, 409))
                error.exception.close()
            self.assertFalse((old / "missing").exists())

    def test_open_project_containing_its_service_data(self):
        project_dir = self.root.parent
        (project_dir / "room_app.py").write_text("# workbench", "utf8")
        endpoint = "/api/projects/open"
        project = self.request(endpoint, {"path": str(project_dir)})
        self.assertTrue(project["created"])
        reopened = self.request(endpoint, {"path": str(project_dir)})
        self.assertEqual((reopened["id"], reopened["created"]), (project["id"], False))

        managed = self.service.workspace(self.room)
        reopened = self.request(endpoint, {"path": str(managed)})
        self.assertEqual((reopened["id"], reopened["created"]), (self.snapshot()["room"]["project_id"], False))
        for path in (self.root, self.root / "evidence", self.root / "accounts", project_dir.parent):
            path.mkdir(exist_ok=True)
            with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                self.request(endpoint, {"path": str(path)})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            self.assertFalse((path / "AGENTS.md").exists())

    def test_project_snapshot_skips_only_its_service_data(self):
        project_dir = self.root.parent
        source = project_dir / "room_app.py"
        source.write_text("one", "utf8")
        sample = project_dir / "fixtures" / ".room-data" / "example.txt"
        sample.parent.mkdir(parents=True)
        sample.write_text("fixture", "utf8")
        before = self.service.file_state(project_dir)
        self.assertEqual(set(before), {"room_app.py", "fixtures/.room-data/example.txt"})
        if project_dir.drive and not str(project_dir).startswith("\\\\"):
            extended = Path("\\\\?\\" + str(project_dir.resolve()))
            self.assertEqual(self.service.file_state(extended), before)
        (self.root / "service-log.txt").write_text("progress", "utf8")
        self.assertEqual(before, self.service.file_state(project_dir))
        source.write_text("two", "utf8")
        self.assertNotEqual(before["room_app.py"], self.service.file_state(project_dir)["room_app.py"])

    def test_native_folder_picker_selects_or_cancels_without_changing_projects(self):
        url = "/api/project-folders/pick"
        folder = self.root.resolve() / "已有 项目"
        folder.mkdir()
        before = self.request("/api/projects")
        with patch("backend.workbench.choose_directory", side_effect=[str(folder), None]) as choose:
            selected = self.request(url, {"purpose": "project", "path": str(folder)})
            self.assertEqual(selected, {"path": str(folder)})
            self.assertEqual(self.request(url, {"purpose": "parent"}), {"path": None})
            self.assertNotEqual(choose.call_args_list[0].args[0], choose.call_args_list[1].args[0])
            self.assertEqual(Path(choose.call_args_list[0].args[1]), folder)
            for data in ({"purpose": "other"}, {"path": 123}):
                with self.assertRaises(HTTPError) as error:
                    self.request(url, data)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
            self.assertEqual(choose.call_count, 2)
        self.assertEqual(self.request("/api/projects"), before)

    def test_native_folder_picker_does_not_block_rooms_and_recovers_after_failure(self):
        url = "/api/project-folders/pick"
        opened, dismiss = threading.Event(), threading.Event()

        def failing_dialog(*args):
            opened.set()
            dismiss.wait(4)
            raise OSError("dialog unavailable")

        with patch("backend.workbench.choose_directory", side_effect=failing_dialog), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.request, url, {})
            try:
                self.assertTrue(opened.wait(2))
                self.assertEqual(self.snapshot()["room"]["id"], self.room)
                with self.assertRaises(HTTPError) as busy:
                    self.request(url, {})
                self.assertEqual(busy.exception.code, 409)
                busy.exception.close()
            finally:
                dismiss.set()
            with self.assertRaises(HTTPError) as error:
                pending.result(timeout=3)
            self.assertEqual(error.exception.code, 503)
            error.exception.close()
        with patch("backend.workbench.choose_directory", return_value=None):
            self.assertEqual(self.request(url, {}), {"path": None})

    def test_switching_external_projects_keeps_each_agents_directory_and_session(self):
        seen = {}
        def speak(actor, role, prompt, native, cwd, on_event, cancel, **options):
            new_id = native or str(uuid.uuid4())
            seen.setdefault((cwd, actor), []).append((native, new_id))
            return "已处理", new_id

        self.service.runner = speak
        with tempfile.TemporaryDirectory() as folder:
            groups = []
            actors = ["gemini", "claude", "gpt"]
            for name in ("A", "B"):
                work = Path(folder).resolve() / name
                work.mkdir()
                project = self.request("/api/projects/open", {"path": str(work)})
                rid = self.request(f"/api/projects/{project['id']}/chats", {"agent_ids": actors})["id"]
                groups.append((project["id"], rid, work))
            for pid, rid, work in [*groups, groups[0]]:
                self.assertEqual(self.request(f"/api/projects/{pid}/activate", {})["path"], str(work))
                self.room = rid
                self.request(f"/api/chats/{rid}/messages", {
                    "text": "在选中目录继续", "targets": actors, "client_request_id": uuid.uuid4().hex
                })
                self.wait_idle()
            for actor in actors:
                first, resumed = seen[groups[0][2], actor]
                other, = seen[groups[1][2], actor]
                self.assertEqual((first[0], other[0], resumed[0]), (None, None, first[1]))
                self.assertNotEqual(first[1], other[1])

    def test_open_project_only_reads_google_registration_without_launching_login(self):
        project = self.snapshot()["room"]["project_id"]
        seat = self.request("/api/agents", {"name": "Google 席位", "runner": "gemini", "account_id": "google-quota"})
        self.request(f"/api/chats/{self.room}/participants", {"agent_id": seat["id"], "display_tag": "Google"})
        work = self.service.workspace(self.room)
        url = f"/api/projects/{project}/activate"
        with patch("backend.agents.antigravity.ensure_project") as prepare, \
             patch("backend.agents.antigravity._project_for_folder", side_effect=[None, "native-a", "native-a"]) as lookup:
            def activate():
                return next(m for m in self.request(url, {})["members"] if m["runner"] == "gemini")
            self.assertIsNone(activate()["native_project_error"])
            restored = activate()
            self.assertEqual(restored["native_project_id"], "native-a")
            self.assertIsNone(restored["native_project_error"])
            self.assertEqual(activate()["native_project_id"], "native-a")
            prepare.assert_not_called()
            self.assertEqual([call.args for call in lookup.call_args_list], [(work, None), (work, None), (work, "native-a")])
        self.assertFalse(self.calls)

    def test_login_pauses_only_the_next_speaker_and_resumes_the_same_handoff(self):
        statuses = {"gemini": "configured", "claude": "needs_login", "gpt": "unknown"}
        with patch("backend.agents.runner_catalog.login_status", side_effect=statuses.__getitem__):
            self.send("只讨论。请设计退款接口")
            first = self.wait_idle()
            self.assertEqual(first["room"]["phase"], "paused")
            self.assertEqual([call[0] for call in self.calls], ["gemini"])
            blocked = first["runs"][-1]
            self.assertIn("登录", blocked["error"])
            statuses["claude"] = "logged_in"
            self.send("继续")
            finished = self.wait_idle()
            self.assertEqual(finished["room"]["phase"], "ready")
            resumed = next(r for r in finished["runs"] if r["id"] > blocked["id"])
            self.assertEqual((resumed["role"], resumed["source_id"], resumed["chat_id"]),
                             (blocked["role"], blocked["source_id"], blocked["chat_id"]))
            self.assertEqual([c[0] for c in self.calls], ["gemini", "claude", "gemini"])

    def test_login_start_is_shared_by_profiles_and_requires_fresh_credentials(self):
        profile = self.request("/api/agents", {"name": "审查员", "runner": "claude"})
        status = "needs_login"
        release = threading.Event()
        def sign_in(actor, **kwargs):
            self.assertEqual(actor, "claude")
            release.wait(5)

        with patch("backend.agents.runner_catalog.login_status", side_effect=lambda a: status), \
             patch("backend.agents.runner_catalog.run_login", side_effect=sign_in) as launch:
            route = "/api/agents/claude/login"
            try:
                self.assertFalse(self.request(route)["login_pending"])
                launch.assert_not_called()
                with ThreadPoolExecutor(2) as pool:
                    pending = list(pool.map(lambda aid: self.request(f"/api/agents/{aid}/login", {}),
                                            ("claude", profile["id"])))
                self.assertTrue(all(item["login_pending"] for item in pending))
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args, ("claude",))
                self.assertEqual(pending[0]["login_input"]["attempt_id"], pending[1]["login_input"]["attempt_id"])
            finally:
                release.set()
            self.wait_until(lambda _: not self.request(route)["login_pending"])
            self.assertEqual(self.request(route)["login"], "needs_login")
            status = "logged_in"
            self.assertEqual(self.request(route)["login"], "logged_in")
            catalog = self.request("/api/agents")["runners"]
            self.assertEqual(next(r["login"] for r in catalog if r["runner"] == "claude"), status)
            self.assertFalse(self.calls)

    def test_unconfirmed_backend_login_takes_no_baseline_before_the_user_returns(self):
        statuses = {"gemini": "configured", "claude": "logged_in", "gpt": "unknown"}
        self.scope = "BACKEND"
        with patch("backend.agents.runner_catalog.login_status", side_effect=statuses.__getitem__):
            self.send("设计退款接口并实现")
            paused = self.wait_idle()
            run = paused["runs"][-1]
            self.assertEqual((run["actor"], paused["room"]["phase"]), ("gpt", "paused"))
            with self.service.tx() as db:
                baseline = db.execute("SELECT baseline FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
            self.assertIsNone(baseline)
            work = self.service.workspace(self.room)
            (work / "user-note.txt").write_text("added during sign-in", encoding="utf8")
            statuses["gpt"] = "logged_in"
            self.send("继续")
            self.assertEqual(self.wait_idle()["room"]["phase"], "done")

    def test_login_rejects_unknown_agent_missing_cli_and_external_arguments(self):
        with patch("backend.agents.runner_catalog.login_status", return_value="missing"), \
             patch("backend.agents.runner_catalog.run_login") as launch:
            for path, body, code in (("missing", {}, 404), ("gemini", {}, 409),
                                     ("gpt", {"url": "https://example.org/"}, 400)):
                with self.assertRaises(HTTPError) as err:
                    self.request(f"/api/agents/{path}/login", body)
                self.assertEqual(err.exception.code, code)
                err.exception.close()
            launch.assert_not_called()

    def test_google_credentials_survive_a_cli_access_failure_and_recheck_skips_oauth(self):
        status = "needs_login"
        def authorize(actor, **kwargs):
            nonlocal status
            status = "logged_in"
            raise ValueError("private native diagnostic")

        route = "/api/agents/gemini/login"
        with patch("backend.agents.runner_catalog.login_status", side_effect=lambda actor: status), \
             patch("backend.agents.runner_catalog.run_login", side_effect=authorize) as oauth, \
             patch("backend.agents.runner_catalog.gemini_access", side_effect=[("blocked", "UNSUPPORTED_CLIENT"), ("ready", None)]):
            self.request(route, {})
            self.wait_until(lambda _: not self.request(route)["login_pending"])
            self.wait_until(lambda _: self.request(route).get("cli_status") != "checking")
            info = self.request(route)
            self.assertEqual(info["login"], "logged_in")
            self.assertIsNone(info["login_error"])
            self.assertEqual((info["cli_status"], info["cli_detail"]), ("blocked", "UNSUPPORTED_CLIENT"))
            self.send("讨论退款接口")
            self.assertIn("UNSUPPORTED_CLIENT", self.wait_idle()["runs"][-1]["error"])
            self.assertFalse(self.calls)
            self.request("/api/agents/gemini/check", {})
            self.wait_until(lambda _: self.request(route)["cli_status"] == "ready")
            self.assertEqual(oauth.call_count, 1)

    def test_failed_login_can_be_retried_without_leaking_native_diagnostics(self):
        status = "needs_login"
        def retry(actor, **kwargs):
            nonlocal status
            status = "logged_in"

        route = "/api/agents/claude/login"
        with patch("backend.agents.runner_catalog.login_status", side_effect=lambda actor: status), \
             patch("backend.agents.runner_catalog.run_login", side_effect=ValueError("sensitive-fixture")) as native:
            self.request(route, {})
            self.wait_until(lambda _: bool(self.request(route)["login_error"]))
            self.assertNotIn("sensitive-fixture", str(self.request(route)))
            native.side_effect = retry
            self.request(route, {})
            self.wait_until(lambda _: not self.request(route)["login_pending"])
            self.assertEqual(self.request(route)["login"], "logged_in")
            self.assertIsNone(self.request(route)["login_error"])
            self.assertEqual(native.call_count, 2)

    def test_gemini_access_pause_preserves_old_binding_until_api_key_is_configured(self):
        statuses = {"gemini": "logged_in", "claude": "needs_login", "gpt": "configured"}
        error = "Google 已确认登录。当前个人账号档位无法使用 Gemini CLI（UNSUPPORTED_CLIENT）。"
        old_hint = "核对结果后输入「继续」恢复；会话失效时可先输入「重建会话」。"
        with patch("backend.agents.runner_catalog.login_status", side_effect=statuses.__getitem__), \
             patch("backend.agents.drivers.gemini_auth_method", return_value="gemini-api-key"), \
             patch("backend.agents.runner_catalog.gemini_access", return_value=("blocked", error)):
            with self.service.tx() as db:
                db.execute("UPDATE chats SET native='original-gemini' WHERE room_id=? AND actor='gemini'", (self.room,))
            self.send("讨论退款接口")
            first = self.wait_idle()
            run = first["runs"][-1]
            self.assertNotIn("重建会话", first["events"][-1]["text"])
            self.assertIn("API Key", first["events"][-1]["text"])
            with self.service.tx() as db:  # Replay a persisted event from the previous version.
                db.execute("UPDATE events SET text=? WHERE run_id=? AND kind='error'", (error + " " + old_hint, run["id"]))
            legacy = self.request(f"/api/chats/{self.room}")
            self.assertTrue(legacy["chat"]["awaiting_gemini_access"])
            self.assertNotIn("重建会话", legacy["events"][-1]["text"])
            for message in ("继续", "重建会话", "重新讨论", "补充边界条件"):
                self.send(message)
                paused = self.wait_idle()
                self.assertIn("API Key", paused["events"][-1]["text"])
                self.assertEqual(paused["chats"], first["chats"])
                self.assertEqual(len(paused["runs"]), 1)
            key = "private-test-key"
            def configure(value):
                self.assertEqual(value, key)
                statuses["gemini"] = "configured"
            with patch("backend.agents.runner_catalog.configure_gemini_api_key", side_effect=configure):
                configured = self.request("/api/agents/gemini/api-key", {"api_key": key})
            self.assertEqual(configured["login"], "configured")
            self.assertNotIn(key, str(configured))
            self.assertFalse(self.snapshot()["room"]["awaiting_gemini_access"])
            self.send("还有一条补充")
            self.assertIn("认证已就绪", self.snapshot()["events"][-1]["text"])
            self.assertFalse(self.calls)
            self.send("继续")
            resumed = self.wait_idle()
            self.assertEqual(self.calls[0][3], "original-gemini")
            self.assertEqual((resumed["runs"][1]["source_id"], resumed["runs"][1]["chat_id"]),
                             (run["source_id"], run["chat_id"]))
            self.assertNotIn(key, str(resumed))

    def test_gemini_connections_resume_their_own_native_chats_across_restart(self):
        panel = "/api/agents/gemini/connection"
        account = dict(fixture_runner_info("gemini"), login="logged_in", path="agy",
                       model_source="antigravity", cli_status="ready", cli_detail="五小时额度剩余 80%",
                       models={"gemini-fixture": {"medium": "medium"}}, default_model="gemini-fixture-medium")
        def speak(*args, **kwargs):
            if kwargs:
                self.assertEqual(kwargs["settings"]["connection_mode"], "account")
            return self.runner(*args)
        self.service.runner = speak
        self.intake_answer = "收到本轮补充。"
        with patch("backend.agents.antigravity.inspect", return_value=account), patch("backend.agents.drivers.gemini_auth_method", return_value="gemini-api-key"):
            self.send("第一条公开发言")
            self.wait_idle()
            old_id = self.request(f"/api/chats/{self.room}/members/gemini")["native_session_id"]
            selected = self.request(panel, {"mode": "account"})
            self.assertEqual((selected["connection_mode"], selected["cli_status"]), ("account", "ready"))
            self.assertIsNone(self.request(f"/api/chats/{self.room}/members/gemini")["native_session_id"])
            self.send("第二条公开发言")
            run = self.wait_idle()["runs"][-1]
            self.assertEqual(self.request(f"/api/runs/{run['id']}")["native_client"], "antigravity")
            account_id = self.request(f"/api/chats/{self.room}/members/gemini")["native_session_id"]
            self.assertNotEqual(account_id, old_id)
            self.assertIn("第一条公开发言", self.calls[-1][2])
            self.assertIsNone(self.calls[-1][3])
            self.stop_server()
            self.start_server()
            self.service.runner = speak
            self.assertEqual(self.request("/api/agents/gemini/login")["connection_mode"], "account")
            self.block_role = "intake"
            self.release.clear()
            self.send("检查原生续聊")
            self.assertTrue(self.entered.wait(4))
            with self.assertRaises(HTTPError) as busy:
                self.request(panel, {"mode": "api_key"})
            self.assertEqual(busy.exception.code, 409)
            self.release.set()
            self.wait_idle()
            self.assertEqual(self.calls[-1][3], account_id)
            self.request(panel, {"mode": "api_key"})
            self.send("在原 Key 会话继续")
            self.wait_idle()
            self.assertEqual(self.calls[-1][3], old_id)
            self.request(panel, {"mode": "account"})
            self.assertEqual(self.request(f"/api/chats/{self.room}/members/gemini")["native_session_id"], account_id)

    def test_account_quota_pause_waits_for_account_and_never_falls_back_to_key(self):
        account = dict(fixture_runner_info("gemini"), login="logged_in", model_source="antigravity",
                       cli_status="blocked", cli_detail="五小时额度剩余 0%", models={})
        with patch("backend.agents.antigravity.inspect", return_value=account), \
             patch("backend.agents.antigravity.quota", return_value=("logged_in", "ready", "五小时额度剩余 80%")) as quota, \
             patch("backend.agents.runner_catalog.gemini_access", side_effect=AssertionError("used old Code Assist")):
            self.request("/api/agents/gemini/connection", {"mode": "account"})
            self.send("测试账号额度")
            initial = self.wait_idle()
            self.assertTrue(initial["room"]["awaiting_gemini_access"])
            self.send("继续")
            self.assertEqual(len(self.snapshot()["runs"]), 1)
            self.assertFalse(self.calls)
            with patch("backend.agents.runner_catalog.configure_gemini_api_key", side_effect=ValueError("Key 无效")), self.assertRaises(HTTPError):
                self.request("/api/agents/gemini/api-key", {"api_key": "invalid"})
            self.assertEqual(self.request("/api/agents/gemini/check", {})["connection_mode"], "account")
            quota.assert_called_once()
            self.assertFalse(self.snapshot()["room"]["awaiting_gemini_access"])
            self.service.runner = lambda *args, **kwargs: ("已恢复。", "account-session")
            self.send("继续")
            retried = self.wait_idle()["runs"][-1]
            self.assertEqual((retried["status"], retried["source_id"]), ("completed", initial["runs"][0]["source_id"]))

    def test_google_account_login_failure_and_retry_follow_the_selected_client(self):
        account = dict(fixture_runner_info("gemini"), login="needs_login", model_source="antigravity",
                       cli_status="unchecked", cli_detail="请登录", models={})
        route = "/api/agents/gemini/login"
        with patch("backend.agents.antigravity.inspect", return_value=account), \
             patch("backend.agents.antigravity.quota", return_value=("needs_login", "unchecked", "请登录")) as quota, \
             patch("backend.agents.runner_catalog.run_login", side_effect=RuntimeError("cancelled")) as login:
            self.request("/api/agents/gemini/connection", {"mode": "account"})
            self.assertEqual(self.request(route)["login"], "needs_login")
            self.request(route, {})
            self.wait_until(lambda _: not self.request(route)["login_pending"])
            self.assertTrue(self.request(route)["login_error"])
            login.assert_called_once()
            self.assertEqual(login.call_args.args, ("gemini",))
            self.assertTrue(login.call_args.kwargs["account"])
            quota.return_value = ("logged_in", "ready", "五小时额度剩余 90%")
            external = self.request("/api/agents/gemini/check", {})
            self.assertEqual((external["login"], external["login_error"]), ("logged_in", None))
            login.side_effect = None
            self.request(route, {})
            self.wait_until(lambda _: not self.request(route)["login_pending"])
            current = self.request(route)
            self.assertEqual((current["login"], current["cli_status"], current["login_error"]), ("logged_in", "ready", None))

    def test_login_scans_models_once_and_logout_removes_them(self):
        route = "/api/agents/claude"
        available = {"opus[1m]": {"max": "max", "xhigh": "xhigh"}}
        with patch("backend.agents.runner_catalog.login_status", return_value="needs_login") as auth, \
             patch("backend.agents.runner_catalog.scan_models", return_value=("claude", available)) as scan, \
             patch("backend.agents.runner_catalog.run_login", side_effect=lambda actor, **kw: setattr(auth, "return_value", "logged_in")):
            self.request(route + "/login")
            self.assertEqual(self.request(route + "/models")["models"], [])
            scan.assert_not_called()
            self.request(route + "/login", {})
            self.wait_until(lambda _: not self.request(route + "/login")["login_pending"])
            catalog = self.request(route + "/models")
            self.assertEqual(catalog["models"], [{"id": "opus[1m]", "efforts": ["auto", "xhigh", "max"]}])
            self.request(f"/api/chats/{self.room}/members/claude", {"model": "opus[1m]", "effort": "xhigh"}, "PATCH")
            self.request(route + "/login")
            scan.assert_called_once_with("claude")
            scan.return_value = ("unavailable", {})
            self.request(route + "/check", {})
            self.assertEqual(self.request(route + "/models")["status"], "unavailable")
            auth.return_value = "needs_login"
            self.request(route + "/login")
            self.assertEqual(self.request(route + "/models")["status"], "needs_login")

    def test_saved_quota_variant_displays_and_dispatches_as_model_and_effort(self):
        model = "gemini-fixture"
        account = dict(fixture_runner_info("gemini"), model_source="antigravity", login="logged_in", cli_status="ready",
                       cli_detail="", models={model: {"medium": "medium", "high": "high"}}, default_model=model + "-high")
        with patch("backend.agents.antigravity.inspect", return_value=account):
            self.request("/api/agents/gemini/connection", {"mode": "account"})
        with self.service.tx() as db:
            db.execute("INSERT INTO chat_settings VALUES (?, 'gemini', ?)",
                       (self.room, json.dumps({"model": model + "-medium", "effort": "auto"})))
        path = f"/api/chats/{self.room}/members/gemini"
        current = self.request(path)
        self.assertEqual(current["overrides"], {"model": model, "effort": "medium"})
        sent = []
        def speak(*args, settings):
            sent.append((settings["model"], settings["native_effort"]))
            return "请继续。", "session"
        self.service.runner = speak
        self.send("你好")
        self.wait_idle()
        self.assertEqual(sent, [(model, "medium")])
        current = self.request(path, {"effort": "auto"}, "PATCH")
        self.assertEqual(current["overrides"], {"model": model, "effort": "auto"})
        self.send("你好")
        self.wait_idle()
        self.assertEqual(sent[-1], (model, None))

    def test_claude_checks_the_saved_short_alias_without_changing_its_context(self):
        with self.service.tx() as db:
            db.execute("INSERT INTO chat_settings VALUES (?, 'claude', ?)",
                       (self.room, json.dumps({"model": "opus", "effort": "high"})))
        listed = {"opus[1m]": {"high": "high", "max": "max"}, "sonnet[1m]": {}}
        def scan(actor, *, selected=None):
            return "claude", (listed.copy() if not selected else {"opus": {"high": "high"}})
        with patch("backend.agents.runner_catalog.scan_models", side_effect=scan) as probe:
            self.request("/api/agents/claude/check", {})
            rows = {m["id"]: m["efforts"] for m in self.request("/api/agents/claude/models")["models"]}
            self.assertEqual(rows.get("opus"), ["auto", "high"])
            self.assertNotIn("sonnet", rows)
            self.assertEqual(probe.call_count, 2)
            probe.assert_called_with("claude", selected="opus")
            saved = self.request(f"/api/chats/{self.room}/members/claude")["settings"]
            self.assertEqual((saved["model"], saved["effort"]), ("opus", "high"))

    def test_newly_authenticated_account_can_speak_before_native_login_exits(self):
        statuses = {"gemini": "needs_login", "claude": "needs_login", "gpt": "configured"}
        signed_in, release = threading.Event(), threading.Event()
        def wait_for_console(actor, **kwargs):
            statuses[actor] = "logged_in"
            signed_in.set()
            release.wait(8)

        route = "/api/agents/gemini/login"
        with patch("backend.agents.runner_catalog.login_status", side_effect=statuses.__getitem__), \
             patch("backend.agents.runner_catalog.run_login", side_effect=wait_for_console), \
             patch("backend.agents.runner_catalog.gemini_access", return_value=("ready", None)):
            try:
                self.request(route, {})
                self.assertTrue(signed_in.wait(3))
                self.send("讨论退款接口")
                self.wait_idle()
                self.assertEqual([c[0] for c in self.calls], ["gemini"])
            finally:
                release.set()
            self.wait_until(lambda _: not self.request(route)["login_pending"])
            release.clear()
            try:
                self.request(route, {})  # The old account must not speak while it is being replaced.
                self.room = self.request("/api/rooms", {})["id"]
                self.send("继续讨论退款接口")
                self.assertIn("正在完成原生登录", self.wait_idle()["runs"][-1]["error"])
                self.assertEqual(len(self.calls), 1)
            finally:
                release.set()
            self.wait_until(lambda _: not self.request(route)["login_pending"])

    def test_discovery_finishing_late_preserves_a_newer_login_check(self):
        started, release = threading.Event(), threading.Event()
        def older_scan(actor):
            started.set()
            release.wait(4)
            return dict(fixture_runner_info(actor), login="needs_login")

        with patch("backend.agents.runner_catalog.inspect_runner", side_effect=older_scan), \
             patch("backend.agents.runner_catalog.login_status", return_value="logged_in"), ThreadPoolExecutor(1) as pool:
            scan = pool.submit(self.service.workbench.refresh_catalog, "claude")
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.request("/api/agents/claude/login")["login"], "logged_in")
            finally:
                release.set()
            scan.result()
            runners = self.request("/api/agents")["runners"]
            self.assertEqual(next(r["login"] for r in runners if r["runner"] == "claude"), "logged_in")

    def test_project_can_retry_git_initialization_using_the_same_index(self):
        with patch("backend.projects.project_sync.initial_commit", side_effect=ValueError("Git unavailable")):
            project = self.request("/api/projects", {"name": "重试项目"})
        self.assertTrue(project["git_pending"])
        self.assertEqual(project["git_error"], "Git unavailable")
        result = self.request(f"/api/projects/{project['id']}/sync", {})
        self.assertEqual(result["path"], project["path"])
        self.assertFalse(result["git_pending"])
        self.assertIsNone(result["git_error"])

    def test_migrates_preproject_room_without_replacing_history(self):
        self.intake_answer = "保留历史"
        self.send("旧题目")
        prior = self.wait_idle()
        self.stop_server()
        with closing(sqlite3.connect(self.root / "rooms.sqlite")) as db, db:
            db.execute("DROP INDEX project_rooms")
            db.execute("ALTER TABLE rooms DROP COLUMN project_id")
            db.execute("DROP TABLE projects")
            db.execute("DROP TABLE project_members")
        self.start_server()
        now = self.snapshot()
        pid = now["room"]["project_id"]
        with self.service.condition:
            self.assertEqual([r[2] for r in self.service.db.execute("PRAGMA index_info(project_rooms)")], ["project_id"])
        self.assertEqual(now["room"]["workspace"], prior["room"]["workspace"])
        self.assertEqual(now["events"], prior["events"])
        self.assertEqual(now["chats"], prior["chats"])
        self.assertEqual(self.request(f"/api/projects/{pid}/chats")["chats"][0]["id"], self.room)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.snapshot()["room"]["project_id"], pid)

    def test_new_backend_chat_receives_contract_and_selected_old_reference(self):
        self.intake_answer = "要引用的约束 order-124"
        self.send("只讨论。设计接口")
        ref = next(e["id"] for e in self.wait_idle()["events"] if e["kind"] == "message")
        self.intake_answer = "请评议接口。\n[[PLAN_READY]]"
        self.send(f"按 #{ref} 验收后端")
        ready = self.wait_idle()
        self.send("新聊天 GPT 实现")
        self.send("开始开发")
        self.wait_idle()
        backend = next(c for c in self.calls if c[1] == "backend")
        payload = json.loads(backend[2].splitlines()[-1])
        delivered = {m["id"]: m["text"] for m in payload["messages"]}
        self.assertIsNone(backend[3])
        self.assertIn("contract-21cH", delivered[ready["room"]["contract_id"]])
        self.assertEqual(delivered[ref], "要引用的约束 order-124")
        self.assertNotIn("critique-9Q4m", backend[2])

    def test_new_chat_context_and_selecting_original_native_chat(self):
        self.intake_answer = "旧对话的话题 secret-old-42"
        self.send("当前任务 initial-task")
        original = self.wait_idle()["chats"]
        first_id = next(c["native"] for c in original if c["actor"] == "gemini")
        self.send("新聊天 Gemini 实验")
        self.intake_answer = "新聊天回答"
        self.send("继续当前任务")
        self.wait_idle()
        self.assertIsNone(self.calls[-1][3])
        self.assertIn("initial-task", self.calls[-1][2])
        self.assertNotIn("secret-old-42", self.calls[-1][2])
        self.send("切换聊天 Gemini 初始")
        self.send("看看原先的讨论")
        self.wait_idle()
        self.assertEqual(self.calls[-1][3], first_id)

    def test_upgrade_keeps_legacy_cli_histories_and_paths(self):
        self.stop_server()
        with closing(sqlite3.connect(self.root / "rooms.sqlite")) as db, db:
            db.execute("DROP TABLE chats")
            db.execute("ALTER TABLE rooms DROP COLUMN project_dir")
            db.execute("DROP INDEX project_rooms")
            db.execute("ALTER TABLE rooms DROP COLUMN project_id")
            db.execute("DROP TABLE project_members")
            db.execute("DROP TABLE projects")
            db.executemany(
                "INSERT INTO sessions VALUES(?,?,?)",
                [
                    (self.room, actor, actor + "-original")
                    for actor in ("claude", "gpt", "gemini")
                ],
            )
        self.start_server()
        room = self.snapshot()
        common = self.root.resolve() / "workspaces" / self.room
        self.assertEqual(Path(room["room"]["workspace"]), common)
        selected = {c["actor"]: c["native"] for c in room["chats"] if c["active"]}
        self.assertEqual(
            selected,
            {"gemini": None, "claude": "claude-original", "gpt": "gpt-original"},
        )
        self.send("切换聊天 Gemini 迁移前")
        chat = next(
            c
            for c in self.snapshot()["chats"]
            if c["active"] and c["actor"] == "gemini"
        )
        self.assertEqual(chat["native"], "gemini-original")
        self.assertEqual(
            Path(chat["legacy_dir"]),
            self.root.resolve() / "participants" / self.room / "gemini",
        )
        legacy = Path(chat["legacy_dir"])
        legacy.mkdir(parents=True)
        (common / "AGENTS.md").write_text("shared-before-migration", "utf8")
        self.request(
            f"/api/chats/{self.room}/members/gemini",
            {"model": "gemini-2.5-pro", "effort": "low"},
            "PATCH",
        )
        received = []

        def reply(actor, role, prompt, native, cwd, callback, cancel, **options):
            received.append((prompt, native, cwd))
            return "已续聊", native

        self.service.runner = reply
        self.send("继续旧题目")
        self.wait_idle()
        prompt, native, cwd = received[0]
        self.assertIn("shared-before-migration", prompt)
        self.assertEqual((native, cwd), ("gemini-original", legacy))
        presets = json.loads((legacy / ".gemini/settings.json").read_text("utf8"))["modelConfigs"][
            "customAliases"
        ]
        self.assertIn("workbench-gemini-2.5-pro-1024", presets)

    def test_failed_first_turn_preserves_announced_session_for_retry(self):
        session_id = str(uuid.uuid4())

        def fails_after_init(actor, role, prompt, native, cwd, callback, cancel):
            callback("session", session_id)
            raise RuntimeError("CLI stopped after init")

        self.service.runner = fails_after_init
        self.send("设计订单接口")
        failed = self.wait_idle()
        self.assertEqual(failed["runs"][-1]["status"], "failed")
        self.service.runner = self.runner
        self.send("继续")
        self.wait_idle()
        self.assertEqual(self.calls[0][3], session_id)

    def test_paused_review_without_scope_cannot_dispatch_backend(self):
        self.fail_role = "review"
        self.send("实现订单接口")
        self.assertEqual(self.wait_idle()["room"]["phase"], "paused")
        with self.service.tx() as db:
            db.execute("UPDATE rooms SET scope=NULL WHERE id=?", (self.room,))
        count = len(self.calls)
        self.send("修改后端")
        self.assertEqual(self.wait_idle()["room"]["phase"], "paused")
        self.assertEqual(len(self.calls), count)

    def test_user_can_resume_interrupted_review(self):
        self.block_role = "review"
        self.scope = "BACKEND"
        self.send("实现后端")
        self.assertTrue(self.entered.wait(5))
        self.send("暂停")
        self.release.set()
        self.assertEqual(self.wait_idle()["runs"][-1]["status"], "interrupted")
        self.send("继续")
        finished = self.wait_idle()
        self.assertEqual(finished["room"]["phase"], "done")
        self.assertEqual([r["role"] for r in finished["runs"][-2:]], ["review", "review"])

    def test_upgrade_preserves_existing_review_rejection(self):
        self.review_rejections = 2
        self.send("实现后端接口")
        self.assertEqual(self.wait_idle()["room"]["phase"], "paused")
        self.stop_server()
        with closing(sqlite3.connect(self.root / "rooms.sqlite")) as db, db:
            db.execute("ALTER TABLE runs DROP COLUMN review_action_required")
        self.start_server()
        count = len(self.calls)
        self.send("继续")
        self.assertEqual(self.wait_idle()["room"]["phase"], "paused")
        self.assertEqual(len(self.calls), count)

    def test_intake_stays_with_gemini_and_new_room_has_fresh_context(self):
        self.intake_answer = "搜索范围有哪些？"
        self.send("在第一个房间讨论 alias-rm-A。")
        self.wait_until(lambda s: self.has_event(s, "message", "搜索范围有哪些"))
        self.send("只搜索标题。")
        self.wait_until(lambda s: len([e for e in s["events"] if e["kind"] == "message"]) == 2)
        self.assertEqual([(c[0], c[1]) for c in self.calls], [
            ("gemini", "intake"), ("gemini", "intake")
        ])
        self.assertEqual(self.calls[1][3], "native-gemini-1")
        self.room = self.request("/api/rooms", {})["id"]
        self.send("换个题目 alias-rm-B。")
        new = self.wait_until(lambda s: self.has_event(s, "message", "搜索范围有哪些"))
        self.assertIsNone(self.calls[-1][3])
        self.assertNotIn("alias-rm-A", self.calls[-1][2])
        self.assertFalse(self.has_event(new, "user", "alias-rm-A"))

    def test_explicit_session_rebuild_is_scoped_and_does_not_dispatch(self):
        self.fail_role = "synthesis"
        self.send("只讨论。先与 Claude 评议，最后回到 Gemini。")
        paused = self.wait_idle()
        self.assertEqual(paused["room"]["phase"], "paused")
        self.assertTrue(self.calls[-1][3])
        prior_runs = len(paused["runs"])
        self.send("重建会话")
        reset = self.wait_idle()
        self.assertEqual(reset["room"]["phase"], "paused")
        self.assertEqual(len(reset["runs"]), prior_runs)
        self.fail_role = None
        self.send("继续")
        ready = self.wait_idle()
        self.assertEqual(ready["room"]["phase"], "ready")
        self.assertIsNone(self.calls[-1][3])
        self.send("开始答辩")
        self.wait_idle()
        self.assertEqual(self.calls[-2][1], "debate")
        self.assertEqual(self.calls[-2][3], "native-claude-2")

    def test_classic_seats_receive_public_coordination_and_task_receipt(self):
        path = f"/api/chats/{self.room}/coordination"
        self.request(path, {"action": "settings", "enabled": True, "coordinator": "gpt"})
        self.request(path, {"action": "create_task", "title": "核对交付", "owner": "gpt"})
        self.scripted_replies = ['[[COORDINATE {"action":"list_tasks"}]]']
        self.send("只讨论，设计订单接口")
        self.wait_idle()
        self.assertIn("COORDINATE", self.calls[0][2])
        self.assertEqual(self.calls[1][:2], self.calls[0][:2])
        self.assertIn("核对交付", self.calls[1][2])

    def test_classic_codex_auth_checked_once_across_history_receipts(self):
        self.scope = "BACKEND"
        self.send("只讨论，设计订单接口")
        ready = self.wait_idle()
        self.assertEqual(ready["room"]["phase"], "ready")
        self.scripted_replies = ["[[LIST_MESSAGES 1]]", f"[[READ_MESSAGE {ready['room']['contract_id']} 1]]"]
        with patch.object(self.service.workbench, "turn_login", wraps=self.service.workbench.turn_login) as login:
            self.send("开始开发")
            self.assertEqual(self.wait_idle()["room"]["phase"], "done")
        self.assertEqual(sum(c.args == ("gpt",) for c in login.call_args_list), 1)
        self.assertEqual(sum(actor == "gpt" and role == "backend" for actor, role, *_ in self.calls), 3)

    def test_old_disk_attachments_keep_ids_privacy_and_recover_after_restart(self):
        pid = self.snapshot()["room"]["project_id"]
        lib = f"/api/projects/{pid}/file-library"
        folder = self.root / "attachments" / self.room
        folder.mkdir(parents=True)
        files = []
        self.stop_server()
        try:
            with closing(sqlite3.connect(self.root / "rooms.sqlite")) as db, db:
                db.executescript("""
                    DROP TABLE attachment_chunks;
                    DROP TABLE attachment_events;
                    DROP TABLE attachment_deliveries;
                    DROP TABLE attachments;
                    CREATE TABLE attachments(id TEXT PRIMARY KEY,room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
                        name TEXT,mime TEXT,size INTEGER,sha256 TEXT,bound_event INTEGER);
                    CREATE TABLE attachment_deliveries(run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
                        attachment_id TEXT REFERENCES attachments(id) ON DELETE CASCADE,event_id INTEGER,status TEXT,
                        PRIMARY KEY(run_id,attachment_id));
                """)
                for name, visibility in (("public.gif","public"), ("private.gif","private"), ("recover.gif","public")):
                    fid, raw = uuid.uuid4().hex, ("GIF89a" + name).encode()
                    meta = dict(id=fid, name=name, mime="image/gif", size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
                    seq = db.execute("INSERT INTO events(room_id,kind,actor,text,visibility,targets,attachments) "
                                     "VALUES(?,'user','user','',?,?,?)", (self.room, visibility,
                                     '["gpt"]' if visibility == "private" else '[]', json.dumps([meta]))).lastrowid
                    db.execute("INSERT INTO attachments VALUES(?,?,?,?,?,?,?)",
                               (fid, self.room, name, meta["mime"], len(raw), meta["sha256"], seq))
                    (folder / fid).write_bytes(b"corrupt" if name == "recover.gif" else raw)
                    files.append((fid, raw, seq))
        finally:
            self.start_server()
        public, private, recover = files
        self.assertCountEqual([x["id"] for x in self.request(lib + "/files")["files"]], [public[0], recover[0]])
        (folder / public[0]).unlink()
        self.assertEqual(self.browser.open(self.base_url + lib + "/files/" + public[0]).read(), public[1])

        with self.assertRaises(HTTPError) as denied:
            self.request(lib + "/files/" + private[0])
        self.assertEqual(denied.exception.code, 404)
        private_url = self.base_url + f"/api/chats/{self.room}/attachments/{private[0]}?event_id={private[2]}&participant=gpt"
        self.assertEqual(self.browser.open(private_url).read(), private[1])
        with self.assertRaises(HTTPError) as unavailable:
            self.request(lib + "/files/" + recover[0])
        self.assertEqual(unavailable.exception.code, 410)
        (folder / recover[0]).write_bytes(recover[1])
        grant = dict(mode="selected", seats=[dict(chat_id=self.room, participant_id="gpt")])
        self.request(lib + "/access", grant, method="PATCH")
        self.stop_server()
        self.start_server()
        self.assertEqual(self.request(lib + "/access"), grant)
        self.assertEqual(self.browser.open(self.base_url + lib + "/files/" + recover[0]).read(), recover[1])
        self.assertEqual(self.browser.open(self.base_url + lib + "/files/" + public[0]).read(), public[1])

    def test_external_library_root_and_large_archive_survive_restart(self):
        chosen = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        pid = self.snapshot()["room"]["project_id"]
        lib = f"/api/projects/{pid}/file-library/files"
        self.request("/api/file-library/root", {"path":str(chosen)}, method="PATCH")
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_STORED) as zipped:
            zipped.writestr("data.bin", bytes(range(256)) * (21 * 4096))
        raw = package.getvalue()
        digest = hashlib.sha256(raw).hexdigest()
        req = Request(self.base_url + lib + "?name=sample.zip", data=raw, headers={"Content-Type":"application/zip"})
        with self.browser.open(req, timeout=10) as response:
            item = json.load(response)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.request("/api/file-library/root"), {"path":str(chosen), "available":True})
        offset = 0
        check = hashlib.sha256()
        while offset < len(raw):
            with self.browser.open(self.base_url + lib + "/" + item["id"] + f"?offset={offset}") as response:
                self.assertEqual(response.headers["ETag"], '"' + digest + '"')
                chunk = response.read()
                self.assertGreater(len(chunk), 0)
                self.assertLessEqual(len(chunk), 262144)
                check.update(chunk)
                offset += len(chunk)
                self.assertEqual(int(response.headers["X-Next-Offset"]), offset)
                self.assertEqual(response.headers["X-EOF"], "true" if offset == len(raw) else "false")
        self.assertEqual((item["size"], item["sha256"], check.hexdigest()), (len(raw), digest, digest))

    def test_read_turn_saves_new_native_session_before_followup_failure(self):
        self.scripted_replies = ["[[LIST_MESSAGES 1]]", RuntimeError("second native call failed")]
        self.send("讨论前先查看本房间消息目录。")
        paused = self.wait_idle()
        self.assertEqual(paused["room"]["phase"], "paused")
        self.assertIsNone(self.calls[0][3])
        token = self.calls[1][3]
        self.assertTrue(token)
        self.intake_answer = "恢复后继续讨论。"
        self.send("继续")
        self.wait_idle()
        self.assertEqual(self.calls[2][3], token)

    def test_long_unicode_message_compacts_request_but_keeps_original(self):
        self.intake_answer = "请补充显示条件。"
        long_text = "起点-a1" + "甲乙" * 3600 + "原文中段-77" + "丁戊" * 1850 + "终点-z9"
        self.send(long_text)
        snapshot = self.wait_until(lambda s: self.has_event(s, "message", "显示条件"))
        self.assertTrue(any(
            event["kind"] == "user" and event["text"] == long_text
            for event in snapshot["events"]
        ))
        prompt = self.calls[0][2]
        self.assertIn("起点-a1", prompt)
        self.assertIn("终点-z9", prompt)
        # Push several Unicode messages beyond the context budget. A mid-history
        # detail drops from the reply prompt yet remains readable on the timeline.
        for index in range(1, 7):
            content = f"意见-{index}：" + "甲乙" * 2700 + f"细节-{index}-ok" + "丁戊" * 2700
            self.send(content)
            snapshot = self.wait_until(lambda s: len([e for e in s["events"] if e["kind"] == "message"]) > index)
        self.assertNotIn("细节-1-ok", self.calls[-1][2])
        self.assertTrue(self.has_event(snapshot, "user", "细节-1-ok"))
        source = next(e for e in snapshot["events"] if e["kind"] == "user" and "细节-1-ok" in e["text"])
        first_room = self.room
        self.room = self.request("/api/rooms", {})["id"]
        self.send("外部题目 secret-room-other-12")
        other = self.wait_until(lambda s: self.has_event(s, "message", "显示条件"))
        foreign_id = next(e["id"] for e in other["events"] if e["kind"] == "user")
        self.room = first_room
        self.scripted_replies = [
            "[[LIST_MESSAGES 1]]",
            f"[[READ_MESSAGE {source['id']} 2]]",
            f"[[READ_MESSAGE {foreign_id} 1]]",
            "已核对原文页。",
        ]
        self.send("请回查前面的发言。")
        self.wait_until(lambda s: self.has_event(s, "message", "已核对原文页"))
        first, index_call, page_call, denied_call = self.calls[-4:]
        self.assertEqual(index_call[3], first[3])
        self.assertEqual(first[3], page_call[3])
        self.assertEqual(first[3], denied_call[3])
        index = json.loads(index_call[2].splitlines()[-1])
        self.assertIn(source["id"], [m["id"] for m in index["messages"]])
        self.assertFalse(any(m["id"] == foreign_id for m in index["messages"]))
        page = json.loads(page_call[2].splitlines()[-1])
        self.assertTrue(page["ok"])
        self.assertEqual(page["text"], source["text"][4000:8000])
        self.assertIn("细节-1-ok", page["text"])
        denial = json.loads(denied_call[2].splitlines()[-1])
        self.assertFalse(denial["ok"])
        self.assertNotIn("secret-room-other-12", denied_call[2])
        self.assertNotIn("细节-1-ok", denied_call[2])
        self.assertNotIn("终点-z9", denied_call[2])
        self.assertLess(len(denied_call[2]), 1000)

    def test_crash_after_dispatch_does_not_replay_unknown_action(self):
        crash_root = self.root / "interrupted-instance"
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(target=serve_until_killed, args=(crash_root, sender))
        process.start()
        sender.close()
        original_url = self.base_url
        try:
            self.assertTrue(receiver.poll(8), "Child service did not start")
            event, port = receiver.recv()
            self.assertEqual(event, "port")
            self.base_url = f"http://127.0.0.1:{port}"
            self.room = self.request("/api/rooms", {})["id"]
            chat = f"/api/chats/{self.room}"
            skill = Path(self.snapshot()["room"]["workspace"]) / ".agents/skills/recovery/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("恢复测试技能正文", "utf8")
            rules = [dict(skill_id="project:.agents/recovery", seats=[], stages=[])]
            self.request(chat + "/discussion", {"skill_injections": rules}, method="PATCH")
            self.send("请拟定一份搜索方案。")
            self.assertTrue(receiver.poll(8), "Provider did not receive the turn")
            self.assertEqual(receiver.recv(), ("sent", "intake", True))
        finally:
            process.terminate()
            process.join(timeout=5)
            receiver.close()
            self.base_url = original_url
        self.assertFalse(process.is_alive())
        self.stop_server()
        self.root = crash_root
        self.start_server()
        recovered = self.snapshot()
        self.assertEqual(len(recovered["runs"]), 1)
        self.assertEqual(recovered["room"]["discussion"]["skill_injections"], rules)
        self.assertEqual(recovered["runs"][0]["injected_skill_ids"], [rules[0]["skill_id"]])
        self.assertIn(recovered["runs"][0]["status"], {"interrupted", "unknown"})
        self.assertFalse(self.calls)

    def test_backend_only_deletion_can_pass_review(self):
        self.scope = "BACKEND"
        target = self.service.workspace(self.room) / "obsolete.py"
        target.write_text("old", encoding="utf-8")
        original = self.service.runner
        def runner(actor, role, prompt, session_id, cwd, on_event, cancel):
            if role == "backend":
                target.unlink()
                return "删除废弃代码。\n[[IMPLEMENTED]]", "backend-session"
            if role == "review":
                self.assertFalse(target.exists())
                return "确认删除。\n[[APPROVED]]", "review-session"
            return original(actor, role, prompt, session_id, cwd, on_event, cancel)
        self.service.runner = runner
        self.send("删除废弃后端代码。")
        self.assertEqual(self.wait_idle()["room"]["phase"], "done")

    def review_outputs(self, files, *, tracked=(), change_again=False, switch_session=False):
        from backend.projects.worktree_runs import git

        root = self.service.workspace(self.room)
        git(root, "init", "-q")
        (root / ".gitignore").write_text(".logs/\n.venv*/\n", "utf8")
        reviews = []
        original = self.service.runner

        def runner(actor, role, prompt, session_id, cwd, on_event, cancel, **options):
            if role == "backend":
                for name in files:
                    path = cwd / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("1", "utf8")
                if tracked:
                    git(root, "add", "-f", "--", *tracked)
            if role == "review":
                reviews.append(prompt)
                if switch_session and len(reviews) > 1:
                    return "通过\n[[APPROVED]]", "other-reviewer"
                if len(reviews) == 1 or change_again:
                    for name in files:
                        (cwd / name).write_text(str(1 + len(reviews)), "utf8")
            return original(actor, role, prompt, session_id, cwd, on_event, cancel)

        self.service.runner = runner
        self.send("实现前后端并复测。")
        return self.wait_idle(), reviews

    def test_review_ignores_only_untracked_runtime_logs_and_numbered_virtualenv(self):
        state, reviews = self.review_outputs([".logs/hidden-blur.csv", ".logs/hidden-escape.json",
                                              ".venv312/pyvenv.cfg", ".venv312/Lib/site-packages/x.py"])
        self.assertEqual((state["room"]["phase"], len(reviews)), ("done", 1))
        self.assertNotIn(".venv312/", reviews[0])
        self.assertNotIn("hidden-blur.csv", reviews[0])
        self.assertIn("api.py", reviews[0])

    def test_review_rechecks_changed_reports_once_without_restarting_backend(self):
        state, reviews = self.review_outputs([".logs/hidden-blur.csv", "reports/hidden-exit.json",
                                              "reports/visual/metrics.json"])
        self.assertEqual((state["room"]["phase"], len(reviews)), ("done", 2))
        self.assertIn("reports/visual/metrics.json", reviews[1])
        self.assertIn("reports/hidden-exit.json", reviews[1])
        self.assertNotIn(".logs/", reviews[1])
        self.assertEqual(sum(r["role"] == "backend" for r in state["runs"]), 1)
        self.assertEqual(sum(r["role"] == "review" for r in state["runs"]), 1)
        with self.service.condition:
            hashes = json.loads(self.service.find(self.service.db, self.room)["backend_hashes"])
        self.assertEqual(hashes["reports/hidden-exit.json"], hashlib.sha256(b"2").hexdigest())

    def test_review_still_blocks_code_data_and_tracked_outputs(self):
        protected = [".logs/schema.py", "data/metrics.csv", "api.py", ".logs/tracked.csv", "reports/golden.json"]
        state, reviews = self.review_outputs([".logs/hidden-blur.csv", "reports/metrics.json", *protected],
                                             tracked=protected[-2:])
        self.assertEqual((state["room"]["phase"], len(reviews)), ("paused", 1))
        self.assertTrue(state["runs"][-1]["review_action_required"])
        for name in protected:
            self.assertIn(name, state["runs"][-1]["error"])
        self.assertNotIn("hidden-blur.csv", state["runs"][-1]["error"])

    def test_review_repeated_report_drift_cannot_approve_a_newer_version(self):
        state, reviews = self.review_outputs(["reports/metrics.json"], change_again=True)
        self.assertEqual((state["room"]["phase"], len(reviews)), ("paused", 2))
        self.assertIn("reports/metrics.json", state["runs"][-1]["error"])

    def test_review_existing_manifest_with_ignored_logs(self):
        from backend.projects import review_files

        protected = review_files.protected
        # Simulate the pre-upgrade backend saving all generated files as deliverables.
        with patch.object(review_files, "protected") as old:
            def before_review(*args):
                old.side_effect = protected
                return set(args[1])
            old.side_effect = before_review
            state, reviews = self.review_outputs([".logs/old.csv", "reports/metrics.json"])
        self.assertEqual((state["room"]["phase"], len(reviews)), ("done", 2))

    def test_review_changed_session_cannot_approve_new_report(self):
        state, reviews = self.review_outputs(["reports/metrics.json"], switch_session=True)
        self.assertEqual((state["room"]["phase"], len(reviews)), ("paused", 2))
        self.assertIn("会话", state["runs"][-1]["error"])

    def test_frontend_cannot_finish_after_overwriting_reviewed_backend(self):
        original = self.service.runner
        def runner(actor, role, prompt, session_id, cwd, on_event, cancel):
            if role == "frontend":
                (cwd / "api.py").write_text("unreviewed", encoding="utf-8")
            return original(actor, role, prompt, session_id, cwd, on_event, cancel)
        self.service.runner = runner
        self.send("实现前后端。")
        state = self.wait_idle()
        self.assertEqual(state["room"]["phase"], "paused")
        self.assertIn("已审查", state["runs"][-1]["error"])

    def test_pause_interrupts_only_its_room_and_continue_resumes(self):
        self.intake_answer = "还需要提供哪些筛选条件？"
        self.await_cancel = True
        paused_room = self.room
        self.send("拟定方案 room-slow-62")
        self.assertTrue(self.entered.wait(5), self.snapshot())
        self.room = self.request("/api/rooms", {})["id"]
        other_room = self.room
        self.send("另一个需求 room-fast-93")
        self.assertTrue(self.peer_entered.wait(5), self.snapshot())
        self.room = paused_room
        self.send("暂停")
        paused = self.wait_until(lambda s: any(r["status"] == "interrupted" for r in s["runs"]))
        self.assertEqual(len(paused["runs"]), 1)
        self.assertEqual(paused["room"]["phase"], "paused")
        self.room = other_room
        self.peer_release.set()
        self.wait_until(lambda s: self.has_event(s, "message", "筛选条件"))
        self.send("仅按标题筛选。")
        self.wait_until(lambda s: len([r for r in s["runs"] if r["status"] == "completed"]) == 2)
        self.room = paused_room
        self.send("继续")
        resumed = self.wait_until(lambda s: self.has_event(s, "message", "筛选条件"))
        self.assertEqual([r["status"] for r in resumed["runs"]], ["interrupted", "completed"])
        self.assertEqual([r["role"] for r in resumed["runs"]], ["intake", "intake"])

    def test_open_switch_starts_when_nothing_is_listening(self):
        with socket.socket() as reserved, patch("webbrowser.open") as opened:
            reserved.bind(("127.0.0.1", 0))
            self.assertFalse(room_app.open_existing(reserved.getsockname()[1], self.root))
            opened.assert_not_called()

    def test_open_switch_reuses_only_the_running_workbench_for_this_data_directory(self):
        command = ["main.py", "--open", "--port", str(self.httpd.server_port), "--data"]
        with patch("webbrowser.open", return_value=True) as opened, patch.object(room_app, "RoomService") as service:
            with patch("sys.argv", command + [str(self.root)]):
                room_app.main()
            opened.assert_called_once_with(self.base_url + "/")
            with patch("sys.argv", command + [str(self.root / "other")]):
                with self.assertRaisesRegex(SystemExit, "端口"):
                    room_app.main()
            opened.assert_called_once()
            service.assert_not_called()

    def test_open_switch_launches_after_bind_and_closes_when_interrupted(self):
        for args in ([], ["--open"]):
            with self.subTest(args=args), patch("sys.argv", ["main.py", "--port", "0"] + args), \
                    patch.object(room_app, "RoomService") as service, patch.object(room_app, "make_server") as bind, \
                    patch("webbrowser.open", return_value=True) as opened, patch("builtins.print"):
                server = bind.return_value
                server.serve_forever.side_effect = KeyboardInterrupt
                room_app.main()
                if args:
                    opened.assert_called_once_with(server.workbench_url)
                else:
                    opened.assert_not_called()
                server.server_close.assert_called_once()
                service.return_value.close.assert_called_once()

    def test_view_compression_and_invalid_stream_cursor(self):
        root = self.base_url + "/api/chats/" + self.room
        with self.service.tx() as db:
            room_app.framework.tagged(db, self.room, "user", "user", "文字" * 1500)
        for accept, compressed in (("gzip", True), ("gzip;q=0", False), ("identity", False)):
            with self.subTest(accept=accept), self.browser.open(
                Request(root + "/view", headers={"Accept-Encoding": accept}), timeout=5
            ) as response:
                self.assertEqual(response.headers.get("Content-Encoding") == "gzip", compressed)
                data = response.read()
                payload = json.loads(gzip.decompress(data) if compressed else data)
                self.assertEqual(payload["events"][-1]["text"], "文字" * 1500)
        for path, headers in (("/events?after=" + "9" * 26, {}),
                              ("/participants/gpt/events", {"Last-Event-ID": "-1"})):
            with self.subTest(path=path), self.assertRaises(HTTPError) as exc:
                self.browser.open(Request(root + path, headers=headers), timeout=3).close()
            self.assertEqual(exc.exception.code, 400)

    def test_static_revalidation_tracks_encoding_and_edits_without_caching_chat(self):
        folder = self.root / "test-web"
        (folder / "js").mkdir(parents=True)
        module = folder / "js" / "demo.js"
        first = b"export const value = 'demo';\n" * 300
        module.write_bytes(first)

        def fetch(path, accept="gzip", previous=None):
            headers = {"Accept-Encoding": accept}
            if previous:
                headers["If-None-Match"] = previous
            try:
                response = self.browser.open(Request(self.base_url + path, headers=headers), timeout=5)
            except HTTPError as error:
                if error.code != 304:
                    raise
                response = error
            with response:
                return response.status, response.headers, response.read()

        with patch.object(room_app, "WEB_ROOT", folder):
            status, headers, body = fetch("/js/demo.js")
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-cache")
            self.assertEqual(headers["Vary"], "Accept-Encoding")
            self.assertEqual(headers["Content-Encoding"], "gzip")
            self.assertLess(len(body), len(first))
            self.assertEqual(gzip.decompress(body), first)
            tag = headers["ETag"]
            self.assertTrue(tag)
            status, headers, body = fetch("/demo.js", previous=tag)
            self.assertEqual((status, body, headers["ETag"]), (304, b"", tag))
            status, headers, body = fetch("/demo.js", "gzip;q=0", tag)
            self.assertEqual((status, body), (200, first))
            self.assertNotEqual(headers["ETag"], tag)
            module.write_bytes(first + b"// edit\n")
            status, headers, body = fetch("/demo.js", previous=tag)
            self.assertEqual((status, gzip.decompress(body)), (200, module.read_bytes()))
            self.assertNotEqual(headers["ETag"], tag)
            status, headers, _ = fetch("/api/chats/" + self.room + "/view", previous=tag)
            self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
            self.assertIsNone(headers["ETag"])

    def test_workbench_web_assets_and_project_instructions(self):
        project = self.request(
            "/api/projects", {"name": "界面自检", "instructions": "共享约定正文\n"}
        )
        self.assertEqual(project["instructions"], "共享约定正文\n")
        fetched = self.request(f"/api/projects/{project['id']}")
        self.assertEqual(fetched["instructions"], "共享约定正文\n")
        for path, expected_mime in (
            ("/", "text/html"),
            ("/style.css", "text/css"),
            ("/app.js", "application/javascript"),
            ("/api.js", "application/javascript"),
            ("/chat_sync.js", "application/javascript"),
            ("/state.js", "application/javascript"),
            ("/markdown.js", "application/javascript"),
            ("/hub.js", "application/javascript"),
            ("/inspector.js", "application/javascript"),
            ("/code_view.js", "application/javascript"),
            ("/workflow_canvas.js", "application/javascript"),
            ("/file_preview.js", "application/javascript"),
            ("/library.js", "application/javascript"),
        ):
            with urlopen(f"{self.base_url}{path}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(expected_mime, resp.headers.get("Content-Type", ""))
                body = resp.read()
                self.assertGreater(len(body), 50)
                if path == "/":
                    self.assertIn(b'src="/js/app.js"', body)
                elif path.endswith(".js"):
                    with urlopen(f"{self.base_url}/js{path}") as module:
                        self.assertEqual(module.headers.get_content_type(), expected_mime)
                        self.assertEqual(module.read(), body)
        for blocked in ("/../room_app.py", "/.gitignore"):
            with self.assertRaises(HTTPError) as err:
                urlopen(f"{self.base_url}{blocked}")
            self.assertEqual(err.exception.code, 404)
            err.exception.close()


if __name__ == "__main__":
    unittest.main()
