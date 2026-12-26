"""Project-local agent histories must never become project artifacts."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from backend import triggers
from backend.projects import project_sync, workspace_files, worktree_runs
from backend.workbench import ApiError


class SessionExclusionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "已有 项目"
        self.sessions = self.project / ".agent/sessions"
        self.sessions.parent.mkdir(parents=True)
        (self.project / ".agent/rules.md").write_text("project rules", "utf8")
        self.data = self.root / "data"
        self.data.mkdir()

    def test_plain_project_later_becomes_git_repository(self):
        self.assertEqual(project_sync.ensure_session_exclusion(self.project), self.sessions)
        (self.sessions / "private.jsonl").touch()
        self.assertFalse((self.project / ".git").exists())
        self.assertFalse((self.project / ".gitignore").exists())
        worktree_runs.git(self.project, "init", "-q")
        worktree_runs.git(self.project, "add", "--all")
        self.assertEqual(worktree_runs.git(self.project, "ls-files"), ".agent/rules.md")

    def test_git_local_rule_preserves_user_files_and_rejects_tracked_sessions(self):
        worktree_runs.git(self.project, "init", "-q")
        exclude = self.project / ".git/info/exclude"
        exclude.write_bytes(b"local-only.txt")
        ignore = self.project / ".gitignore"
        ignore.write_bytes(b"*.tmp\r\n")
        project_sync.ensure_session_exclusion(self.project)
        (self.sessions / "private.jsonl").touch()
        rules = exclude.read_bytes()
        self.assertTrue(rules.startswith(b"local-only.txt\n"))
        self.assertIn(b"/.agent/sessions/", rules)
        project_sync.ensure_session_exclusion(self.project)
        self.assertEqual(exclude.read_bytes(), rules)
        self.assertEqual(ignore.read_bytes(), b"*.tmp\r\n")
        worktree_runs.git(self.project, "check-ignore", ".agent/sessions/private.jsonl")
        worktree_runs.git(self.project, "add", "-f", ".agent/sessions/private.jsonl")
        with self.assertRaisesRegex(ValueError, "跟踪"):
            project_sync.ensure_session_exclusion(self.project)
        self.assertIn("private.jsonl", worktree_runs.git(self.project, "ls-files"))

    def test_nested_project_keeps_parent_excludes_intact(self):
        worktree_runs.git(self.root, "init", "-q")
        exclude = self.root / ".git/info/exclude"
        before = exclude.read_bytes() if exclude.exists() else None
        project_sync.ensure_session_exclusion(self.project)
        (self.sessions / "private.jsonl").touch()
        worktree_runs.git(self.project, "check-ignore", ".agent/sessions/private.jsonl")
        self.assertEqual(exclude.read_bytes() if exclude.exists() else None, before)

    def test_existing_ignore_file_is_not_overwritten(self):
        self.sessions.mkdir()
        ignore = self.sessions / ".gitignore"
        ignore.write_bytes(b"!private.jsonl")
        with self.assertRaisesRegex(ValueError, ".gitignore"):
            project_sync.ensure_session_exclusion(self.project)
        self.assertEqual(ignore.read_bytes(), b"!private.jsonl")

    def test_file_browser_snapshot_and_triggers_ignore_just_session_data(self):
        self.sessions.mkdir()
        secret = self.sessions / "private.jsonl"
        secret.touch()
        service = SimpleNamespace(root=self.data, workspace=lambda rid: self.project)
        self.assertEqual(list(workspace_files.file_state(self.project, self.data)), [".agent/rules.md"])
        self.assertEqual(triggers.file_stamp(self.project, self.data, ".agent/sessions/private.jsonl"), "absent")
        entries = workspace_files.browse(service, "chat", "files", {"path": ".agent"})[1]["entries"]
        self.assertEqual([e["name"] for e in entries], ["rules.md"])
        for key in [secret.as_uri(), ".agent/sessions", ".AGENT/Sessions/private.jsonl"]:
            with self.subTest(key=key), self.assertRaises(ApiError) as exc:
                workspace_files.browse(service, "chat", "file", {"path": key})
            self.assertEqual(exc.exception.code, 403)

    def test_parallel_snapshot_skips_even_force_added_history(self):
        self.sessions.mkdir()
        (self.sessions / "private.jsonl").write_text("private", "utf8")
        worktree_runs.git(self.project, "init", "-q")
        worktree_runs.git(self.project, "add", "-f", ".agent")
        baseline = worktree_runs.snapshot(self.data, self.project, "chat")
        worker, _ = worktree_runs.checkout(self.data, self.project, "chat", 1, baseline)
        self.assertFalse((worker / ".agent/sessions").exists())
        self.assertTrue((worker / ".agent/rules.md").is_file())
        (worker / ".agent/sessions").mkdir()
        (worker / ".agent/sessions/other").touch()
        (worker / "source.py").touch()
        tip = worktree_runs.commit(worker)
        self.assertNotIn("sessions", worktree_runs.git(worker, "ls-files"))
        worktree_runs.integrate(self.data, self.project, "chat", 1, baseline, [tip])
        self.assertTrue((self.project / "source.py").exists())
        self.assertEqual([p.name for p in self.sessions.iterdir()], ["private.jsonl"])

    def test_forced_worker_change_cannot_be_committed_or_written_back(self):
        baseline = worktree_runs.snapshot(self.data, self.project, "chat")
        worker, _ = worktree_runs.checkout(self.data, self.project, "chat", 1, baseline)
        (worker / ".agent/sessions").mkdir()
        (worker / ".agent/sessions/private.jsonl").touch()
        worktree_runs.git(worker, "add", "-f", ".agent/sessions/private.jsonl")
        with self.assertRaisesRegex(ValueError, "会话"):
            worktree_runs.commit(worker)
        worktree_runs.git(worker, "commit", "-qm", "forced")
        tip = worktree_runs.git(worker, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "写回"):
            worktree_runs.integrate(self.data, self.project, "chat", 1, baseline, [tip])
        self.assertFalse(self.sessions.exists())
