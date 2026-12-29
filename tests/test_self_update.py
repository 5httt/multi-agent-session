"""All update fixtures use disposable installations, local remotes and mock releases."""

import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener
from zipfile import ZipFile

import updater
from backend import room_app, self_update
from tests.test_room import fixture_runner_info, workbench_browser


def manifest(root):
    entries = {p.relative_to(root).as_posix(): updater.digest(p) for p in root.rglob("*")
               if p.is_file() and p.name != updater.MANIFEST}
    (root / updater.MANIFEST).write_text(json.dumps(entries), "utf8")


def seed(root, version):
    for name in updater.REQUIRED:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(version, "utf8")
    manifest(root)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp / "工作台"
        self.stage = self.temp / "stage"
        self.stage.mkdir()
        seed(self.root, "0.2.3")
        self.data = self.temp / "指定 存档"
        self.data.mkdir()
        self.db = self.data / "rooms.sqlite"
        con = sqlite3.connect(self.db)
        with con:
            con.executescript("CREATE TABLE runs(status TEXT,exit_guard TEXT); INSERT INTO runs VALUES('done',NULL)")
        con.close()
        (self.data / "test.txt").write_text("before", "utf8")
        self.enterContext(patch.object(self_update, "_metadata", return_value=dict(tag_name="v0.2.4")))
        self.source = self.temp / "next"
        seed(self.source, "0.2.4")
        self.enterContext(patch.object(self_update, "download", side_effect=self.package))

    def package(self, release, method, target):
        with ZipFile(target, "w") as z:
            for path in self.source.rglob("*"):
                if path.is_file():
                    z.write(path, "Agent-Workbench/" + path.relative_to(self.source).as_posix())

    def test_release_versions_and_wrong_target(self):
        self.assertEqual(self_update.check(self.root)[0]["status"], "update")
        with self.assertRaisesRegex(ValueError, "已变化"):
            updater.prepare(self.root, self.stage, "0.2.8")
        for tag in ("v0.2.4-alpha", "main", "v../0.2.4", None):
            with patch.object(self_update, "_metadata", return_value=dict(tag_name=tag)), self.assertRaises(ValueError):
                self_update.check(self.root)

    def test_zip_preserves_data_runtime_stray_files_and_manual_rollback_keeps_new_work(self):
        (self.root / "personal.txt").write_text("untouched")
        (self.root / ".runtime").mkdir()
        (self.root / ".runtime/local").write_text("untouched")
        (self.source / "web" / "extra.js").write_text("extra")
        manifest(self.source)
        plan = updater.prepare(self.root, self.stage)
        with patch.object(updater, "verify_start"):
            snap = updater.apply(self.root, self.data, plan)
            self.assertEqual((snap / "data/test.txt").read_text(), "before")
            self.assertEqual(self_update.version(self.root), "0.2.4")
            (self.data / "test.txt").write_text("after")
            undo = updater.prepare(self.root, self.stage, rollback=True)
            updater.apply(self.root, self.data, undo)
        self.assertEqual(self_update.version(self.root), "0.2.3")
        self.assertEqual((self.data / "test.txt").read_text(), "after")
        self.assertEqual((self.root / ".runtime/local").read_text(), "untouched")
        self.assertEqual((self.root / "personal.txt").read_text(), "untouched")
        self.assertFalse((self.root / "web/extra.js").exists())

    def test_startup_failure_restores_zip_and_db(self):
        before = updater.digest(self.db)
        plan = updater.prepare(self.root, self.stage)
        with self.assertRaisesRegex(ValueError, "启动"):
            updater.apply(self.root, self.data, plan)
        self.assertEqual(updater.digest(self.db), before)
        self.assertEqual(self_update.version(self.root), "0.2.3")
        updater.inventory(self.root)

    def test_busy_data_changed_files_and_data_lock_block_update(self):
        plan = updater.prepare(self.root, self.stage)
        with room_app.data_lock(self.data), self.assertRaises(RuntimeError):
            updater.apply(self.root, self.data, plan)
        con = sqlite3.connect(self.db)
        with con:
            con.execute("UPDATE runs SET status='running'")
        con.close()
        with self.assertRaisesRegex(ValueError, "任务"):
            updater.apply(self.root, self.data, plan)
        (self.root / "main.py").write_text("local")
        with self.assertRaisesRegex(ValueError, "本地修改"):
            updater.apply(self.root, self.data, plan)
        self.assertEqual((self.root / "main.py").read_text(), "local")

    def test_archive_does_not_write_outside_program_or_replace_local_additions(self):
        for n, name in enumerate(("../other", ".room-data/rooms.sqlite", "backend/../../other", "web/..\\other")):
            with ZipFile(self.temp / "bad.zip", "w") as z:
                z.writestr("Agent-Workbench/" + name, "bad")
            with self.assertRaises(ValueError):
                updater.unpack(self.temp / "bad.zip", self.temp / str(n), "0.2.4")
        (self.source / "web/mine.js").write_text("new")
        manifest(self.source)
        (self.root / "web/mine.js").write_text("local")
        plan = updater.prepare(self.root, self.stage)
        with self.assertRaisesRegex(ValueError, "同名"):
            updater.apply(self.root, self.data, plan)

    @unittest.skipUnless(shutil.which("git"), "requires git")
    def test_git_fast_forward_rollback_and_dirty_tree(self):
        def git(*args):
            return updater.git(self.root, *args)
        git("init", "-b", "main")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "user.name", "fixture")
        (self.root / ".gitignore").write_text("/.workbench-updates/\n")
        git("add", ".")
        git("commit", "-m", "old")
        old = git("rev-parse", "HEAD")
        (self.root / "VERSION").write_text("0.2.4\n")
        git("commit", "-am", "new")
        git("tag", "v0.2.4")
        git("reset", "--keep", old)
        remote = self.temp / "fixture.git"
        git("clone", "--bare", str(self.root), str(remote))
        with patch.object(self_update, "GITHUB", str(remote)[:-4]):
            plan = updater.prepare(self.root, self.stage)
            with patch.object(updater, "verify_start"):
                updater.apply(self.root, self.data, plan)
                self.assertEqual(git("rev-parse", "HEAD"), git("rev-parse", "v0.2.4"))
                updater.apply(self.root, self.data, updater.prepare(self.root, self.stage, rollback=True))
                self.assertEqual(git("rev-parse", "HEAD"), old)
            with self.assertRaisesRegex(ValueError, "启动"):
                updater.apply(self.root, self.data, plan)
            self.assertEqual(git("rev-parse", "HEAD"), old)
            (self.root / "README.md").write_text("local")
            with self.assertRaisesRegex(ValueError, "main"):
                updater.prepare(self.root, self.stage)


