import base64
import hashlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tests.test_framework import FrameworkFixture


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=")
GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")


class WorkbenchMediaTests(FrameworkFixture, unittest.TestCase):
    png, gif = PNG, GIF

    def library_url(self):
        return "/api/projects/" + self.service.snapshot(self.rid)["room"]["project_id"] + "/file-library"

    def test_switching_storage_root_keeps_old_file_in_place_and_tree_opens_one_level(self):
        self.use_http()
        lib = self.library_url()
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        first = Path(self.enterContext(tempfile.TemporaryDirectory()))
        second = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root_url = "/api/file-library/root"
        tree_url = "/api/file-library/tree"
        self.api("PATCH", root_url, {"path":str(first)})
        (first / "ordinary" / "nested").mkdir(parents=True)
        (first / "ordinary" / "nested" / "example.md").write_text("example", encoding="utf8")
        old = self.api("POST", lib + "/files?name=old.zip&folder=design/review", b"first archive",
                       content_type="application/zip")
        archive = first / pid / "files.sqlite3"
        self.assertTrue(archive.is_file())
        digest = hashlib.sha256(archive.read_bytes()).digest()
        def children(path=""):
            return self.api("GET", tree_url + "?" + urlencode({"path":path}))["entries"]
        self.assertEqual({e["name"] for e in children()}, {pid,"ordinary"})
        self.assertEqual([(e["name"], e["kind"]) for e in children(pid)], [("design","directory")])
        self.assertEqual([e["name"] for e in children(pid + "/design")], ["review"])
        self.assertEqual([e["id"] for e in children(pid + "/design/review")], [old["id"]])
        self.assertEqual([e["name"] for e in children("ordinary/nested")], ["example.md"])
        self.api("PATCH", root_url, {"path":str(second)})
        self.assertEqual(Path(self.api("GET", root_url)["path"]), second.resolve())
        self.assertEqual(children(), [])
        new = self.api("POST", lib + "/files?name=new.pdf", b"second archive", content_type="application/pdf")
        self.assertTrue((second / pid / "files.sqlite3").is_file())
        self.assertEqual([e["id"] for e in children(pid)], [new["id"]])
        self.assertEqual(hashlib.sha256(archive.read_bytes()).digest(), digest)
        self.assertEqual(self.api("GET", lib + "/files/" + old["id"]), b"first archive")
        self.assertEqual(self.api("GET", lib + "/files/" + new["id"]), b"second archive")
        self.api("PATCH", root_url, {"path":str(first)})
        self.assertEqual([e["id"] for e in children(pid + "/design/review")], [old["id"]])
        for path in ("../", str(second), pid + "/../../outside"):
            with self.assertRaises(HTTPError):
                children(path)

    def test_project_archives_are_independent_and_offline_root_does_not_redirect_reads(self):
        self.use_http()
        roots = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, alternate = roots / "one", roots / "two"
        source.mkdir()
        alternate.mkdir()
        original = self.api("GET", "/api/file-library/root")
        with patch("backend.workbench.choose_directory", return_value=str(source)) as picker:
            chosen = self.api("POST", "/api/project-folders/pick", {"purpose":"library","path":original["path"]})
            self.assertIn("资料库", picker.call_args.args[0])
        self.assertEqual(self.api("GET", "/api/file-library/root"), original)
        self.api("PATCH", "/api/file-library/root", chosen)
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        other = self.service.create()["id"]
        other_pid = self.service.snapshot(other)["room"]["project_id"]
        a = self.api("POST", self.library_url() + "/files?name=a", b"abc", content_type="application/octet-stream")["id"]
        b = self.api("POST", f"/api/projects/{other_pid}/file-library/files?name=a", b"xyz",
                     content_type="application/octet-stream")["id"]
        for project, fid, raw in ((pid,a,b"abc"),(other_pid,b,b"xyz")):
            with closing(sqlite3.connect(source / project / "files.sqlite3")) as archive:
                self.assertEqual(archive.execute("SELECT file_id,data FROM attachment_chunks").fetchall(), [(fid, raw)])
        self.api("PATCH", "/api/file-library/root", {"path":str(alternate)})
        offline = roots / "unmounted"
        source.rename(offline)
        with self.assertRaises(HTTPError) as unavailable:
            self.api("GET", self.library_url() + "/files/" + a)
        self.assertEqual(unavailable.exception.code, 503)
        self.assertFalse(source.exists())
        self.assertFalse((alternate / pid).exists())
        offline.rename(source)
        self.assertEqual(self.api("GET", self.library_url() + "/files/" + a), b"abc")
        with self.assertRaises(HTTPError) as stale:
            self.api("GET", "/api/file-library/tree?" + urlencode({"root":chosen["path"]}))
        self.assertEqual(stale.exception.code, 409)

    def test_private_draft_removal_reclaims_only_its_owned_bytes(self):
        self.use_http()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api("PATCH", "/api/file-library/root", {"path":str(root)})
        keep = self.api("POST", self.library_url() + "/files?name=same", b"keep", content_type="text/plain")
        draft = self.api("POST", "/attachments?name=same", b"remove", content_type="text/plain")
        self.api("DELETE", "/attachments/" + draft["id"])
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        with closing(sqlite3.connect(root / pid / "files.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT file_id,data FROM attachment_chunks").fetchall(), [(keep["id"], b"keep")])

    def test_root_switch_during_upload_and_preexisting_unrelated_database(self):
        from backend.projects import file_library

        self.use_http()
        first = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        second = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.api("PATCH", "/api/file-library/root", {"path":str(first)})
        pid = self.service.snapshot(self.rid)["room"]["project_id"]
        reading, resume = threading.Event(), threading.Event()
        class SlowUpload(io.BytesIO):
            def read(self, size):
                reading.set()
                if not resume.wait(4):
                    raise TimeoutError("上传未被释放")
                return super().read(size)
        with ThreadPoolExecutor(max_workers=1) as pool:
            upload = pool.submit(file_library.store, self.service, pid, None, "old", "text/plain", SlowUpload(b"old"), 3)
            try:
                self.assertTrue(reading.wait(2))
                self.api("PATCH", "/api/file-library/root", {"path":str(second)})
            finally:
                resume.set()
            entry = upload.result(timeout=5)
        self.assertTrue((first / pid / "files.sqlite3").is_file())
        self.assertFalse((second / pid).exists())
        self.assertEqual(self.api("GET", self.library_url() + "/files/" + entry["id"]), b"old")
        (second / pid).mkdir()
        foreign = second / pid / "files.sqlite3"
        with closing(sqlite3.connect(foreign)) as db, db:
            db.execute("CREATE TABLE unrelated(note TEXT)")
        unchanged = hashlib.sha256(foreign.read_bytes()).digest()
        with self.assertRaises(HTTPError) as conflict:
            self.api("POST", self.library_url() + "/files?name=other", b"new", content_type="text/plain")
        self.assertEqual(conflict.exception.code, 409)
        self.assertEqual(hashlib.sha256(foreign.read_bytes()).digest(), unchanged)

    def test_project_library_download_resumes_across_storage_chunks(self):
        self.use_http()
        library = self.library_url()
        raw = b"PK\x03\x04" + bytes(range(256)) * 1025
        entry = self.api("POST", library + "/files?name=bundle.zip", raw, content_type="application/zip")
        self.assertEqual((entry["name"], entry["size"], entry["sha256"]),
                         ("bundle.zip", len(raw), hashlib.sha256(raw).hexdigest()))
        self.assertEqual([i["id"] for i in self.api("GET", library + "/files")["files"]], [entry["id"]])
        path = library + "/files/" + entry["id"]
        split = 250001
        self.assertEqual(self.api("GET", path + f"?offset=0&limit={split}") +
                         self.api("GET", path + f"?offset={split}&limit=20000"), raw)
        with self.assertRaises(HTTPError) as bounds:
            self.api("GET", path + f"?offset={len(raw)+1}")
        self.assertEqual(bounds.exception.code, 416)

    def test_stateless_reader_can_compare_requested_parts_without_replaying_revoked_content(self):
        self.use_http()
        lib = self.library_url()
        fid = self.api("POST", lib + "/files?name=pair.txt", b"left-right", content_type="text/plain")["id"]
        prompts = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            prompts.append(prompt)
            if len(prompts) == 1:
                return f"[[READ_LIBRARY {fid} 0 4]]", None
            if len(prompts) == 2:
                return f"[[READ_LIBRARY {fid} 5 5]]", None
            if len(prompts) == 3:
                self.api("PATCH", lib + "/access", {"mode":"selected","seats":[]})
                return f"[[READ_LIBRARY {fid} 3 2]]", None
            return "结束", None
        self.service.runner = runner
        self.send("核对两段", targets=["gpt"])
        self.wait(lambda s:s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertIn('"data": "left"', prompts[2])
        self.assertIn('"data": "right"', prompts[2])
        self.assertIn('"code": 403', prompts[3])
        self.assertNotIn('"data":', prompts[3])

    def test_library_tool_checks_room_and_seat_again_after_each_chunk(self):
        self.use_http()
        lib = self.library_url()
        other = self.api("POST", lib.removesuffix("file-library") + "chats", {"title":"另一群"})["id"]
        fid = self.api("POST", lib + "/files?name=notes.txt", b"private-contents", content_type="text/plain")["id"]
        allowed = {"mode":"selected", "seats":[{"chat_id":self.rid, "participant_id":"gpt"}]}
        self.assertEqual(self.api("PATCH", lib + "/access", allowed), allowed)
        seen = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            self.assertFalse(options.get("settings", {}).get("input_images"))
            if "本次工具回执" not in prompt:
                self.assertNotIn("private-contents", prompt)
                return "先查目录\n[[LIST_LIBRARY 1]]", "fixture"
            receipt = json.loads(prompt.split("本次工具回执\n")[-1])
            seen.append(receipt)
            if "files" in receipt or len(seen) == 1 and not receipt["ok"]:
                return f"[[READ_LIBRARY {fid} 0 7]]", "fixture"
            if receipt["ok"]:
                self.api("PATCH", lib + "/access", {"mode":"selected", "seats":[]})
                return f"[[READ_LIBRARY {fid} 7 8]]", "fixture"
            return "结束", "fixture"
        self.service.runner = runner
        self.send("读取资料", targets=["gpt"])
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual([f["id"] for f in seen[0]["files"]], [fid])
        self.assertEqual((seen[1]["data"], seen[1]["next_offset"], seen[1]["eof"]), ("private", 7, False))
        self.assertFalse(seen[2]["ok"])
        self.api("PATCH", lib + "/access", allowed)
        seen.clear()
        self.base = "/api/chats/" + other
        self.rid = other
        self.send("同名席位尝试查询", targets=["gpt"])
        self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual([r["ok"] for r in seen], [False, False])
        self.assertNotIn("notes.txt", str(seen))

    def test_late_directed_file_needs_both_delivery_receipts_for_this_run(self):
        from backend import framework, media
        from backend.projects import file_library
        from backend.workbench import ApiError
        from tests.test_workflows import graph

        def upload(name):
            return file_library.store(self.service, None, self.rid, name, "text/plain", io.BytesIO(b"data"), 4)["id"]

        late, unsent, other, private, public = map(upload, ("late", "unsent", "other", "private", "public"))
        self.api("PUT", "/workflow", dict(graph=graph(), revision=self.api("GET", "/workflow")["revision"]))
        # Hold the worker lock to observe exactly what is visible before and after request_sent.
        with self.service.tx() as db:
            self.api("POST", "/workflow/runs", dict(request_id="late-file"))
            room = self.service.find(db, self.rid)
            task = db.execute("SELECT * FROM runs WHERE room_id=?", (self.rid,)).fetchone()
            run, prompt, _ = self.service.framework.claim(db, task)
            # Another request for this seat must stay outside the cutoff, even if it precedes the supplement.
            self.send("单独排队", targets=["gpt"], attachment_ids=[unsent])
            self.send("别的席位", targets=["claude"], task="write", attachment_ids=[other])
            note = self.send("本轮补充", targets=["gpt"], task="write", attachment_ids=[late])["seq"]
            framework.outbound_prompt(db, room, run, prompt)
            self.assertIn(late, media.reference_note(db, room, run))
            self.assertGreater(note, run["cutoff"])

            def read(fid):
                return file_library.tool_receipt(self.service, db, room, run, f"[[READ_LIBRARY {fid} 0 4]]")

            self.assertEqual(read(late)["code"], 404)
            self.service.record_delivery(run)
            receipt = read(late)
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(receipt["data"], "data")
            auth = file_library.authorization(self.service, run, late)
            self.assertEqual(file_library.run_download(self.service, run["id"], late, auth, {}, "bytes=0-1")[1], b"da")
            secret = framework.tagged(db, self.rid, "whisper", "user", "私聊", visibility="private", targets=["gpt"])
            media.bind(db, self.rid, secret, [private])
            self.send("共享", attachment_ids=[public])
            catalog = file_library.tool_receipt(self.service, db, room, run, "[[LIST_LIBRARY 1]]")
            self.assertEqual({f["id"] for f in catalog["files"]}, {late, public})
            for fid in (unsent, other, private):
                self.assertEqual(read(fid)["code"], 404)

            # Neither half of a delivery is sufficient, even when the in-memory turn still lists this ID.
            db.execute("UPDATE runs SET supplement_ids='[]' WHERE id=?", (run["id"],))
            self.assertEqual(read(late)["code"], 404)
            db.execute("UPDATE runs SET supplement_ids=? WHERE id=?", (run["supplement_ids"], run["id"]))
            db.execute("UPDATE attachment_deliveries SET status='pending' WHERE run_id=?", (run["id"],))
            self.assertEqual(read(late)["code"], 404)
            db.execute("UPDATE attachment_deliveries SET status='referenced' WHERE run_id=?", (run["id"],))
            file_library.access(db, room["project_id"], {"mode": "selected", "seats": []})
            for fid in (late, public):
                self.assertEqual(read(fid)["code"], 403)
            with self.assertRaises(ApiError) as revoked:
                file_library.run_download(self.service, run["id"], late, auth, {}, "bytes=2-3")
            self.assertEqual(revoked.exception.code, 403)

    def test_requested_download_rechecks_grant_each_range_and_expires_with_run(self):
        self.use_http()
        lib = self.library_url()
        raw = b"%PDF-" + bytes(range(256)) * 1153
        fid = self.api("POST", lib + "/files?name=manual.pdf", raw, content_type="application/pdf")["id"]
        handle, observed = {}, []
        def fetch(span, auth):
            req = Request(handle["url"], headers={"Range":span, "Authorization":auth})
            with urlopen(req, timeout=2) as response:
                return response.status, response.headers["Content-Range"], response.read()
        def runner(actor, role, prompt, native, cwd, callback, cancel, **opts):
            if "本次工具回执" not in prompt:
                return f"[[DOWNLOAD_LIBRARY {fid}]]", "fixture"
            handle.update(json.loads(prompt.split("本次工具回执\n")[-1]))
            observed.append(fetch("bytes=0-99", handle["authorization"]))
            owner_url = handle["url"].split("/api/file-downloads/")[0] + lib
            for request in (Request(owner_url + "/files/" + fid), Request(owner_url + "/access"),
                            Request(owner_url + "/files/" + fid, headers={"Authorization":handle["authorization"]})):
                with self.assertRaises(HTTPError) as denied:
                    urlopen(request, timeout=2)
                self.assertEqual(denied.exception.code, 403)
            with self.assertRaises(HTTPError) as forged:
                fetch("bytes=100-199", "Bearer invalid")
            self.assertEqual(forged.exception.code, 403)
            self.api("PATCH", lib + "/access", {"mode":"selected","seats":[]})
            with self.assertRaises(HTTPError) as revoked:
                fetch("bytes=100-199", handle["authorization"])
            self.assertEqual(revoked.exception.code, 403)
            self.api("PATCH", lib + "/access", {"mode":"all"})
            observed.append(fetch("bytes=100-199", handle["authorization"]))
            return "取完所需部分", "fixture"
        self.service.runner = runner
        self.send("只取资料前200字节", targets=["gpt"])
        snapshot = self.wait(lambda s: s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual(observed, [(206, f"bytes 0-99/{len(raw)}", raw[:100]),
                                    (206, f"bytes 100-199/{len(raw)}", raw[100:200])])
        self.assertNotIn(handle["authorization"], json.dumps(snapshot))
        with self.assertRaises(HTTPError) as expired:
            fetch("bytes=200-299", handle["authorization"])
        self.assertEqual(expired.exception.code, 403)

    def test_catalog_is_project_scoped_and_invalid_grants_do_not_replace_valid_ones(self):
        self.use_http()
        lib = self.library_url()
        seat = {"chat_id":self.rid, "participant_id":"gpt"}
        saved = self.api("PATCH", lib + "/access", {"mode":"selected", "seats":[seat]})
        other_room = self.service.create()["id"]
        other = "/api/projects/" + self.service.snapshot(other_room)["room"]["project_id"] + "/file-library"
        for item in ({"chat_id":other_room, "participant_id":"gpt"}, dict(seat, participant_id="absent")):
            with self.assertRaises(HTTPError) as bad:
                self.api("PATCH", lib + "/access", {"mode":"selected", "seats":[item]})
            self.assertEqual(bad.exception.code, 400)
            self.assertEqual(self.api("GET", lib + "/access"), saved)
        fid = self.api("POST", lib + "/files?name=empty.bin", b"", content_type="application/octet-stream")["id"]
        self.assertEqual(self.api("GET", lib + "/files/" + fid), b"")
        self.assertEqual(self.api("GET", other + "/files")["files"], [])
        for path in (other + "/files/" + fid, lib + "/files/" + fid + "?limit=0",
                     lib + "/files/" + fid + "?limit=262145", lib + "/files/" + fid + "?offset=-1"):
            with self.assertRaises(HTTPError) as rejected:
                self.api("GET", path)
            self.assertEqual(rejected.exception.code, 404 if path.startswith(other) else 400)
        with self.assertRaises(HTTPError) as foreign:
            self.api("POST", "/api/chats/" + other_room + "/messages",
                     {"text":"借用 ID", "client_request_id":"foreign", "attachment_ids":[fid]})
        self.assertEqual(foreign.exception.code, 400)

    def test_shared_file_can_be_referenced_from_another_chat_and_classic_runner_reads_on_request(self):
        self.use_http()
        lib = self.library_url()
        entry = self.api("POST", "/attachments?name=small.zip", b"PK\x03\x04", content_type="application/zip")
        self.send("", mode="note", attachment_ids=[entry["id"]])
        other = self.api("POST", lib.removesuffix("file-library") + "chats", {"participants": []})["id"]
        calls = []
        def classic(actor, role, prompt, native, cwd, callback, cancel, **opts):
            calls.append(prompt)
            self.assertFalse(opts.get("settings", {}).get("input_images"))
            if len(calls) == 1:
                return f"[[READ_LIBRARY {entry['id']} 1 2]]", "native"
            return "核对完毕", "native"
        self.service.runner = classic
        self.rid, self.base = other, "/api/chats/" + other
        self.send("查看压缩包信息", attachment_ids=[entry["id"]])
        snap = self.wait(lambda s:s["runs"] and s["runs"][-1]["status"] == "completed")
        self.assertEqual(snap["runs"][-1]["role"], "intake")
        self.assertIn(entry["id"], calls[0])
        self.assertNotIn("UEsDBA==", calls[0])
        part = json.loads(calls[1].split("本次工具回执\n")[-1])
        self.assertEqual((base64.b64decode(part["data"]), part["next_offset"], part["eof"]), (b"K\x03", 3, False))

    def test_project_image_is_frozen_and_explicit_forward_to_group_does_not_publish_private_text(self):
        self.use_http()
        output = self.service.workspace(self.rid) / "draft.png"
        output.write_bytes(self.png)
        attachment = self.api("POST", "/attachments/from-file", {"path": output.name})
        output.write_bytes(b"changed on disk")
        aid = attachment["id"]
        source = self.send("只给原席位的说明", targets=["gpt"], visibility="private", attachment_ids=[aid])["seq"]
        self.wait(lambda s: bool(self.calls))
        self.api("PATCH", "/discussion", {"max_rounds":1,"manual_approval":True})
        packet = dict(client_request_id="publish-selected", from_participant="gpt", visibility="public",
                      attachment_ids=[aid], text="只看所选图片")
        seq = self.api("POST", f"/events/{source}/forward", packet)["seq"]
        self.assertEqual(self.api("POST", f"/events/{source}/forward", packet)["seq"], seq)
        snap = self.wait(lambda s:s["room"]["phase"] == "awaiting_approval")
        forwarded = next(e for e in snap["events"] if e["id"] == seq)
        self.assertEqual((forwarded["text"], forwarded["forwarded_from"]), (packet["text"], source))
        self.assertNotIn("只给原席位的说明", json.dumps(snap, ensure_ascii=False))
        self.assertEqual(self.api("GET", f"/attachments/{aid}?event_id={seq}"), self.png)
        self.assertGreaterEqual(len({d["participant_id"] for d in snap["attachment_deliveries"]
                                    if d["status"] == "referenced" and d["attachment_id"] == aid}), 2)
        http_snapshot = self.api("GET", self.base)
        self.assertEqual(http_snapshot["attachment_deliveries"], snap["attachment_deliveries"])
        self.assertEqual(http_snapshot["chat"]["pause_state"], "idle")
        with self.assertRaises(HTTPError) as bound:
            self.api("DELETE", "/attachments/" + aid)
        self.assertEqual(bound.exception.code, 409)
        library = self.library_url()
        self.api("DELETE", self.base)
        self.assertEqual(self.api("GET", library + "/files/" + aid), self.png)
        self.assertEqual(output.read_bytes(), b"changed on disk")

    def test_http_image_request_shapes_preserve_bytes_and_mime(self):
        from backend.agents import model_providers

        image = self.root / "sample.gif"
        image.write_bytes(self.gif)
        data = base64.b64encode(self.gif).decode()
        for protocol, api in (("openai_compatible","chat"), ("openai_compatible","responses"),
                              ("gemini_api",None), ("anthropic",None), ("ollama",None)):
            with self.subTest(protocol=protocol, api=api):
                opts = {"model":"fixture","input_images":[{"mime":"image/gif","path":image}],"api":api}
                _, body = model_providers.request_body({"protocol":protocol,"base_url":"http://localhost"}, opts, "看图")
                if protocol == "openai_compatible":
                    part = body["input"][0]["content"][1]["image_url"] if api == "responses" else body["messages"][0]["content"][1]["image_url"]["url"]
                    self.assertEqual(part, "data:image/gif;base64,"+data)
                elif protocol == "gemini_api":
                    self.assertEqual(body["contents"][0]["parts"][1]["inlineData"], {"mimeType":"image/gif","data":data})
                elif protocol == "anthropic":
                    self.assertEqual(body["messages"][0]["content"][1]["source"], {"type":"base64","media_type":"image/gif","data":data})
                else:
                    self.assertEqual(body["messages"][0]["images"], [data])
        with self.assertRaisesRegex(ValueError, "图片"):
            model_providers.request_body({"protocol":"webhook"}, opts, "看图")

    def test_only_file_references_follow_the_approved_contract(self):
        self.use_http()
        self.api("PATCH", "/discussion", dict(manual_approval=True, max_rounds=1))
        self.join = threading.Event()
        self.addCleanup(self.join.set)
        aid = self.api("POST", "/attachments?name=design.png", self.png, content_type="image/png")["id"]
        seen = {}
        def runner(actor, role, prompt, *args, **opts):
            self.assertFalse(opts.get("settings", {}).get("input_images"))
            seen[role] = prompt
            return self.run_turn(actor, role, prompt, *args, **opts)
        self.service.runner = runner
        seq = self.send("", attachment_ids=[aid])["seq"]
        self.wait(lambda s: bool(s["runs"]))
        self.join.set()
        self.wait(lambda s:s["room"]["phase"] == "awaiting_approval")
        extra = self.api("POST", "/attachments?name=review.gif", self.gif, content_type="image/gif")["id"]
        self.send("", attachment_ids=[extra])
        self.api("POST", "/proposals/1/approve", {})
        done = self.wait(lambda s:s["room"]["phase"] == "done")
        for role in ("backend", "review"):
            for fid in (aid, extra):
                self.assertIn(fid, seen[role])
            for raw in (self.png, self.gif):
                self.assertNotIn(base64.b64encode(raw).decode(), seen[role])
        self.assertTrue(any(r["event_id"] == seq and r["status"] == "referenced" for r in done["attachment_deliveries"]))

    def test_unavailable_login_records_unsent_image_and_draft_can_be_removed(self):
        self.use_http()
        item = self.api("POST", "/attachments?name=a.gif", self.gif, content_type="image/gif")
        with patch.object(self.service.framework, "native_settings", side_effect=ValueError("请先登录")):
            self.send("", targets=["gpt"], attachment_ids=[item["id"]])
            snap = self.wait(lambda s:any(r["status"] == "failed" for r in s["runs"]))
        self.assertEqual(snap["attachment_deliveries"][0]["status"], "failed")
        draft = self.api("POST", "/attachments?name=b.gif", self.gif, content_type="image/gif")
        self.api("DELETE", "/attachments/" + draft["id"])
        with self.assertRaises(HTTPError):
            self.api("GET", "/attachments/" + draft["id"])

    def test_private_forward_allows_only_selected_file_to_be_read_on_request(self):
        self.use_http()
        received = []
        outcomes = []
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            self.assertFalse(options.get("settings", {}).get("input_images"))
            if "本次工具回执" not in prompt:
                received.append(prompt)
                return (f"[[READ_LIBRARY {one} 0 50]]" if actor == "claude" else "收到编号"), "fixture"
            receipt = json.loads(prompt.split("本次工具回执\n")[-1])
            outcomes.append(receipt)
            return ("已收到选定资料" if receipt["ok"] else f"[[READ_LIBRARY {two} 0 128]]"), "fixture"
        self.service.runner = runner
        one = self.api("POST", "/attachments?name=a.png", self.png, content_type="image/png")["id"]
        two = self.api("POST", "/attachments?name=b.gif", self.gif, content_type="image/gif")["id"]
        source = self.send("私聊备注", targets=["gpt"], visibility="private", attachment_ids=[one,two])["seq"]
        self.wait(lambda s: len(received) == 1)
        payload = dict(client_request_id="forward-id", from_participant="gpt", targets=["claude"],
                       visibility="private", attachment_ids=[two], text="")
        res = self.api("POST", f"/events/{source}/forward", payload)
        self.assertEqual(self.api("POST", f"/events/{source}/forward", payload)["seq"], res["seq"])
        self.wait(lambda s: len(outcomes) == 2)
        self.assertEqual(outcomes[0]["code"], 404)
        self.assertEqual(base64.b64decode(outcomes[1]["data"]), self.gif)
        self.assertIn(two, received[1])
        self.assertNotIn(one, received[1])
        self.assertNotIn("私聊备注", received[1])
        self.assertNotIn(base64.b64encode(self.gif).decode(), received[1])
        self.assertFalse(any(e.get("attachments") for e in self.service.snapshot(self.rid)["events"]))
        private = self.api("GET", "/participants/claude/private")
        event = next(e for e in private["events"] if e["id"] == res["seq"])
        self.assertEqual([m["id"] for m in event["attachments"]], [two])
        url = "/attachments/" + two + "?" + urlencode({"event_id": res["seq"]})
        with self.assertRaises(HTTPError):
            self.api("GET", url)
        self.assertEqual(self.api("GET", url + "&participant=claude"), self.gif)
    def test_history_link_opens_project_file_and_rejects_another_directory(self):
        self.use_http()
        root = self.service.workspace(self.rid)
        path = root / "src" / "带 空格.ts"
        path.parent.mkdir()
        path.write_text("one\ntwo\nthree\n", encoding="utf8")
        result = self.api("GET", "/file?" + urlencode({"path": path.as_uri() + "#L2-L3"}))
        self.assertEqual((result["path"], result["line"], result["end_line"]), ("src/带 空格.ts", 2, 3))
        self.assertIn("two", result["text"])
        self.assertEqual(self.api("GET", "/files?q=.ts")["entries"][0]["path"], result["path"])
        def runner(actor, role, prompt, native, cwd, callback, cancel, **options):
            callback("tool", {"name":"write_file","status":"DONE","paths":[result["path"]]})
            callback("tool", "write_file · DONE")
            return "可查看文件", native
        self.service.runner = runner
        self.send("列出文件", targets=["gpt"])
        self.wait(lambda s:s["runs"] and s["runs"][-1]["status"] == "completed")
        events = [e for e in self.api("GET", self.base)["events"] if e["kind"] == "tool"]
        self.assertEqual([e["tool_receipt"]["paths"] for e in events], [[result["path"]], []])
        ref = {"path": result["path"]+":2:1", "run_id": events[0]["run_id"]}
        self.assertEqual(self.api("GET", "/file?"+urlencode(ref))["line"], 2)
        import os
        if os.name == "nt":
            with patch("backend.projects.workspace_files.subprocess.Popen") as launch:
                self.assertEqual(self.api("POST", "/file/open", dict(ref, action="reveal"))["opened"], "reveal")
                self.assertEqual(launch.call_args.args[0][-1], path)
        with self.assertRaises(HTTPError) as denied:
            self.api("GET", "/file?" + urlencode({"path": str(self.root / "rooms.sqlite")}))
        self.assertEqual(denied.exception.code, 403)
