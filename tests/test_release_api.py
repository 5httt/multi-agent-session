"""HTTP surface for client discovery. Never call a real registry from unit tests."""
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from tests.test_framework import FrameworkFixture


class ReleaseAPITests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()

    def test_catalog_is_offline_and_each_check_is_independent(self):
        def local(key, *, probe=False):
            return dict(installed=key != "kimi", version="1.9.9" if probe and key != "kimi" else None, path=None)
        def online(key):
            if key == "claude":
                raise TimeoutError("unavailable")
            return dict(latest="1.10.0",download_url="https://example.org/package",download_label="下载")
        with patch("backend.agents.client_versions.local_client",side_effect=local) as read, \
             patch("backend.agents.client_releases.release",side_effect=online) as source:
            catalog = self.api("GET","/api/client-releases")["clients"]
            self.assertTrue({"dsh","codex","kimi","workbuddy","workbuddy-cn","antigravity"} <= {c["id"] for c in catalog})
            self.assertFalse(any(c["latest"] for c in catalog))
            self.assertFalse(any(call.kwargs.get("probe") for call in read.call_args_list))
            source.assert_not_called()
            ids = ["claude","codex","kimi"]
            results = self.api("POST","/api/client-releases/check",dict(ids=ids))["clients"]
            self.assertEqual([c["id"] for c in results], ids)
            self.assertEqual([c["status"] for c in results],["unavailable","update","not_installed"])
            self.assertEqual(source.call_count,3)
            self.assertTrue(results[0]["official_url"].startswith("https://"))

    def test_checks_reject_unknown_ids_urls_and_empty_lists_before_probing(self):
        for data in ({}, {"ids":[]}, {"ids":[{}]}, {"ids":["codex","other"]}, {"ids":"codex"},
                     {"ids":["codex"],"url":"https://example.org"}):
            with self.subTest(data=data), self.assertRaises(HTTPError) as exc:
                self.api("POST","/api/client-releases/check",data)
            self.assertEqual(exc.exception.code,400)

    def test_versions_compare_numeric_parts_and_prereleases(self):
        from backend.agents.release_api import compare
        for current, remote, status in (
            ("v1.2.0", "1.2.0+build", "current"), ("1.2.0-alpha.3","1.2.0-alpha.15","update"),
            ("1.1.2-rc.5","1.1.2","update"), ("1.2.0", "1.1.9", "newer"),
            ("0.6.1.0","0.6.1","current"), (None,"1.2.0","unknown"), ("bad","2.0.0","unknown"),
        ):
            self.assertEqual(compare(current, remote), status)