class ReleaseTests(unittest.TestCase):
    def test_digest_and_asset_must_match(self):
        payload = b"archive"
        url = f"{self_update.GITHUB}/releases/download/v0.2.4/{self_update.SOURCE}"
        asset = dict(name=self_update.SOURCE, browser_download_url=url, size=len(payload),
                     digest="sha256:" + hashlib.sha256(payload).hexdigest())
        release = dict(tag_name="v0.2.4", assets=[asset])
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(self_update, "urlopen") as fetch:
            for i, block in enumerate((payload, b"changed")):
                response = io.BytesIO(block)
                response.geturl = lambda: url
                fetch.return_value = response
                if i:
                    with self.assertRaises(ValueError):
                        self_update.download(release, "zip", folder / str(i))
                else:
                    self_update.download(release, "zip", folder / str(i))
            asset["browser_download_url"] = "https://example.invalid/unexpected"
            with self.assertRaises(ValueError):
                self_update.download(release, "zip", folder / "other")
            self.assertEqual(fetch.call_count, 2)

    def test_api_refuses_unconfirmed_input_and_waits_for_idle(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("backend.agents.runner_catalog.discover",
                               return_value={a:fixture_runner_info(a) for a in ("gpt", "claude", "gemini")}))
        service = room_app.RoomService(root, runner=lambda: None, native_store=False)
        self.addCleanup(service.close)
        server = room_app.make_server(service, 0, allow_updates=True)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        browser = workbench_browser(server)
        def send(opener, action="apply", **data):
            req = Request(base + "/api/workbench-update/" + action, json.dumps(data).encode(),
                          headers={"Origin":base, "Content-Type":"application/json"})
            with opener.open(req, timeout=5) as resp:
                return json.load(resp)
        with self.assertRaises(HTTPError) as denied:
            send(build_opener(), version="0.2.4")
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()
        with self.assertRaises(HTTPError) as bad:
            send(browser, version="0.2.4", url="file:///data")
        self.assertEqual(bad.exception.code, 400)
        bad.exception.close()
        with patch.object(self_update, "_metadata", return_value=dict(tag_name="v9.9.9")):
            self.assertEqual(send(browser, "check")["latest"], "9.9.9")
        with patch.object(updater, "busy", return_value=True):
            self.assertEqual(send(browser, version="9.9.9")["status"], "busy")
        with patch.object(updater, "prepare", return_value={"target":"9.9.9"}):
            self.assertEqual(send(browser, version="9.9.9")["status"], "restarting")
        thread.join(2)
        self.assertFalse(thread.is_alive())
        server.updates.pending[0].cleanup()
