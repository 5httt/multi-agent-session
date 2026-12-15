import base64
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from backend.room_app import RoomService
from backend.agents import skill_reader
from tests.test_framework import FrameworkFixture


def zipped(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return stream.getvalue()


class SkillLibraryTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()

    def test_folder_catalog_and_dispatch_do_not_require_a_named_file(self):
        base = self.service.workspace(self.rid) / ".agents/skills"
        folder = base / "my-guides"
        (folder / "examples").mkdir(parents=True)
        (folder / "examples/check.txt").write_text("sample text to request later", "utf8")
        (base / "loose.md").write_text("not a folder", "utf8")
        (base / ".private").mkdir()
        items = [item for item in self.api("GET", "/skills")["skills"] if item["source"] == "project"]
        self.assertEqual([(i["name"], i["path"]) for i in items], [("my-guides", str(folder))])
        rule = dict(skill_id=items[0]["skill_id"], seats=["gpt"], stages=["direct"])
        self.api("PATCH", "/discussion", {"skill_injections": [rule]})
        self.send("@gpt 查看资料")
        run = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")["runs"][-1]
        self.assertEqual(run["injected_skill_ids"], [rule["skill_id"]])
        prompt = self.calls[-1][2]
        self.assertIn(str(folder), prompt)
        self.assertNotIn("examples/check.txt", prompt)
        self.assertNotIn("sample text to request later", prompt)

    def test_discussion_seat_browses_then_selects_a_file_and_cannot_read_its_sibling(self):
        chosen = self.service.workspace(self.rid) / ".agents/skills/briefs"
        chosen.mkdir(parents=True)
        (chosen / "notes.txt").write_text("only after the agent asks", "utf8")
        sibling = chosen.with_name("unselected")
        sibling.mkdir()
        secret = sibling / "private.txt"
        secret.write_text("unselected content", "utf8")
        self.api("PATCH", "/discussion", {"skill_injections": [
            dict(skill_id="project:.agents/briefs", seats=["gpt"], stages=["direct"])]})
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            self.assertEqual(opts["settings"]["skill_read_dirs"], [str(chosen)])
            prompts.append(prompt)
            requests = [chosen, chosen / "notes.txt", secret]
            answer = f"[[READ_SKILL 0 {requests[len(prompts)-1]}]]" if len(prompts) <= 3 else "已读取资料"
            return answer, "00000000-1234-4000-a000-000000000012"
        self.service.runner = runner
        self.send("@gpt 阅读需要的资料")
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual(len(prompts), 4)
        self.assertNotIn("notes.txt", prompts[0])
        self.assertNotIn("不要调用终端或文件工具", prompts[0])
        self.assertIn("notes.txt", prompts[1])
        self.assertNotIn("only after the agent asks", prompts[1])
        self.assertIn("only after the agent asks", prompts[2])
        self.assertIn("路径不在本轮获准", prompts[3])
        self.assertTrue(all("unselected content" not in msg for msg in prompts))

    def test_zip_is_one_folder_and_preserves_the_original_layout(self):
        entries = [("guide/refs/guide.txt", "instructions"), ("guide/assets/template.bin", b"\xff\x03")]
        pack = zipped(entries)
        item = self.api("POST", "/api/skills/import?name=guide.zip", pack, content_type="application/zip")
        dest = Path(item["path"])
        self.assertTrue(dest.is_dir())
        self.assertEqual(dest.name, "guide")
        self.assertEqual((dest / "refs/guide.txt").read_text("utf8"), "instructions")
        self.assertEqual((dest / "assets/template.bin").read_bytes(), b"\xff\x03")
        self.assertEqual([i["path"] for i in self.api("GET", "/api/skills")["skills"]], [str(dest)])

    def test_uploaded_skill_preserves_resources_for_a_different_project(self):
        script = b"print('fixture script')\n"
        template = "验收模板\n".encode()
        image = bytes(range(256)) * 520
        body = "---\nname: kit\n---\nInspect ${CLAUDE_SKILL_DIR}/assets/sample.bin"
        archive = zipped([("SKILL.md", body),
                          ("scripts/check.py", script), ("templates/报告.txt", template),
                          ("assets/sample.bin", image)])
        item = self.api("POST", "/api/skills/import?name=release.zip", archive, content_type="application/zip")
        self.assertEqual(item["skill_id"], "library:shared/release")
        self.rid = self.service.create("second-project")["id"]
        self.base = "/api/chats/" + self.rid
        self.assertIn(item, self.api("GET", "/skills")["skills"])
        self.assertEqual(self.api("GET", "/discussion")["skill_injections"], [])
        self.api("PATCH", "/discussion", {"max_rounds": 1, "steps": [{"role": "backend", "seat": "gpt"}],
            "skill_injections": [{"skill_id": item["skill_id"], "seats": ["gpt"], "stages": ["backend"]}]})
        self.send("实现后端")
        runs = self.wait(lambda s: any(r["role"] == "backend" and r["status"] == "completed" for r in s["runs"]))["runs"]
        run, = [r for r in runs if r["role"] == "backend"]
        self.assertEqual(run["injected_skill_ids"], [item["skill_id"]])
        prompt, = [p for actor, role, p, _ in self.calls if actor == "gpt" and role == "backend"]
        resource_dir = Path(next(line.removeprefix("Skill 资源目录：") for line in prompt.splitlines()
                                 if line.startswith("Skill 资源目录：")))
        self.assertNotIn("Inspect ", prompt)
        self.assertNotIn("assets/sample.bin", prompt)
        self.assertEqual((resource_dir / "SKILL.md").read_text("utf8"), body)
        self.assertNotIn("fixture script", prompt)
        for name, expected in (("scripts/check.py", script), ("templates/报告.txt", template), ("assets/sample.bin", image)):
            self.assertEqual((resource_dir / name).read_bytes(), expected)

    def test_import_package_and_select_it_from_another_project(self):
        source = self.service.workspace(self.rid) / "review-check"
        references = source / "references"
        references.mkdir(parents=True)
        (references / "example.txt").write_bytes(b"fixture reference")
        body = "---\nname: Review check\ndescription: Verify receipts\n---\nKeep the original message ID."
        (source / "SKILL.md").write_bytes(body.encode("utf-8-sig"))
        item = self.api("POST", "/api/skills/import", {"path": str(source)})
        self.assertEqual((item["skill_id"], item["source"], item["name"], item["description"]),
                         ("library:shared/review-check", "library", "review-check", ""))
        saved = Path(item["path"])
        self.assertTrue(saved.is_relative_to(self.service.root))
        self.assertNotEqual(saved, source)
        self.assertEqual((saved / "SKILL.md").read_bytes(), body.encode("utf-8-sig"))
        self.assertEqual((saved / "references/example.txt").read_bytes(), b"fixture reference")
        (source / "SKILL.md").unlink()
        self.assertEqual(self.api("GET", "/api/skills")["skills"], [item])
        self.assertIn(item, self.api("GET", "/skills")["skills"])
        self.assertEqual(self.api("GET", "/discussion")["skill_injections"], [])

        first = self.rid
        self.rid = self.service.create("another-project")["id"]
        self.base = "/api/chats/" + self.rid
        self.assertNotEqual(self.service.workspace(first), self.service.workspace(self.rid))
        self.assertIn(item, self.api("GET", "/skills")["skills"])
        rule = {"skill_id": item["skill_id"], "seats": ["gpt"], "stages": ["direct"]}
        self.api("PATCH", "/discussion", {"skill_injections": [rule]})
        self.send("@gpt 核对回执")
        run = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")["runs"][-1]
        self.assertEqual(run["injected_skill_ids"], [item["skill_id"]])
        self.assertNotIn("Keep the original message ID.", self.calls[-1][2])
        self.assertIn(str(saved), self.calls[-1][2])
        self.assertEqual(self.api("GET", "/api/chats/" + first + "/discussion")["skill_injections"], [])

    def test_local_skill_archive_and_browser_zip_use_the_same_library(self):
        source = self.root / "release.skill"
        source.write_bytes(zipped([("__MACOSX/._kit", b"metadata"), ("./kit/skill.md", "Use templates/page.html"),
                                   ("kit/templates/page.html", "<main/>"), ("kit/assets/empty/", b"")]))
        item = self.api("POST", "/api/skills/import", {"path": str(source)})
        self.assertEqual(item["skill_id"], "library:shared/release")
        dest = Path(item["path"]) / "kit"
        self.assertIn("skill.md", {p.name for p in dest.iterdir()})
        self.assertEqual((dest / "templates/page.html").read_bytes(), b"<main/>")
        self.assertTrue((dest / "assets/empty").is_dir())
        self.assertFalse((dest.parent / "__MACOSX").exists())
        replacement = zipped([("SKILL.md", "replacement")])
        with self.assertRaises(HTTPError) as caught:
            self.api("POST", "/api/skills/import?name=other.skill&slug=release", replacement, content_type="application/zip")
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual((dest / "skill.md").read_bytes(), b"Use templates/page.html")
        other = self.api("POST", "/api/skills/import?name=other.skill", replacement, content_type="application/zip")
        self.assertEqual(other["skill_id"], "library:shared/other")

    def test_invalid_archives_do_not_publish_partial_files(self):
        link = zipfile.ZipInfo("references/linked")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        manifest = ("SKILL.md", "fixture")
        for contents in ([manifest, ("../escape", "x")], [manifest, (r"..\escape", "x")],
                         [manifest, ("C:/escape", "x")], [manifest, ("path:stream", "x")],
                         [manifest, (link, "../outside")], [manifest, ("skill.MD", "shadow")]):
            with self.subTest(member=contents[-1][0]), self.assertRaises(HTTPError) as caught:
                self.api("POST", "/api/skills/import?name=kit.zip", zipped(contents), content_type="application/zip")
            self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(HTTPError) as caught:
            self.api("POST", "/api/skills/import?name=kit.zip", b"not a zip", content_type="application/zip")
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(list(self.service.skill_library.iterdir()), [])

    def test_archive_expansion_is_bounded_before_publication(self):
        payload = zipped([("SKILL.md", "test"), ("data", b"12345")])
        for setting, value in (("MAX_ARCHIVE_BYTES", len(payload) - 1), ("MAX_ARCHIVE_ENTRIES", 1),
                               ("MAX_EXPANDED_BYTES", 8)):
            with self.subTest(setting=setting), patch("backend.skills." + setting, value), self.assertRaises(HTTPError) as caught:
                self.api("POST", "/api/skills/import?name=kit.zip", payload, content_type="application/zip")
            self.assertEqual(caught.exception.code, 413)
        self.assertEqual(self.api("GET", "/api/skills")["skills"], [])

    def test_single_file_and_pasted_markdown_are_persistent_and_work_in_classic_rooms(self):
        source = self.root / "incoming"
        source.mkdir()
        (source / "sibling.txt").write_text("unrelated", encoding="utf8")
        file = source / "SKILL.md"
        file.write_text("独立文档", encoding="utf8")
        single = self.api("POST", "/api/skills/import", {"path": str(file), "slug": "standalone"})
        self.assertEqual({p.name for p in Path(single["path"]).iterdir()}, {"SKILL.md"})

        body = "---\nname: intake-note\n---\n采集可验证的示例。"
        item = self.api("POST", "/api/skills/import", {"content": body})
        self.assertEqual((Path(item["path"]) / "SKILL.md").read_text("utf8"), body)
        self.api("PATCH", "/discussion", {"skill_injections": [
            {"skill_id": item["skill_id"], "seats": ["gemini"], "stages": ["idea"]}]})
        self.service.post(self.rid, {"text": "讨论验收", "client_id": "import-classic"})
        run = self.wait(lambda s: s["runs"] and s["runs"][0]["status"] == "completed")["runs"][0]
        self.assertEqual(run["injected_skill_ids"], [item["skill_id"]])
        self.assertIn(item["path"], self.calls[0][2])
        self.assertNotIn("采集可验证的示例。", self.calls[0][2])

    def test_invalid_import_does_not_publish_or_change_existing_files(self):
        invalid = self.root / "invalid/SKILL.md"
        invalid.parent.mkdir()
        invalid.write_bytes(b"\xff")
        (self.root / "SKILL.md").write_text("Source contains the shared library.", "utf8")
        for payload in ({}, {"path": str(invalid)}, {"path": str(self.root / "missing")},
                        {"path": str(self.root)}, {"path": "relative/SKILL.md"},
                        {"slug": "../outside", "content": "body"}, {"slug": "CON", "content": "body"},
                        {"slug": "blank", "content": " "}, {"content": "unnamed"},
                        {"path": str(invalid), "content": "two sources"}):
            with self.subTest(payload=payload), self.assertRaises(HTTPError) as caught:
                self.api("POST", "/api/skills/import", payload)
            self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.api("GET", "/api/skills")["skills"], [])
        self.assertFalse((self.root / "outside").exists())

    def test_shared_catalog_survives_a_service_restart_without_a_project(self):
        data = self.root / "fresh-workbench"
        with closing(RoomService(data, runner=self.run_turn, native_store=False)) as first:
            status, item = first.framework.route("POST", "/api/skills/import", {"slug": "check", "content": "验收"})
            self.assertEqual(status, 201)
        with closing(RoomService(data, runner=self.run_turn, native_store=False)) as reopened:
            status, catalog = reopened.framework.route("GET", "/api/skills", {})
            self.assertEqual(status, 200)
            self.assertEqual(catalog["skills"], [item])
            self.assertEqual((Path(item["path"]) / "SKILL.md").read_text("utf8"), "验收")

    def test_same_slug_cannot_overwrite_a_concurrent_import(self):
        def submit(value):
            try:
                self.api("POST", "/api/skills/import", {"slug": "shared-name", "content": value})
            except HTTPError as exc:
                return exc.code, value
            return "created", value

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(submit, ("first", "second")))
        self.assertEqual(set(results), {"created", 409})
        item, = self.api("GET", "/api/skills")["skills"]
        self.assertEqual((Path(item["path"]) / "SKILL.md").read_text("utf8"), results["created"])


