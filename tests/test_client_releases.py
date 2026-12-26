"""Offline checks for vendor manifests. No package downloads or installation."""
import io
import unittest
from unittest.mock import patch

from backend.agents import client_releases as releases


class ClientReleaseTests(unittest.TestCase):
    def check(self, client, payload, windows=True):
        with patch.object(releases, "_WINDOWS_X64", windows), patch.object(
                releases, "_metadata", return_value=payload):
            return releases.release(client)

    def test_npm_ids_and_preview_tags(self):
        for key, package in releases.NPM_PACKAGES.items():
            with self.subTest(client=key):
                url = f"https://registry.npmjs.org/{package}/-/{package.split('/')[-1]}-0.3.0-rc.2.tgz"
                data = dict(name=package, version="0.3.0-rc.2", dist=dict(tarball=url))
                item = self.check(key, data, windows=False)
                self.assertEqual((item["latest"], item["download_url"]), ("0.3.0-rc.2", url))
                self.assertIn(package, releases.CLIENTS[key][2])
                self.assertNotIn("安装包", item["download_label"])

    def test_publishers_node_requirement_is_display_only(self):
        package = releases.NPM_PACKAGES["dsh"]
        url = "https://registry.npmjs.org/@deepseek-ai/dsh/-/dsh-1.2.3.tgz"
        data = dict(name=package, version="1.2.3", dist=dict(tarball=url), engines={"node": "^24.22.3 || >=26.13.1"})
        self.assertEqual(self.check("dsh", data)["node_requirement"], "^24.22.3 || >=26.13.1")
        data["engines"] = {"node": ["bogus"]}
        self.assertIsNone(self.check("dsh", data).get("node_requirement"))

    def test_windows_sources_offer_the_exact_client_and_platform(self):
        for key, suffix in (("workbuddy", "ai"), ("workbuddy-cn", "cn")):
            url = (f"https://download.codebuddy.{suffix}/workbuddy/saas/win32-x64-user/"
                   "WorkBuddy-win32-x64-user-5.12.5.46571376-fa32a818.exe")
            item = self.check(key, {"version": "5.12.5.46571376", "url": url})
            self.assertEqual((item["latest"], item["download_url"]), ("5.12.5", url))
        url = ("https://storage.googleapis.com/antigravity-public/antigravity-cli/"
               "1.5.31-6688508300099584/windows-x64/cli_windows_x64.exe")
        self.assertEqual(self.check("antigravity", {"version": "1.5.31", "url": url})["download_url"], url)
        for key in ("antigravity", "workbuddy", "workbuddy-cn"):
            with self.assertRaises(ValueError):
                self.check(key, {"version": "1.2.3", "url": "https://malicious.invalid/app.exe"})
            with patch.object(releases.platform, "system", return_value="Other"):
                self.assertIsNone(self.check(key, {}, windows=False)["latest"])

    def test_archive_and_installer(self):
        for client, repo, tag, filename in (
            ("codex", "openai/codex", "rust-v0.177.4", "codex-x86_64-pc-windows-msvc.exe.zip"),
            ("ollama", "ollama/ollama", "v0.177.4", "OllamaSetup.exe"),
        ):
            url = f"https://github.com/{repo}/releases/download/{tag}/{filename}"
            data = {"tag_name": tag, "assets": [{"name": filename, "browser_download_url": url}]}
            self.assertEqual(self.check(client, data)["download_url"], url)
            self.assertEqual(self.check(client, data)["latest"], "0.177.4")
        self.assertIsNone(self.check("ollama", data, windows=False)["download_url"])
        data["assets"][0]["browser_download_url"] = "https://other.invalid/OllamaSetup.exe"
        self.assertIsNone(self.check("ollama", data)["download_url"])

    def test_posix_downloads_match_current_os_and_architecture(self):
        with patch.object(releases, "_metadata", side_effect=AssertionError("DSHU must not query DSH")):
            self.assertIsNone(releases.release("dshu")["latest"])
        for system, machine, codex, ollama, agy in (
            ("Linux", "x86_64", "x86_64-unknown-linux-musl", "ollama-linux-amd64.tar.zst",
             "linux-x64/cli_linux_x64.tar.gz"),
            ("Linux", "aarch64", "aarch64-unknown-linux-musl", "ollama-linux-arm64.tar.zst",
             "linux-arm/cli_linux_arm64.tar.gz"),
            ("Darwin", "arm64", "aarch64-apple-darwin", "Ollama.dmg", "darwin-arm/cli_mac_arm64.tar.gz"),
            ("Darwin", "x86_64", "x86_64-apple-darwin", "Ollama.dmg", "darwin-x64/cli_mac_x64.tar.gz"),
        ):
            with self.subTest(system=system, machine=machine), patch.object(releases.platform, "system", return_value=system), \
                    patch.object(releases.platform, "machine", return_value=machine):
                for key, repo, tag, filename in (
                    ("codex", "openai/codex", "rust-v1.2.3", f"codex-{codex}.tar.gz"),
                    ("ollama", "ollama/ollama", "v1.2.3", ollama),
                ):
                    url = f"https://github.com/{repo}/releases/download/{tag}/{filename}"
                    payload = dict(tag_name=tag, assets=[dict(name=filename, browser_download_url=url)])
                    self.assertEqual(self.check(key, payload, windows=False)["download_url"], url)
                base = "https://storage.googleapis.com/antigravity-public/antigravity-cli/1.6.4-123/"
                self.assertEqual(self.check("antigravity", dict(version="1.6.4", url=base + agy),
                                            windows=False)["download_url"], base + agy)
                with self.assertRaises(ValueError):
                    self.check("antigravity", dict(version="1.6.4", url=base + "windows-x64/cli_windows_x64.exe"),
                               windows=False)

    def test_codex_switches_to_npm_if_release_service_is_unavailable(self):
        url = "https://registry.npmjs.org/@openai/codex/-/codex-0.177.4.tgz"
        package = dict(name="@openai/codex", version="0.177.4", dist=dict(tarball=url))
        with patch.object(releases, "_WINDOWS_X64", True), patch.object(
                releases, "_metadata", side_effect=[TimeoutError(), package]):
            self.assertEqual(releases.release("codex")["download_url"], url)

    def test_wheel(self):
        url = "https://files.pythonhosted.org/packages/75/f7/" + "d" * 60 + "/aider_chat-0.86.2-py3-none-any.whl"
        data = {"info": {"name": "aider-chat", "version": "0.86.2"},
                "urls": [{"url": url, "filename": url.rsplit("/", 1)[1], "packagetype": "bdist_wheel"}]}
        self.assertEqual(self.check("aider", data)["download_url"], url)
        data["urls"][0]["yanked"] = True
        self.assertIsNone(self.check("aider", data)["download_url"])

    def test_untrusted_versions_packages_links_and_unknown_clients(self):
        for version in (None, False, 21, "latest", "1.2.3/../x", "1.2.3\nx"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                releases._version(version)
        for url in ("http://registry.npmjs.org/a.tgz", "https://registry.npmjs.org/other/-/other-1.2.3.tgz",
                    "https://registry.npmjs.org@other.invalid/a.tgz", "javascript:alert(1)"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.check("pi", {"name": releases.NPM_PACKAGES["pi"], "version": "1.2.3", "dist": {"tarball": url}})
        with self.assertRaises(ValueError):
            self.check("pi", {"name": "other", "version": "1.2.3"})
        with patch.object(releases, "_metadata") as fetch:
            with self.assertRaises(ValueError):
                releases.release("https://other.invalid/")
            fetch.assert_not_called()

    def test_metadata_is_bounded_and_must_be_an_object(self):
        for payload in (b"[]", b"x" * 1_100_000, b"not json"):
            with patch.object(releases, "_open", return_value=io.BytesIO(payload)), self.assertRaises(ValueError):
                releases.release("kimi")
