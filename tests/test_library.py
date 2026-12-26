import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from backend import room_app
from tests.test_room import fixture_runner_info


class NativeFixture:
    def __init__(self):
        self.items = {}
        self.block = None

    def delete(self, client, home, work, native):
        if self.block == client:
            raise ValueError("测试客户端正忙")
        self.items.pop((client, native), None)

    def forget_project(self, client, home, work, project):
        pass


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("backend.agents.runner_catalog.inspect_runner", side_effect=fixture_runner_info))
        self.enterContext(patch("backend.agents.runner_catalog.login_status", return_value="configured"))
        self.enterContext(patch("backend.agents.runner_catalog.scan_models", side_effect=lambda a: ("fixture", fixture_runner_info(a)["models"])))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = NativeFixture()
        self.s = room_app.RoomService(self.root / "data", runner=lambda *_: self.fail("管理会话不能派发模型"),
                                      native_store=self.store)
        self.addCleanup(self.s.close)
        self.w = self.s.workbench
        self.project = self.w.create_project({"name": "示例"})
        self.pid = self.project["id"]

    def api(self, method, path, data=None):
        return self.w.route(method, "/api/" + path, data or {})[1]

    def record_sessions(self, rid):
        # Emulate the per-seat IDs returned by a completed native dispatch.
        with self.s.tx() as db:
            for binding, actor in db.execute("SELECT id,actor FROM chats WHERE room_id=? AND active=1", (rid,)):
                sid = str(uuid.uuid4())
                route = f"{actor}|{actor}|||cli"
                db.execute("INSERT INTO session_routes(binding_id,route,native) VALUES(?,?,?)", (binding, route, sid))
                db.execute("UPDATE chats SET native=? WHERE id=?", (sid, binding))
                self.s.library.remember(db, binding, {"runner": actor, "connection": "cli", "route": route},
                                        sid, self.project["path"])
                self.store.items[actor, sid] = (self.project["path"], "已派发")

    def test_new_chats_and_legacy_sync_only_change_sidebar(self):
        room = self.api("POST", f"projects/{self.pid}/chats", {"title": "同名群"})
        rid = room["id"]
        other = self.api("POST", f"projects/{self.pid}/chats", {"title": "同名群"})["id"]
        self.assertEqual(self.s.snapshot(rid)["runs"], [])
        for data in ({}, {"pending_only": True}):
            self.assertEqual(self.api("POST", f"chats/{rid}/native-sync", data), {"synced": [], "errors": {}})
        with self.assertRaises(room_app.ApiError):
            self.api("POST", f"chats/{rid}/native-sync", {"pending_only": "false"})
        legacy = self.w.create_project({"name": "旧入口"}, legacy=True)
        self.assertEqual(self.s.snapshot(legacy["id"])["runs"], [])
        self.assertFalse(self.s.db.execute("SELECT 1 FROM session_routes").fetchone())
        self.assertFalse(self.s.db.execute("SELECT 1 FROM native_mirrors").fetchone())
        top = self.api("POST", "sidebar-folders", {"name": "课程"})["id"]
        group = self.api("POST", "sidebar-folders", {"name": "草稿", "project_id": self.pid})["id"]
        self.api("PATCH", f"projects/{self.pid}/folder", {"folder_id": top})
        self.api("PATCH", f"chats/{rid}/folder", {"folder_id": group})
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", f"chats/{rid}/folder", {"folder_id": top})
        self.assertEqual(self.api("GET", "projects")["projects"][0]["folder_id"], top)
        groups = self.api("GET", f"projects/{self.pid}/chats")["chats"]
        self.assertEqual({c["id"]: c["folder_id"] for c in groups}, {rid: group, other: None})
        self.assertEqual(self.s.workspace(rid), Path(self.project["path"]))
        self.api("DELETE", f"sidebar-folders/{group}")
        self.assertIsNone(self.s.find(self.s.db, rid)["folder_id"])
        self.assertFalse(self.store.items)

    def test_deletion_retries_native_cleanup_and_preserves_files_and_unrelated_chats(self):
        members = ["gemini", "claude", "gpt"]
        first = self.api("POST", f"projects/{self.pid}/chats", {"title": "待删", "agent_ids": members})["id"]
        last = self.api("POST", f"projects/{self.pid}/chats", {"title": "保留", "agent_ids": members})["id"]
        self.record_sessions(first)
        self.record_sessions(last)
        sentinel = Path(self.project["path"]) / "existing.txt"
        sentinel.write_text("original")
        self.store.block = "gpt"
        with self.assertRaises(room_app.ApiError):
            self.api("DELETE", "chats/" + first)
        with self.assertRaises(room_app.ApiError):
            self.s.post(first, {"text": "不要执行"})
        self.store.block = None
        self.api("DELETE", "chats/" + first)
        self.assertEqual(len(self.store.items), 3)
        self.assertEqual([r["id"] for r in self.api("GET", f"projects/{self.pid}/chats")["chats"]], [last])
        with self.s.tx() as db:
            db.execute("INSERT INTO runs(room_id,role,actor,status,source_id) VALUES(?, 'idea','gpt','running',1)", (last,))
        with self.assertRaises(room_app.ApiError):
            self.api("DELETE", "projects/" + self.pid)
        self.assertEqual(len(self.store.items), 3)
        with self.s.tx() as db:
            db.execute("UPDATE runs SET status='completed' WHERE room_id=?", (last,))
        self.api("DELETE", "projects/" + self.pid)
        self.assertEqual(self.store.items, {})
        self.assertEqual(self.api("GET", "projects")["projects"], [])
        self.assertEqual(sentinel.read_text(), "original")
        self.assertFalse(self.s.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_shared_binding_private_history_and_rotated_ids(self):
        first, second = [self.api("POST", f"projects/{self.pid}/chats", {"title": t})["id"] for t in ("甲", "乙")]
        self.record_sessions(first)
        self.record_sessions(second)
        with self.s.tx() as db:
            original = db.execute("SELECT c.id,s.route,s.native FROM chats c JOIN session_routes s ON s.binding_id=c.id "
                                  "WHERE c.room_id=? AND c.actor='gpt'", (first,)).fetchone()
            other = db.execute("SELECT id FROM chats WHERE room_id=? AND actor='gpt'", (second,)).fetchone()[0]
            db.execute("UPDATE session_routes SET native=? WHERE binding_id=?", (original["native"], other))
            db.execute("UPDATE chats SET native=? WHERE id=?", (original["native"], other))
            new_private = str(uuid.uuid4())
            bid = db.execute("INSERT INTO chats(room_id,actor,name,active) VALUES(?,'private:claude','旧私聊',0)",
                             (first,)).lastrowid
            db.execute("INSERT INTO session_routes(binding_id,route,native) VALUES(?,'claude|claude|||cli',?)",
                       (bid, new_private))
            self.store.items["claude", new_private] = (self.project["path"], "旧私聊")
        self.api("DELETE", "chats/" + first)
        self.assertIn(("gpt", original["native"]), self.store.items)
        self.assertNotIn(("claude", new_private), self.store.items)
        self.api("DELETE", "chats/" + second)
        self.assertEqual(self.store.items, {})

    def test_folder_validation_and_no_native_sync_of_existing_empty_room(self):
        project = self.w.create_project({"name": "另一个项目"})
        foreign = self.api("POST", "sidebar-folders", {"name": "资料", "project_id": project["id"]})
        top = self.api("POST", "sidebar-folders", {"name": "资料"})
        with self.assertRaises(room_app.ApiError):
            self.api("POST", "sidebar-folders", {"name": "资料"})
        self.api("PATCH", "sidebar-folders/" + top["id"], {"name": "归档"})
        with self.s.tx():
            rid = uuid.uuid4().hex
            self.w._insert_chat(self.pid, rid, "升级前的空群")
        with self.assertRaises(room_app.ApiError):
            self.api("PATCH", "chats/" + rid + "/folder", {"folder_id": foreign["id"]})
        self.assertFalse(self.store.items)
        report = self.api("POST", "projects/" + self.pid + "/native-sync")
        self.assertEqual(report, {"chats": 0, "errors": {}})
        self.assertFalse(self.store.items)
        self.assertEqual(self.s.snapshot(rid)["runs"], [])
