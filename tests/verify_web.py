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
            db.execute("UPDATE rooms SET native_index_title=title")
        return pid

    def verify(self, args):
        self.setUp()
        pid = self.seed()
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
    fixture = WebFixture()
    try:
        fixture.verify(parser.parse_args())
    finally:
        fixture.doCleanups()
