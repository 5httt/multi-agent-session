"""Real temporary Git trees for parallel merge diagnostics and retry boundaries."""

import tempfile
import unittest
from pathlib import Path

from backend import workflow_status
from backend.projects import worktree_runs as trees


def reason(error):
    return workflow_status.describe(dict(error=f"并行结果尚未合并：{error}", route_state=None, outcome=None,
                                         node_id="build", node_name="实现"))


class MergeMessageTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project, self.data = root / "项目", root / "数据"
        self.project.mkdir()
        for name in ("接口 文档.md", "旧文件.txt"):
            (self.project / name).write_text("base", "utf8")
        self.base = trees.snapshot(self.data, self.project, "test")
        self.left, self.right = (trees.checkout(self.data, self.project, "test", n, self.base)[0] for n in (1, 2))
        self.staging = trees.worktree_path(self.data, "test", "merge-workflow-3")

    def merge(self):
        return trees.integrate(self.data, self.project, "test", "workflow-3", self.base, self.tips,
                               resume=True, seats=["gpt", "claude"])

    def failure(self):
        with self.assertRaises(ValueError) as err:
            self.merge()
        result = reason(err.exception)
        self.assertEqual(result["code"], "merge_failed")
        self.assertFalse(result["detail"])
        self.assertNotIn(str(self.staging), result["message"])
        self.assertEqual((result["message"] + result["action"]).count("重试合并"), 1)
        return result

    def test_conflicting_paths_and_pending_merge_commit_are_different_stops(self):
        for folder, body in ((self.left, "left"), (self.right, "right")):
            for name in ("接口 文档.md", "新增文件.md"):
                (folder / name).write_text(body, "utf8")
        (self.left / "旧文件.txt").unlink()
        (self.right / "旧文件.txt").write_text("right", "utf8")
        self.tips = [trees.commit(self.left), trees.commit(self.right)]
        first = self.failure()
        self.assertEqual(first, self.failure())
        for token in ("3 个文件", "接口 文档.md", "新增文件.md", "旧文件.txt", "双方修改", "双方新增",
                      "@gpt 删除", "@claude 修改"):
            self.assertIn(token, first["message"])
        self.assertIn("解决冲突", first["action"])
        self.assertEqual((self.project / "接口 文档.md").read_text(), "base")
        for name in ("接口 文档.md", "新增文件.md", "旧文件.txt"):
            (self.staging / name).write_text("resolved", "utf8")
        trees.git(self.staging, "add", "--all")
        pending = self.failure()
        self.assertIn("待提交", pending["label"])
        self.assertNotIn("解决冲突", pending["action"])
        trees.commit(self.staging)
        self.merge()
        self.assertEqual((self.project / "接口 文档.md").read_text(), "resolved")

    def test_source_conflict_and_dirty_staging_do_not_write_either_tree(self):
        (self.left / "接口 文档.md").write_text("worker", "utf8")
        (self.right / "新文件").write_text("new", "utf8")
        self.tips = [trees.commit(self.left), trees.commit(self.right)]
        (self.project / "接口 文档.md").write_text("local", "utf8")
        source = self.failure()
        self.assertIn("主目录", source["label"])
        self.assertIn("接口 文档.md", source["message"])
        self.assertFalse((self.project / "新文件").exists())
        (self.staging / "人工修订").write_text("pending", "utf8")
        staged = self.failure()
        self.assertIn("待提交", staged["label"])
        self.assertIn("人工修订", staged["message"])
        self.assertEqual((self.staging / "人工修订").read_text(), "pending")
        self.assertEqual((self.project / "接口 文档.md").read_text(), "local")

    def test_old_unresolved_messages_have_one_instruction_and_no_repeated_path(self):
        legacy = reason(f"请在 {self.staging} 解决冲突并提交，再重试合并。工作树已保留，可处理后重试合并。")
        self.assertEqual(str(legacy).count("重试合并"), 1)
        self.assertNotIn(str(self.staging), str(legacy))

    def test_accepting_current_content_still_requires_a_merge_commit(self):
        for folder, body in ((self.left, "left"), (self.right, "right")):
            (folder / "旧文件.txt").write_text(body, "utf8")
        self.tips = [trees.commit(self.left), trees.commit(self.right)]
        self.failure()
        (self.staging / "旧文件.txt").write_text("left", "utf8")
        trees.git(self.staging, "add", "--all")
        self.assertEqual(trees.git(self.staging, "status", "--porcelain"), "")
        self.assertIn("待提交", self.failure()["label"])
        self.assertEqual((self.project / "旧文件.txt").read_text(), "base")
        trees.git(self.staging, "commit", "--no-edit")
        self.merge()
        self.assertEqual((self.project / "旧文件.txt").read_text(), "left")

    def test_legacy_project_requires_clean_source_directory(self):
        trees.git(self.project, "init")
        self.base = trees.commit(self.project)
        self.tips = [self.base]
        (self.project / "未保存.txt").write_text("local", "utf8")
        notice = self.failure()
        self.assertIn("主目录", notice["label"])
        self.assertIn("未保存.txt", notice["message"])
        self.assertNotIn("暂存工作树", notice["action"])
