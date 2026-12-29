"""Exercise the local web app with simulated agents. Requires Node and Playwright."""
import argparse
import json
from pathlib import Path
import subprocess
import threading
import unittest
import uuid

from backend import room_app
from backend.framework import tagged
from tests.test_framework import FrameworkFixture


class WebFixture(FrameworkFixture, unittest.TestCase):
    def run_turn(self, actor, role, prompt, native, cwd, callback, cancel, **options):
        if role == "single" and "审查席位修复验收" in prompt:
            return '实现完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', native or str(uuid.uuid4())
        if role == "review" and "交叉审查验收" in prompt:
            assert "优先交叉审查" in prompt
            if actor == "gpt":
                assert "本次只交回执" in prompt
                return '复核完成\n[[WORKFLOW_RESULT {"outcome":"completed"}]]', native or str(uuid.uuid4())
            assert actor == "gemini" and "复核完成" in prompt
            vote = dict(outcome="approved", completion=dict(reason="核对回执", evidence=["交叉审查通过"],
                                                            remaining=[], unverified=[]))
            return "验收通过\n[[WORKFLOW_RESULT " + json.dumps(vote) + "]]", native or str(uuid.uuid4())
        if role == "backend" and "调整现有分页" in prompt and "暂停插话验收" not in prompt:
            cancel.wait(.4)
        if role == "backend" and "暂停插话验收" in prompt and not getattr(self, "writer_paused", False):
            with callback.steering() as inbox:
                callback("delta", "等待写入中插话")
                for _ in range(300):
                    if cancel.wait(.05):
                        self.writer_paused = True
                        threading.Event().wait(.65)  # Keep the old writer exiting while Enter is pressed.
                        raise InterruptedError("已暂停")
                    if text := inbox.take():
                        assert text == "再加个排序"
                        inbox.settle("accepted")
                        callback("delta", "，收到排序要求")
                raise TimeoutError("未暂停模拟写入")
        if role == "backend" and getattr(self, "writer_paused", False):
            assert prompt.count("分页限制改成十行") == 1
            self.writer_paused = False
        if role == "review" and "占用恢复验收" in prompt:
            self.calls.append((actor, role, prompt, native))
            if actor == "gpt" and sum(a == actor and "占用恢复验收" in p for a, _, p, *_ in self.calls) == 1:
                raise RuntimeError(f"Codex thread/resume 失败：thread {uuid.uuid4()} already has an active writer")
            return '占用恢复通过\n[[WORKFLOW_RESULT {"outcome":"agree","proposal_version":1}]]', native or str(uuid.uuid4())
        if role == "review" and "补充投递验收" in prompt:
            if "接着执行" in prompt:
                assert "checklist.md" not in prompt and "查看清单" not in prompt
                return '带着清单继续\n[[WORKFLOW_RESULT {"outcome":"agree","proposal_version":1}]]', native or str(uuid.uuid4())
            if "checklist.md" in prompt:
                return '带着清单继续\n[[WORKFLOW_RESULT {"outcome":"agree","proposal_version":1}]]', native or str(uuid.uuid4())
            with callback.steering() as inbox:
                callback("delta", "等待补充清单")
                for _ in range(600):
                    if cancel.wait(.05):
                        raise InterruptedError("已暂停")
                    if text := inbox.take():
                        assert "checklist.md" in text
                        inbox.settle("accepted")
                        callback("delta", "，收到清单编号")
                raise TimeoutError("未暂停模拟任务")
        if role == "review" and "画布单线验收" in prompt:
            self.calls.append((actor, role, prompt, native))
            suggestion = dict(outcome="changes_requested", edge_id="fix", reason="建议先改后端")
            return "审查意见\n[[WORKFLOW_RESULT " + json.dumps(suggestion, ensure_ascii=False) + "]]", native or str(uuid.uuid4())
        if role == "review" and "双席终审验收" in prompt:
            self.calls.append((actor, role, prompt, native))
            attempt = sum(a == actor and r == role and "双席终审验收" in p for a, r, p, *_ in self.calls)
            detail = dict(reason=f"{actor} 第 {attempt} 次核对交付清单通过",
                          evidence=[f"{actor} 已验证接口返回 200"], remaining=[f"{actor} 后续补充示例"],
                          unverified=[f"{actor} 未验证离线模式"])
            result = json.dumps(dict(outcome="approved", completion=detail), ensure_ascii=False)
            return "核对完毕\n[[WORKFLOW_RESULT " + result + "]]", native or str(uuid.uuid4())
        if role == "direct" and '"action": "start_workflow"' in prompt and "本次工具回执" in prompt:
            receipt = json.loads(prompt.split("本次工具回执\n")[-1].splitlines()[-1])
            assert receipt["ok"] and receipt["jobs"]
            return receipt["summary"], native
        if role == "direct" and "模拟对接直改验收" in prompt and "本轮允许你直接修改代码" in prompt:
            (cwd / "inline-edit.py").write_text("label = '新标题'", encoding="utf8")
            return "直接修改验收成功", native or str(uuid.uuid4())
        if role == "direct" and "模拟对接派发验收" in prompt:
            assert "start_workflow" in prompt
            return '[[COORDINATE {"action":"start_workflow"}]]', native or str(uuid.uuid4())
        if role == "direct" and "点名插话验收" in prompt:
            with callback.steering() as inbox:
                callback("delta", "正在等点名")
                for expected in ("先看入口", "再看日志"):
                    for _ in range(300):
                        if cancel.wait(.05):
                            raise InterruptedError("已停止点名测试")
                        if text := inbox.take():
                            assert expected in text
                            inbox.settle("accepted")
                            break
                    else:
                        raise TimeoutError("未收到点名插话")
                return "本轮收到两次点名", native or str(uuid.uuid4())
        if role == "direct":
            for index in range(32):
                callback("delta", "正在检查" if index == 0 else "。")
            callback("tool", dict(name="read_file", status="completed", call_id="verify", paths=["README.md"]))
            choice = callback("native_approval", dict(detail="临时项目中的模拟请求", connected=lambda: True,
                                                     options=["允许本次", "拒绝本次"]))
            return f"测试请求已处理，选项 {choice + 1}", native or str(uuid.uuid4())
        return super().run_turn(actor, role, prompt, native, cwd, callback, cancel, **options)

    def seed(self):
        service = self.service
        pid = service.snapshot(self.rid)["room"]["project_id"]
        for name in ("交互原型", "数据分析", "文档中心", "自动化测试"):
            service.create(name)
        service.workbench.group_chats(pid, {"title": "整理接口约定"})
        other = service.workbench.group_chats(pid, {"title": "检查发布清单"})
        with service.tx() as db:
            db.execute("UPDATE projects SET name='协作工作台' WHERE id=?", (pid,))
            db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (other["id"],))
            db.execute("UPDATE rooms SET title='群聊与工作流优化', phase='done' WHERE id=?", (self.rid,))
            for n in range(30):
                actor = ("gemini", "gpt")[n % 2]
                source = tagged(db, self.rid, "user", "user", f"请检查第 {n+1} 组测试的执行结果")
                run = db.execute(
                    "INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?, 'direct',?,'completed',?)",
                    (self.rid, actor, source)).lastrowid
                for j in range(10):
                    db.executemany("INSERT INTO events(room_id,kind,actor,run_id,text) VALUES(?,'delta',?,?,?)",
                                   [(self.rid, actor, run, "正在检查 ") for _ in range(90)])
                    for status in ("started", "completed"):
                        tagged(db, self.rid, "tool", actor, dict(name="read_file", status=status, call_id=str(j),
                                                               paths=[f"tests/case_{j}.py"]), run_id=run)
                tagged(db, self.rid, "message", actor,
                       f"第 {n+1} 组已通过。**10 个用例**覆盖群聊切换、草稿和工具回执。\n\n验证记录见 #{source}。",
                       run_id=run)
        return pid

    def seed_presets(self):
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        for name in ("报表服务", "设计系统", "帮助中心"):
            self.service.create(name)
        self.service.workbench.group_chats(pid, {"title": "移动端筛选器"})
        self.service.workbench.group_chats(pid, {"title": "发布前核对"})
        with self.service.tx() as db:
            db.execute("UPDATE projects SET name='订单中心' WHERE id=?", (pid,))
            db.execute("UPDATE rooms SET title='导出筛选结果为 CSV' WHERE id=?", (self.rid,))
            db.executemany("UPDATE chat_participants SET display_tag=? WHERE room_id=? AND id=?",
                           [(name, self.rid, seat) for seat, name in (("gpt", "Codex"), ("claude", "Claude"), ("gemini", "Gemini"))])
            tagged(db, self.rid, "user", "user", "给订单列表加一个 CSV 导出按钮。沿用当前筛选条件，先讨论方案，等我确认再开发。")
            tagged(db, self.rid, "message", "gemini", "**先明确导出范围**\n\n建议导出全部匹配的订单，保留页面排序。"
                   "如果只导出当前页，翻页后还要重复操作。")
            tagged(db, self.rid, "message", "gpt", "**接口可以复用现有查询**\n\n把筛选参数交给 `GET /orders/export`，"
                   "服务端按批次写入 CSV。这样大文件也不用一次全部装进内存。")
            tagged(db, self.rid, "user", "user", "导出全部匹配订单。手机号只保留后四位，空结果也要能打开。")
            tagged(db, self.rid, "message", "claude", "**我会按这三项验收**\n\n"
                   "1. 跨页导出的行数与筛选总数一致。\n2. 电话列只显示末四位。\n3. 空结果仍有表头，中文和逗号能正确显示。")

        def reply(actor, role, prompt, native, *args, **options):
            if "步骤 discussion，" in prompt:
                vote = dict(outcome="agree", proposal_version=1)
            elif role == "single":
                vote = dict(outcome="completed")
            else:
                vote = dict(outcome="approved", completion=dict(reason="逐项核对", evidence=["模拟验收通过"],
                                                                remaining=[], unverified=[]))
            return "已确认导出范围、字段格式和验收项。\n[[WORKFLOW_RESULT " + json.dumps(vote) + "]]", native or actor

        self.service.runner = reply
        return pid

    def verify(self, args):
        self.setUp()
        pid = self.seed_presets() if args.presets else self.seed()
        server = room_app.make_server(self.service, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            subprocess.run(["node", str(Path(__file__).with_suffix(".cjs"))], check=True, timeout=120,
                           input=json.dumps(dict(url=server.workbench_url, room=self.rid, pid=pid, **vars(args))).encode())
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", help="Optional directory for screenshots")
    parser.add_argument("--channel", default="msedge")
    parser.add_argument("--measure-only", action="store_true")
    parser.add_argument("--liaison", action="store_true", help="Exercise contact, queue and broadcast in a new group")
    parser.add_argument("--presets", action="store_true", help="Load all built-ins and run a simulated approval and delivery")
    fixture = WebFixture()
    try:
        fixture.verify(parser.parse_args())
    finally:
        fixture.doCleanups()