class SkillReaderTests(unittest.TestCase):
    def test_native_stdio_tool_reads_pages_only_with_a_current_grant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "selected"
            folder.mkdir()
            outside = root / "private"
            outside.write_bytes(b"private")
            os.link(outside, folder / "alias")
            payload = b"\xff" * skill_reader.PAGE_BYTES + b"\xfe"
            binary = folder / "asset.bin"
            binary.write_bytes(payload)
            def exchange(command, calls):
                messages = [dict(jsonrpc="2.0", id=i, method=m, params=p) for i, (m, p) in enumerate(calls)]
                reply = subprocess.run([command["command"], *command["args"]], check=True, capture_output=True,
                                       input="".join(json.dumps(m) + "\n" for m in messages), text=True,
                                       encoding="utf8", timeout=10)
                return [json.loads(line) for line in reply.stdout.splitlines()]
            def read(path, offset=0):
                return "tools/call", {"name": "browse_skill", "arguments": {"path": str(path), "offset": offset}}
            with skill_reader.grant([str(folder)]) as command:
                replies = exchange(command, [("initialize", {"protocolVersion": "2025-03-26"}), ("tools/list", {}),
                    read(folder), read(binary), read(binary, skill_reader.PAGE_BYTES),
                    read(outside), read(folder / ".." / "private"), read(folder / "alias"),
                    ("tools/call", {"name": "write", "arguments": {"path": str(binary)}})])
                self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["browse_skill"])
                directory, first, last = [json.loads(r["result"]["content"][0]["text"]) for r in replies[2:5]]
                self.assertIn("asset.bin", directory["entries"])
                self.assertEqual(first["next_offset"], skill_reader.PAGE_BYTES)
                self.assertIsNone(last["next_offset"])
                self.assertEqual(base64.b64decode(first["base64"]) + base64.b64decode(last["base64"]), payload)
                self.assertTrue(all(r["result"]["isError"] for r in replies[5:8]))
                self.assertIn("error", replies[8])
            self.assertTrue(exchange(command, [read(binary)])[0]["result"]["isError"])
