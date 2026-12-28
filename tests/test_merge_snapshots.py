"""Snapshot comparison and recovery in disposable, local Git repositories."""

import os
import tempfile
import unittest
from pathlib import Path

from backend.projects import worktree_runs as runs


class MergeSnapshotTests(unittest.TestCase):
    def setUp(self):
        top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = top / "项目 草稿"
        self.project.mkdir()
        self.args = top / "data", self.project, "chat"
        self.source = self.project / "正文.txt"
        self.source.write_bytes(b"base\r\n")
        (self.project / ".gitignore").write_bytes(b"*.local\n")

    def start(self):
        self.baseline = runs.snapshot(*self.args)
        self.base = self.baseline.rsplit(":", 1)[-1]
        self.local = *self.args, self.baseline
        self.worker, _ = runs.checkout(*self.args, 1, self.baseline)

    def prepare(self, left, right):
        key = "resolve-7-1"
        self.resolve = *self.local, key, left, right
        self.staging = runs.worktree_path(self.args[0], "chat", key)
        return runs.prepare_resolution(*self.resolve)

    def test_disk_capture_compares_content_and_preserves_git_index(self):
        runs.git(self.project, "init", "-q")
        head = runs.commit(self.project)
        self.source.write_bytes(b"indexed")
        runs.git(self.project, "add", ".")
        index = runs.git(self.project, "write-tree")
        self.source.write_bytes(b"draft\r\n")
        self.start()
        session = self.project / ".agent/sessions"
        session.mkdir(parents=True)
        (session / "private").touch()
        (self.project / "ignored.local").touch()
        stamp = self.source.stat()
        self.source.write_bytes(b"draft\r\n")
        self.assertEqual(runs.capture(*self.local), self.base)
        self.source.write_bytes(b"other\r\n")
        os.utime(self.source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        other = runs.capture(*self.local)
        self.assertNotEqual(other, self.base)
        self.assertEqual(runs.capture(*self.local), other)
        self.assertEqual(runs.git(self.worker, "rev-parse", other + "^"), self.base)
        (self.worker / self.source.name).write_bytes(self.source.read_bytes())
        tip = runs.commit(self.worker)
        self.assertNotEqual(tip, other)
        self.assertTrue(runs.same_tree(*self.local, other, tip))
        self.assertFalse(runs.same_tree(*self.local, self.base, tip))
        self.assertEqual(runs.head(self.project), head)
        self.assertEqual(runs.git(self.project, "write-tree"), index)

    def test_external_merge_keeps_both_branches_until_and_after_publication(self):
        self.start()
        (self.worker / self.source.name).write_bytes(b"worker\n")
        (self.worker / "new.bin").write_bytes(b"\0\xff")
        right = runs.integrate(*self.args, "step", self.baseline, [runs.commit(self.worker)], stage_only=True)
        self.assertEqual(self.source.read_bytes(), b"base\r\n")
        self.source.write_bytes(b"external\n")
        left = runs.capture(*self.local)
        info = self.prepare(left, right)
        self.assertEqual(info["conflicts"], [self.source.name])
        self.assertCountEqual(info["files"], [self.source.name, "new.bin"])
        with self.assertRaisesRegex(ValueError, "冲突"):
            runs.finalize_resolution(*self.resolve)
        merged = self.staging / self.source.name
        merged.write_bytes(b"combined\r\n")
        result = runs.finalize_resolution(*self.resolve)
        self.assertEqual(result, runs.finalize_resolution(*self.resolve))
        self.assertEqual(self.source.read_bytes(), b"external\n")
        self.assertFalse((self.project / "new.bin").exists())
        runs.publish(*self.local, left, result)
        runs.publish(*self.local, left, result)
        self.assertEqual(self.source.read_bytes(), merged.read_bytes())
        self.assertEqual((self.project / "new.bin").read_bytes(), b"\0\xff")
        for side, tip in (("left", left), ("right", right)):
            self.assertEqual(runs.git(self.worker, "rev-parse", info[side + "_branch"]), tip)
        self.assertFalse((self.project / ".git").exists())

    def test_conflict_markers_after_git_add_are_rejected_and_can_be_fixed_in_place(self):
        self.start()
        other, _ = runs.checkout(*self.args, 2, self.baseline)
        (other / self.source.name).write_bytes(b"left\n")
        (self.worker / self.source.name).write_bytes(b"right\n")
        left, right = runs.commit(other), runs.commit(self.worker)
        self.prepare(left, right)
        runs.git(self.staging, "add", ".")
        with self.assertRaisesRegex(ValueError, "冲突标记"):
            runs.finalize_resolution(*self.resolve)
        (self.staging / self.source.name).write_bytes(b"left\n")
        result = runs.finalize_resolution(*self.resolve)
        self.assertEqual(runs.git(self.worker, "rev-parse", result + "^2"), right)
        self.assertEqual(self.source.read_bytes(), b"base\r\n")

    def test_untouched_binary_conflict_needs_explicit_confirmation(self):
        self.source.write_bytes(b"\0base")
        self.start()
        self.source.write_bytes(b"\0left")
        (self.worker / self.source.name).write_bytes(b"\0right")
        left, right = runs.capture(*self.local), runs.commit(self.worker)
        self.prepare(left, right)
        with self.assertRaisesRegex(ValueError, "冲突"):
            runs.finalize_resolution(*self.resolve)
        runs.git(self.staging, "add", self.source.name)
        tip = runs.finalize_resolution(*self.resolve)
        self.assertEqual(runs.git(self.staging, "rev-parse", tip + "^{tree}"),
                         runs.git(self.staging, "rev-parse", left + "^{tree}"))

    def test_clean_merge_rechecks_live_project_and_retained_branch_identity(self):
        self.start()
        (self.worker / "new").touch()
        self.source.write_bytes(b"external")
        left, right = runs.capture(*self.local), runs.commit(self.worker)
        info = self.prepare(left, right)
        self.assertEqual(info, runs.prepare_resolution(*self.resolve))
        tip = runs.finalize_resolution(*self.resolve)
        self.assertEqual((self.staging / self.source.name).read_bytes(), b"external")
        self.source.write_bytes(b"newer")
        with self.assertRaisesRegex(ValueError, "变化"):
            runs.publish(*self.local, left, tip)
        self.assertFalse((self.project / "new").exists())
        runs.git(self.worker, "branch", "-f", info["right_branch"], left)
        with self.assertRaisesRegex(ValueError, "保留分支"):
            runs.finalize_resolution(*self.resolve)

    def test_manually_committed_session_files_cannot_escape_the_merge_tree(self):
        self.start()
        (self.worker / "new").touch()
        self.prepare(self.base, runs.commit(self.worker))
        session = self.staging / ".agent/sessions"
        session.mkdir(parents=True)
        (session / "private").touch()
        runs.git(self.staging, "add", "-f", ".agent")
        runs.git(self.staging, "commit", "-qm", "force")
        with self.assertRaisesRegex(ValueError, "特殊路径"):
            runs.finalize_resolution(*self.resolve)
        self.assertFalse((self.project / ".agent").exists())

    def test_unsafe_input_cannot_be_materialized_in_the_resolver_checkout(self):
        self.start()
        session = self.worker / ".agent/sessions"
        session.mkdir(parents=True)
        (session / "private").touch()
        runs.git(self.worker, "add", "-f", ".agent")
        runs.git(self.worker, "commit", "-qm", "force")
        with self.assertRaisesRegex(ValueError, "特殊路径"):
            self.prepare(self.base, runs.head(self.worker))
        self.assertFalse(self.staging.exists())

    def test_manual_choice_can_restore_the_full_branch_including_deleted_files(self):
        self.start()
        (self.worker / "worker.txt").write_bytes(b"new")
        right = runs.commit(self.worker)
        self.source.unlink()
        extra = self.project / "external-only"
        extra.write_bytes(b"mine")
        left = runs.capture(*self.local)
        self.assertFalse(self.prepare(left, right)["conflicts"])
        ignored = self.project / "keep.local"
        ignored.write_bytes(b"ignored")
        runs.publish(*self.local, left, right)
        self.assertFalse(extra.exists())
        self.assertEqual(self.source.read_bytes(), b"base\r\n")
        self.assertTrue((self.project / "worker.txt").exists())
        runs.publish(*self.local, right, left)
        self.assertFalse(self.source.exists())
        self.assertFalse((self.project / "worker.txt").exists())
        self.assertEqual(extra.read_bytes(), b"mine")
        self.assertEqual(ignored.read_bytes(), b"ignored")

    def test_drift_on_unrelated_file_or_ignored_destination_blocks_entire_writeback(self):
        self.start()
        (self.worker / self.source.name).write_bytes(b"updated")
        ignored = self.project / "private.local"
        (self.worker / ignored.name).write_bytes(b"worker")
        runs.git(self.worker, "add", "-f", ignored.name)
        target = runs.commit(self.worker)
        extra = self.project / "unrelated"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "变化"):
            runs.publish(*self.local, self.base, target)
        self.assertEqual(self.source.read_bytes(), b"base\r\n")
        extra.unlink()
        ignored.write_bytes(b"mine")
        with self.assertRaisesRegex(ValueError, "private.local"):
            runs.publish(*self.local, self.base, target)
        self.assertEqual(ignored.read_bytes(), b"mine")
        self.assertEqual(self.source.read_bytes(), b"base\r\n")

    def test_snapshot_matching_target_must_not_delete_a_newly_ignored_file(self):
        private = self.project / "private.local"
        private.write_bytes(b"mine")
        runs.git(self.project, "init", "-q")
        runs.git(self.project, "add", "-f", private.name)
        self.start()
        (self.worker / private.name).unlink()
        target = runs.commit(self.worker)
        runs.git(self.project, "rm", "--cached", private.name)
        with self.assertRaisesRegex(ValueError, "private.local"):
            runs.publish(*self.local, self.base, target)
        self.assertEqual(private.read_bytes(), b"mine")
