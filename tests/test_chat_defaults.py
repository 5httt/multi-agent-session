import json
import unittest
from urllib.error import HTTPError

from backend.room_app import RoomService
from tests.test_framework import FrameworkFixture


class ChatDefaultTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()
        self.pid = self.api("GET", self.base)["chat"]["project_id"]
        self.url = f"/api/projects/{self.pid}/chats"

    def test_builtin_pair_routes_and_reset(self):
        initial = self.api("GET", "/api/chat-defaults")
        self.assertFalse(initial["custom"])
        self.assertEqual([p["agent_id"] for p in initial["participants"]], ["gemini", "gpt"])
        before = self.api("GET", self.base)["participants"]
        rid = self.api("POST", self.url, {"title": "初始配置"})["id"]
        group = self.api("GET", "/api/chats/" + rid)
        self.assertEqual([p["id"] for p in group["participants"]], ["gemini", "gpt"])
        self.assertEqual(
            group["chat"]["discussion"]["assignments"],
            dict(synthesis="gemini", backend="gpt", review="gemini", frontend="gemini"),
        )
        self.assertEqual(group["chat"]["discussion"]["order"], ["gemini", "gpt"])
        self.assertTrue(self.api("POST", "/api/chat-defaults", {"chat_id": self.rid})["custom"])
        self.assertEqual(self.api("DELETE", "/api/chat-defaults"), initial)
        self.assertEqual(self.api("GET", self.base)["participants"], before)

    def test_snapshot_is_portable_and_explicit_creation_still_wins(self):
        self.api(
            "POST",
            "/participants",
            dict(
                id="tester",
                agent_id="gpt",
                display_tag="测试员",
                role_in_chat="核对接口",
                overrides={
                    "model": "portable-model",
                    "permissions": "workspace_terminal",
                    "extra_headers": {"X-Test": "private"},
                },
            ),
        )
        self.api(
            "PATCH",
            "/discussion",
            dict(
                order=["gemini", "tester"],
                mode="parallel",
                manual_approval=True,
                max_rounds=4,
                assignments={"review": "tester"},
                auto_takeover=True,
                fallback_seats={"review": ["gpt"]},
            ),
        )
        self.api("PATCH", "/members/gpt", {"model": "core-model"})
        self.api("POST", "/messages", dict(text="只讨论", client_request_id="toggle"))
        self.api("POST", "/api/chat-defaults", {"chat_id": self.rid})
        saved = self.api("GET", "/api/chat-defaults")
        self.assertNotIn("private", json.dumps(saved))
        self.assertNotIn("workspace_terminal", json.dumps(saved))
        self.api("PATCH", "/participants/tester", dict(display_tag="后来改名"))
        project = self.api("POST", "/api/projects", {"name": "第二项目"})
        url = f'/api/projects/{project["id"]}/chats'
        detail = self.api(
            "GET",
            "/api/chats/"
            + self.api("POST", url, {"discussion": {"assignments": {"synthesis": "tester"}}})["id"],
        )
        members = {m["id"]: m for m in detail["participants"]}
        self.assertEqual(members["tester"]["display_tag"], "测试员")
        self.assertEqual(members["tester"]["role_in_chat"], "核对接口")
        self.assertEqual(members["tester"]["overrides"]["model"], "portable-model")
        self.assertEqual(members["gpt"]["overrides"]["model"], "core-model")
        cfg = detail["chat"]["discussion"]
        self.assertEqual(cfg["order"], ["gemini", "tester"])
        self.assertEqual(cfg["fallback_seats"], {"review": ["gpt"]})
        self.assertTrue(cfg["auto_takeover"])
        self.assertTrue(cfg["manual_approval"])
        self.assertEqual(cfg["max_rounds"], 4)
        self.assertEqual(
            (cfg["assignments"]["review"], cfg["assignments"]["synthesis"]), ("tester", "tester")
        )
        self.assertFalse(detail["chat"]["auto_dev"])
        self.assertFalse(detail["runs"] or detail["events"] or detail["proposals"])
        self.assertTrue(all(c["native"] is None for c in detail["bindings"]))
        explicit = self.api("GET", "/api/chats/" + self.api("POST", url, {"agent_ids": ["claude"]})["id"])
        self.assertEqual([m["id"] for m in explicit["participants"]], ["claude"])
        with self.assertRaises(HTTPError) as error:
            self.api("POST", "/api/chat-defaults", {"chat_id": "0" * 32})
        self.assertEqual(error.exception.code, 404)
        self.assertEqual(self.api("GET", "/api/chat-defaults"), saved)

    def test_default_room_dispatches_only_its_two_members(self):
        self.rid = self.api("POST", self.url, {})["id"]
        self.base = "/api/chats/" + self.rid
        self.send("讨论并实现这个接口")
        end = self.wait(lambda snap: snap["room"]["phase"] == "done")
        self.assertEqual({run["participant_id"] for run in end["runs"]}, {"gemini", "gpt"})
        self.assertEqual(
            [
                (run["role"], run["participant_id"])
                for run in end["runs"]
                if run["role"] in ("backend", "review", "frontend")
            ],
            [("backend", "gpt"), ("review", "gemini")],
        )

    def test_saved_preset_survives_restart(self):
        root = self.root / "restart"
        first = RoomService(root, runner=self.run_turn, native_store=False)
        try:
            original = first.create()["id"]
            pid = first.snapshot(original)["room"]["project_id"]
            rid = first.workbench.group_chats(pid, {"agent_ids": ["gpt"]})["id"]
            first.workbench.route("POST", "/api/chat-defaults", {"chat_id": rid})
        finally:
            first.close()
        second = RoomService(root, runner=self.run_turn, native_store=False)
        try:
            created = second.workbench.group_chats(pid, {})
            self.assertEqual([s["actor"] for s in second.snapshot(created["id"])["chats"]], ["gpt"])
        finally:
            second.close()

    def test_saved_model_uses_selected_client_account_and_provider(self):
        self.api("PATCH", "/participants/gemini", {"overrides": {"account_id": "google-quota"}})
        provider = self.api("POST", "/api/providers", {
            "name": "测试网关", "protocol": "openai_compatible", "base_url": "https://example.org/v1",
            "headers": {"X-Private-Metadata": "source-only"}
        })
        self.api("PATCH", "/participants/gpt", {"overrides": {"provider_id": provider["id"], "model": "test-model"}})
        saved = self.api("POST", "/api/chat-defaults", {"chat_id": self.rid})
        self.assertNotIn("source-only", json.dumps(saved))
        other = self.api("POST", "/api/projects", {"name": "账号继承"})
        url = f"/api/projects/{other['id']}/chats"
        rid = self.api("POST", url, {})["id"]
        account = self.api("GET", f"/api/chats/{rid}/participants/gemini/models")
        gateway = self.api("GET", f"/api/chats/{rid}/participants/gpt/models")
        self.assertEqual((account["client_id"], account["login_account_id"]), ("antigravity", "google-quota"))
        self.assertEqual((gateway["client_id"], gateway["provider_id"]), ("api", provider["id"]))
        self.api("DELETE", "/api/providers/" + provider["id"])
        self.assertEqual(self.api("GET", "/api/chat-defaults")["missing_provider_ids"], [provider["id"]])
        with self.assertRaises(HTTPError) as error:
            self.api("POST", url, {})
        self.assertEqual(error.exception.code, 409)
        self.api("DELETE", "/api/chat-defaults")
        self.assertTrue(self.api("POST", url, {})["id"])

    def test_missing_agent_preserves_saved_preset_and_can_be_reset(self):
        self.api("POST", "/api/chat-defaults", {"chat_id": self.rid})
        with self.service.tx() as db:
            db.execute(
                "UPDATE new_chat_default SET body=json_set(body,'$.participants[0].agent_id','removed')"
            )
        self.assertEqual(self.api("GET", "/api/chat-defaults")["missing_agent_ids"], ["removed"])
        before = self.api("GET", self.url)
        with self.assertRaises(HTTPError) as error:
            self.api("POST", self.url, {})
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.api("GET", self.url), before)
        self.api("DELETE", "/api/chat-defaults")
        self.assertTrue(self.api("POST", self.url, {})["id"])
