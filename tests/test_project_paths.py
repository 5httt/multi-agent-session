"""The same project files must resolve consistently across tools, previews and watchers."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import patch
from urllib.parse import urlencode

from backend import paths, triggers, workbench
from backend.agents import drivers
from backend.projects import library_storage, workspace_files
from backend.workbench import ApiError
from tests.test_framework import FrameworkFixture


class ProjectPathTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.work = self.service.workspace(self.rid)
        self.external = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def browse(self, action="files", **params):
        return workspace_files.browse(self.service, self.rid, action, params)[1]

    def test_windows_namespaces_normalize_only_drive_and_unc_paths(self):
        with patch.object(paths, "Path", PureWindowsPath):
            for raw, expected in (
                (r"\\?\C:\项目 文件\src", r"C:\项目 文件\src"),
                (r"\\?\UNC\server\share\项目", r"\\server\share\项目"),
                (r"\\server\share\项目", r"\\server\share\项目"),
                (r"\\?\Volume{A}\src", r"\\?\Volume{A}\src"),
            ):
                with self.subTest(raw=raw):
                    self.assertEqual(paths.native_path(raw), PureWindowsPath(expected))

    def test_existing_project_uses_unique_path_index_before_filesystem_alias_checks(self):
        wb = self.service.workbench
        before = self.service.snapshot(self.rid)["room"]["project_id"]
        with patch.object(workbench, "same_folder", side_effect=AssertionError):
            found = wb.create_project(dict(path=str(self.work / "sub" / "..")), open_existing=True)
        self.assertFalse(found["created"])
        self.assertEqual(found["id"], before)

    def test_old_project_alias_is_reused_without_holding_the_dispatch_lock(self):
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        alias = str(self.work) + os.sep + "."
        with self.service.tx() as db:
            db.execute("UPDATE projects SET path=? WHERE id=?", (alias, pid))

        def inspect(work, stored):
            self.assertFalse(self.service.condition._is_owned())
            self.assertEqual(stored, alias)
            return work.samefile(stored)

        with patch.object(workbench, "same_folder", side_effect=inspect) as check:
            result = self.service.workbench.create_project(dict(path=str(self.work)), open_existing=True)
        check.assert_called_once()
        self.assertEqual(result["id"], pid)
        self.assertFalse(result["created"])

    def test_cross_platform_components_and_absolute_path_registration(self):
        for bad in (".", "..", "NUL", "CON.txt", "x.", "a:b", "a\0b", "COM1"):
            with self.subTest(bad=bad):
                for process in (workbench.project_name, library_storage.relative_folder):
                    with self.assertRaises(ApiError):
                        process(bad)
        with self.assertRaises(ApiError):
            workbench.absolute_folder(str(self.work) + "\0x")
        with self.assertRaises(ApiError):
            workbench.project_name("a/b")
        self.assertEqual(workbench.project_name("版本 1.0"), "版本 1.0")
        self.assertEqual(library_storage.relative_folder("测试\\版本 1.0"), "测试/版本 1.0")

    def test_unicode_uri_with_encoded_line_suffix_and_relative_windows_link(self):
        folder = self.work / "含 空格"
        folder.mkdir()
        source = folder / "索引#L5"
        source.write_text("a\nb\nc\n", "utf8")
        self.assertEqual(self.browse("file", path=source.as_uri())["path"], "含 空格/索引#L5")
        self.assertEqual(self.browse("file", path=source.as_uri() + "#L2")["line"], 2)
        (folder / "索引").write_text("另一份文件", "utf8")
        self.assertEqual(self.browse("file", path="含 空格/索引#L5")["path"], "含 空格/索引#L5")
        turn = drivers.Turn("gpt", "review", self.work, None)
        for raw in ("含 空格/索引#L5", source.as_uri(), source.as_uri() + "#L2"):
            self.assertEqual(turn.project_path(raw), "含 空格/索引#L5")
        note = folder / "说明.md"
        note.write_text("hello", "utf8")
        raw = "含 空格\\说明.md"
        self.assertEqual(turn.project_path(raw + ":2:1"), "含 空格/说明.md")
        self.assertIsNone(turn.project_path(str(self.external / "说明.md")))
        self.assertIsNone(turn.project_path("file://other/project"))
        self.assertEqual(self.browse("file", path=raw + ":2:1")["path"], "含 空格/说明.md")
        self.assertEqual(triggers.file_stamp(self.work, self.root, raw),
                         triggers.file_stamp(self.work, self.root, "含 空格/说明.md"))
        self.assertEqual([f["name"] for f in self.browse(q="含 空格/说明")["entries"]], ["说明.md"])
        for bad in ("file://elsewhere/project", "file:///tmp/%00", "file://localhost", "../outside",
                    ".git/config", str(self.root / "rooms.sqlite"), "说明.md#L0", "说明.md:0:1"):
            with self.subTest(bad=bad), self.assertRaises(ApiError):
                self.browse("file", path=bad)

    def test_scan_skips_only_real_service_root_and_never_follows_directory_aliases(self):
        sample = self.external / "nested" / ".room-data" / "sample.txt"
        sample.parent.mkdir(parents=True)
        sample.write_text("实测", "utf8")
        data = self.external / "实际存档"
        data.mkdir()
        (data / "secret.txt").write_text("private", "utf8")
        (self.external / ".git").write_text("gitdir: elsewhere", "utf8")
        if os.name != "nt":
            (self.external / "link").symlink_to(data, target_is_directory=True)
            (self.external / "file-link").symlink_to(sample)
            os.mkfifo(self.external / "pipe.txt")
        with patch.object(self.service, "root", data), patch.object(self.service, "workspace", return_value=self.external):
            self.assertEqual(list(self.service.file_state(self.external)), ["nested/.room-data/sample.txt"])
            self.assertEqual([f["name"] for f in self.browse(q=".txt")["entries"]], ["sample.txt"])
            for name in ("实际存档/secret.txt", "link/secret.txt", ".git"):
                with self.subTest(name=name), self.assertRaises(ApiError):
                    self.browse("file", path=name)
                self.assertEqual(triggers.file_stamp(self.external, data, name), "absent")

    def test_snapshot_rehashes_replaced_equal_size_and_large_files(self):
        item = self.external / "source.txt"
        for value in (b"a", b"b", b"x" * 1048579, b""):
            item.write_bytes(value)
            os.utime(item, (1600000000, 1600000000))
            self.assertEqual(self.service.file_state(self.external), {"source.txt": hashlib.sha256(value).hexdigest()})

    def test_snapshot_keeps_case_sensitive_source_directories(self):
        (self.work / "Build").mkdir()
        (self.work / "Build/main.py").touch()
        self.assertIn("Build/main.py", self.service.file_state(self.work))

    def test_library_tree_matches_only_immediate_children_of_literal_prefixes(self):
        self.use_http()
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        for folder in ("v%_", "v%_/a/deep", "v%_/b", "v%_0/other", "vXX/c", "v%/d"):
            self.api("POST", f"/api/projects/{pid}/file-library/files?" + urlencode(dict(name="note", folder=folder)),
                     b"fixture", content_type="application/octet-stream")
        root = self.api("GET", "/api/file-library/tree")["entries"]
        self.assertEqual(root[0]["project_id"], pid)
        entries = self.api("GET", "/api/file-library/tree?" + urlencode(dict(path=pid + "/v%_")))["entries"]
        self.assertEqual([(e["kind"], e["name"]) for e in entries],
                         [("directory", "a"), ("directory", "b"), ("file", "note")])

    def test_browser_is_ordered_truncated_and_uses_originating_worktree(self):
        (self.external / "folder").mkdir()
        for i in range(301):
            (self.external / f"{i:03}.py").touch()
        with self.service.tx() as db:
            run = db.execute("INSERT INTO runs(room_id,role,actor,status,source_id,worktree) "
                             "VALUES(?,'worktree','gpt','completed',1,?)", (self.rid, str(self.external))).lastrowid
        result = self.browse(run_id=run)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["entries"]), 300)
        self.assertEqual(result["entries"][0], dict(path="folder", name="folder", kind="directory"))
        self.assertEqual(result["entries"][-1]["name"], "298.py")
        with self.assertRaises(ApiError):
            self.browse(run_id=run + 1)
