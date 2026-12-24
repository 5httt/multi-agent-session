"""Startup must not wait for an external CLI. No real clients or accounts."""

import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend import room_app
from backend.agents import antigravity, drivers, runner_catalog
from backend.workbench import ApiError
from tests.test_room import fixture_runner_info


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(drivers, "_launcher", return_value=["fixture"]))
        self.enterContext(patch.object(antigravity, "launcher", return_value=["fixture"]))
        self.inspect = self.enterContext(patch.object(runner_catalog, "inspect_runner", side_effect=fixture_runner_info))
        self.started, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)

    def wait_ready(self, service, actor):
        with service.condition:
            self.assertTrue(service.condition.wait_for(
                lambda: not service.workbench.catalog[actor].get("catalog_pending"), 3))

    def test_web_ready_before_slow_probe_and_cached_models_survive_failed_refresh(self):
        with closing(room_app.RoomService(self.root, native_store=False)) as service:
            for actor in ("gpt", "gemini", "claude"):
                self.wait_ready(service, actor)

        def slow(actor):
            if actor == "gpt":
                self.started.set()
                self.release.wait(2)
                return dict(fixture_runner_info(actor), login="unknown", models={})
            return fixture_runner_info(actor)

        self.inspect.side_effect = slow
        with closing(room_app.RoomService(self.root, native_store=False)) as service:
            try:
                self.assertTrue(self.started.wait(1))
                self.wait_ready(service, "claude")
                with room_app.make_server(service, 0) as httpd:
                    self.assertGreater(httpd.server_port, 0)
                    info = service.workbench.catalog["gpt"]
                    self.assertTrue(info.get("catalog_pending"))
                    self.assertIn("fixture", info["models"])
                    self.assertNotIn(info["login"], runner_catalog.READY_LOGINS)
            finally:
                self.release.set()
            self.wait_ready(service, "gpt")
            with service.condition:
                catalog = service.framework.sources.agent_catalog("gpt")
            self.assertTrue(catalog["catalog_stale"])
            self.assertIn("fixture", json.dumps(catalog["models"]))

    def test_quota_timeout_is_not_exhaustion_and_does_not_change_account_mode(self):
        info = dict(fixture_runner_info("gemini"), model_source="antigravity", login="unknown",
                    cli_status="unknown", cli_detail="暂未取得额度", models={}, default_model=None)
        with closing(room_app.RoomService(self.root, runner=lambda: None, native_store=False)) as service, \
                patch.object(antigravity, "inspect", return_value=info), \
                patch.object(antigravity, "model_catalog", side_effect=AssertionError("blocking probe")):
            wb = service.workbench
            wb.select_gemini({"mode": "account"})
            self.assertTrue(wb.gemini_can_resume())
            cfg = dict(connection_mode="account", model=None, effort="auto")
            wb.prepare_turn_model("gemini", cfg, self.root)
            args = drivers._args("gemini", "review", None, self.root, cfg)
            self.assertNotIn("--model", args)
            self.assertEqual(wb.gemini_mode, "account")
            for status, access in (("logged_in", "blocked"), ("needs_login", "unchecked"), ("missing", "unchecked")):
                wb.catalog["gemini"].update(login=status, cli_status=access)
                self.assertFalse(wb.gemini_can_resume())

    def test_cold_account_passes_saved_selection_and_rechecks_access_at_dispatch(self):
        info = dict(fixture_runner_info("gemini"), model_source="antigravity", login="unknown",
                    cli_status="unknown", cli_detail="暂未取得额度", models={}, default_model=None)
        with closing(room_app.RoomService(self.root, runner=lambda: None, native_store=False)) as service, \
                patch.object(antigravity, "inspect", return_value=info), \
                patch.object(antigravity, "model_catalog", side_effect=AssertionError("blocking probe")):
            rid = service.create()["id"]
            fw, wb = service.framework, service.workbench
            wb.select_gemini({"mode": "account"})
            for account in ({}, {"account_id": "google-quota"}):
                with self.subTest(account=account):
                    with service.tx() as db:
                        room = service.find(db, rid)
                        seat = fw.participant(db, room, "gemini")
                        opts, src = fw.effective(db, room, seat, dict(account, model="gemini-test", effort="high"))
                    run = dict(room_id=rid, role="review", settings=opts, source=src)
                    cfg = fw.native_settings(run, self.root)
                    args = drivers._args("gemini", "review", None, self.root, cfg)
                    self.assertEqual(args[args.index("--model") + 1], "gemini-test")
                    self.assertEqual(args[args.index("--effort") + 1], "high")
                    with self.assertRaises((ApiError, ValueError)):
                        fw.native_settings(dict(run, settings=dict(opts, effort="typo")), self.root)
                    with patch.dict(wb.catalog["gemini"], login="logged_in", cli_status="blocked"):
                        with self.assertRaises(RuntimeError):
                            fw.native_settings(run, self.root)
                    with patch.dict(wb.catalog["gemini"], login="logged_in", cli_status="ready", models={"other": {}}):
                        with self.assertRaises((ApiError, ValueError)):
                            fw.native_settings(run, self.root)

    def test_login_read_reuses_background_discovery(self):
        def slow(actor):
            if actor == "gpt":
                self.started.set()
                self.release.wait(2)
            return fixture_runner_info(actor)

        self.inspect.side_effect = slow
        with patch.object(runner_catalog, "login_status", side_effect=AssertionError("duplicate probe")), \
                closing(room_app.RoomService(self.root, native_store=False)) as service:
            try:
                self.assertTrue(self.started.wait(1))
                result = service.workbench.login("gpt")
                self.assertTrue(result["catalog_pending"])
            finally:
                self.release.set()
            self.wait_ready(service, "gpt")
            self.assertEqual(service.workbench.catalog["gpt"]["login"], "configured")
