"""Project isolation, profile selection and non-destructive migration."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.agents import antigravity, drivers, native_history, session_storage
from backend.paths import SESSION_DIR
from backend.projects import library


class SessionStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "accounts"
        self.project = self.root / "工作 项目"
        self.project.mkdir()
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.executescript(library.SCHEMA + """
            CREATE TABLE events(id INTEGER PRIMARY KEY,room_id TEXT,kind TEXT,text TEXT,visibility TEXT);
            INSERT INTO events VALUES(8,'r','user','原始消息','public');
        """)
        self.s = SimpleNamespace(db=self.db, condition=threading.RLock(), root=self.root / "data",
                                 workspace=lambda rid: self.project, tx=lambda: self.db)
        self.library = library.Library(self.s, True)
        self.sid = str(uuid.uuid4())

    def job(self, client="gpt", binding=1, room="r", agent=None, private=False):
        src = dict(agent_id=agent or client, runner=client, kind="cli", connection="cli",
                   route=f"{client}|{client}|||cli", account={"config_dir": str(self.home / client)})
        if client == "antigravity":
            src.update(runner="gemini", connection="account")
        if client not in session_storage.HISTORY:
            src.update(runner="custom_cli", kind="custom_cli", adapter=client)
        return dict(source=src, settings={}, room_id=room, chat_id=binding, source_id=8, id=9,
                    visibility="private" if private else "public")

    def test_project_agent_account_binding_and_group_are_independent(self):
        account = self.home / "gpt"
        account.mkdir(parents=True)
        (account / "auth.json").write_text("dummy")
        (account / "config.toml").write_text("local")
        def start(job):
            cfg = {"process_env": {"PRESERVE": "y"}}
            self.assertIsNone(session_storage.prepare(self.s, job, None, cfg))
            env = cfg["process_env"]
            self.assertEqual(env["PRESERVE"], "y")
            self.assertEqual(env["CODEX_HOME"], env["CODEX_SQLITE_HOME"])
            return Path(env["CODEX_HOME"])

        job = self.job()
        home = start(job)
        self.assertEqual((home / "auth.json").read_text(), "dummy")
        self.assertEqual(start(self.job()), home)
        other = self.job()
        other["source"]["account"]["config_dir"] += "-2"
        homes = {home, start(other), start(self.job(room="s")), start(self.job(binding=2)),
                 start(self.job(agent="other-gpt"))}
        self.assertEqual(len(homes), 5)
        for item in homes:
            self.assertTrue((item / "sessions").resolve().is_relative_to(self.project / SESSION_DIR / "gpt"))
        for path in (self.project / SESSION_DIR).rglob("*"):
            self.assertTrue(path.resolve().is_relative_to(self.project))
            self.assertNotIn(path.name, {"auth.json", "config.toml"})
        self.project = self.root / "second"
        self.project.mkdir()
        self.assertNotIn(start(self.job()), homes)

    def test_client_homes_are_scoped_and_login_environment_unchanged(self):
        old_env = dict(os.environ)
        for actor in session_storage.HISTORY:
            with self.subTest(actor=actor), patch.object(native_history, "client_home", return_value=self.home / actor):
                job, cfg = self.job(actor), {}
                session_storage.prepare(self.s, job, None, cfg)
                home = Path(job["source"]["_session_home"])
                folder = home / session_storage.HISTORY[actor]
                self.assertTrue(folder.resolve().is_relative_to(self.project / SESSION_DIR / actor))
                self.assertEqual(cfg["process_env"], session_storage.environment(actor, home))
                if actor == "gemini":
                    self.assertFalse(cfg["gemini_profile"])
                self.library.remember(self.db, 1, job["source"], self.sid, self.root / "worktree")
                resumed = self.job(actor)
                session_storage.prepare(self.s, resumed, self.sid, {})
                self.assertEqual(resumed["source"]["_session_home"], str(home))
                self.assertFalse((self.root / "worktree").exists())
                self.assertEqual(native_history.history_file(folder / "ok", home), folder / "ok")
                with self.assertRaises(ValueError):
                    native_history.history_file(home / "auth.json", home)
        self.assertEqual(dict(os.environ), old_env)

    def test_private_binding_has_no_shared_storage(self):
        job = self.job(private=True)
        session_storage.prepare(self.s, job, None, {})
        path = Path(job["source"]["_session_home"]) / "sessions"
        self.assertTrue(path.resolve().is_relative_to(self.s.root / "private-sessions"))
        self.assertFalse((self.project / ".agent").exists())

    def test_direct_clients_keep_original_on_resume(self):
        for actor in ("pi", "dsh", "aider", "qwen"):
            with self.subTest(actor=actor):
                job = self.job(actor)
                session_storage.prepare(self.s, job, None, None)
                directory = Path(job["settings"]["session_dir"])
                self.assertTrue(directory.is_relative_to(self.project / SESSION_DIR / actor))
                self.library.remember(self.db, 1, job["source"], self.sid, self.project)
                resumed = self.job(actor)
                session_storage.prepare(self.s, resumed, self.sid, None)
                self.assertEqual(resumed["settings"], job["settings"])

    def test_antigravity_uses_account_settings_without_registering_new_project(self):
        base = self.home / ".gemini" / "antigravity-cli"
        (base / "cache").mkdir(parents=True)
        (base / "settings.json").write_text("fixture")
        (base / "cache" / "acp-auth-state.json").write_text("auth")
        job, cfg = self.job("antigravity"), {"connection_mode": "account"}
        with patch.object(native_history, "client_home", return_value=base), \
             patch.object(antigravity, "launcher", return_value=["fake-agy"]), \
             patch.object(antigravity, "_project_for_folder", return_value=None), \
             patch.object(antigravity, "ensure_project") as register:
            session_storage.prepare(self.s, job, None, cfg)
            command, env = drivers._native_command("gemini", "review", None, self.project, self.root,
                                                   cfg, persistent=True)
            register.assert_not_called()
        self.assertIn("acp", command)
        self.assertNotIn("--new-project", command)
        home = Path(env["USERPROFILE"]) / ".gemini" / "antigravity-cli"
        self.assertEqual((home / "settings.json").read_text(), "fixture")
        self.assertEqual((home / "cache" / "acp-auth-state.json").read_text(), "auth")
        self.assertFalse(list(self.project.rglob("*.json")))

    def test_missing_history_does_not_silently_start_over(self):
        job = self.job()
        session_storage.prepare(self.s, job, None, {})
        self.library.remember(self.db, 1, job["source"], self.sid, self.project)
        (self.project / SESSION_DIR / "gpt").rename(self.project / "moved")
        with self.assertRaisesRegex(ValueError, "缺失"):
            session_storage.prepare(self.s, self.job(), self.sid, {})

    def previous(self, owner="room-workbench"):
        base = self.home / "gpt"
        path = base / "sessions" / "2026" / f"rollout-{self.sid}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("first-turn")
        with closing(sqlite3.connect(base / "state_5.sqlite")) as index, index:
            index.execute("CREATE TABLE threads(id,originator,archived,rollout_path,cwd)")
            index.execute("INSERT INTO threads VALUES(?,?,0,?,?)", (self.sid, owner, str(path), str(self.project)))
        self.library.remember(self.db, 1, self.job()["source"], self.sid, self.project)
        return path

    def test_one_legacy_codex_thread_is_copied_once_without_changing_original(self):
        path = self.previous()
        (path.parent / "another.jsonl").write_text("unrelated")
        job = self.job()
        session_storage.prepare(self.s, job, self.sid, {})
        home = Path(job["source"]["_session_home"])
        self.assertEqual(self.db.execute("SELECT home FROM native_mirrors").fetchone()[0], str(home))
        copy = home / "sessions" / "2026" / path.name
        self.assertEqual(copy.read_text(), "first-turn")
        self.assertFalse((copy.parent / "another.jsonl").exists())
        copy.write_text("continued")
        session_storage.prepare(self.s, self.job(), self.sid, {})
        self.assertEqual(copy.read_text(), "continued")
        self.assertEqual(path.read_text(), "first-turn")

    def test_imported_thread_is_not_migrated(self):
        self.previous(owner="desktop")
        job, cfg = self.job(), {}
        directory = session_storage.prepare(self.s, job, self.sid, cfg)
        self.assertTrue(directory.is_relative_to(self.project / SESSION_DIR))
        self.assertFalse(cfg)
        self.assertNotIn("_session_home", job["source"])
        self.assertFalse(list(directory.rglob("*.jsonl")))

    def test_external_record_excludes_configuration_and_private_input(self):
        job = self.job("acp", agent="workbuddy")
        job["source"].update(kind="acp", provider={"id": "endpoint", "secret": "never_copy"})
        job["settings"]["token"] = "never_copy"
        folder = session_storage.prepare(self.s, job, self.sid, None)
        notify = Mock()
        session_storage.record(self.s, folder, job, "回复", notify)
        path = folder / "turn-9.json"
        self.assertEqual(json.loads(path.read_text("utf8"))["question"], "原始消息")
        self.assertNotIn("never_copy", path.read_text("utf8"))
        self.db.execute("UPDATE events SET visibility='private'")
        session_storage.record(self.s, folder, job, "回复", notify)
        self.assertIsNone(json.loads(path.read_text("utf8"))["question"])
        notify.assert_not_called()
        with patch.object(session_storage.project_sync, "write_text", side_effect=OSError("full")):
            session_storage.record(self.s, folder, job, "完成", notify)
        notify.assert_called_once()
