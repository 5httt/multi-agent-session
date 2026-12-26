"""Exercise POSIX desktop discovery without starting the desktop or logging in."""

import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.agents import agent_sources, client_versions, installations


@unittest.skipUnless(os.name == "posix", "POSIX executable and symlink semantics")
class BundleDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch.dict(os.environ, PATH=str(self.root / ".local/bin"), XDG_DATA_HOME=""))
        self.enterContext(patch("sys.platform", "linux"))
        self.enterContext(patch.object(installations, "_desktop_bases", return_value=(
            self.root / ".local/share", self.root / "Applications",
        )))
        self.enterContext(patch.object(installations.cli_paths, "search_path", return_value=os.environ["PATH"]))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("metadata scan started a client")))

    def file(self, path, executable=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        if executable:
            path.chmod(0o755)
        return path

    def test_linux_workbuddy_editions_model_config_and_version(self):
        self.file(self.root / ".local/bin/node", True)
        for product, slug, client in [("WorkBuddy AI", "workbuddy-ai", "workbuddy"),
                                      ("WorkBuddy", "workbuddy", "workbuddy-cn")]:
            home = self.root / ".local/share" / slug
            desktop = self.file(home / slug, True)
            bundle = self.file(home / "versions/5.12.3" / installations.BUNDLED_WORKBUDDY)
            config = self.file(self.root / ("." + slug) / "cache/acc-product-config-v3.json")
            config.write_text(json.dumps(dict(productName=product, dataFolderName="." + slug, models=["deepseek"],
                                              agents=[dict(name="cli", models=["deepseek"])])), "utf8")
            found = agent_sources.discovered(directory=str(home))
            self.assertEqual({item["path"] for item in found}, {str(desktop), str(bundle)})
            self.assertTrue(next(item for item in found if item["kind"] == "desktop")["acp_candidate_id"])
            command = installations.acp_command(bundle)
            self.assertEqual(installations.workbuddy_env(command, {}), {"ACC_PRODUCT_CONFIG_PATH": str(config)})
            self.assertEqual(client_versions.local_client(client, probe=True)["version"], "5.12.3")
            self.assertIn(str(bundle), [item["path"] for item in installations.candidates()])
        auto = agent_sources.discovered()
        linked = {item["acp_candidate_id"] for item in auto if item["kind"] == "desktop"}
        self.assertEqual(len(linked), 2)
        self.assertEqual(linked, {item["candidate_id"] for item in auto
                                  if item["kind"] == "acp" and item["name"] == "WorkBuddy"})

    def test_macos_contents_and_apple_metadata(self):
        work = self.root / "Applications/WorkBuddy AI.app/Contents"
        self.file(work / "MacOS/WorkBuddy AI", True)
        self.file(work / "Info.plist").write_bytes(plistlib.dumps(dict(CFBundleShortVersionString="5.12.4")))
        bundle = self.file(work / "Resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs")
        harness = self.root / "Applications/DeepSeek Harness.app/Contents"
        self.file(harness / "MacOS/DeepSeek Harness", True)
        self.file(harness / "Resources/app.asar")
        cli = self.file(harness / "Resources/runtime/cli/bin/dsh", True)
        with patch("sys.platform", "darwin"):
            self.assertEqual(client_versions.local_client("workbuddy", probe=True)["version"], "5.12.4")
            self.assertIn(str(bundle), [item["path"] for item in installations.candidates()])
            self.assertEqual(installations.workbuddy_bundle(work / "MacOS"), bundle)
            candidates = list(installations.harness_candidates(str(harness.parent), str(self.root)))
            self.assertEqual([(row["path"], row["name"]) for row in candidates],
                             [(str(cli), "DeepSeek Harness (DSH)")])

    def test_linux_dsh_standalone_alias_and_incomplete_desktop(self):
        home = self.root / ".local/share/deepseek-harness"
        self.file(home / "deepseek-harness", True)
        self.file(home / "resources/app.asar")
        cli = self.file(home / "resources/runtime/cli/bin/dsh", True)
        folder = self.root / ".local/bin"
        folder.mkdir(parents=True)
        (folder / "dsh").symlink_to(cli)
        alias = self.file(folder / "dshu", True)
        rows = list(installations.harness_candidates(None, str(folder)))
        self.assertEqual({row["path"] for row in rows}, {str(cli), str(alias)})
        self.assertEqual(len(rows), 2)
        self.assertEqual(client_versions.local_client("dshu")["path"], str(alias))
        self.assertEqual(client_versions.local_client("dsh")["path"], str(folder / "dsh"))
        cli.chmod(0o644)
        rows = list(installations.harness_candidates(str(home), str(home)))
        self.assertEqual([(row["status"], row["runnable"]) for row in rows], [("incomplete", False)])

    def test_manual_scan_ignores_windows_installation_and_nonexecutable_files(self):
        self.file(self.root / "DSHU/DeepSeek Harness Uncensored.exe", True)
        self.file(self.root / "DSHU/resources/app.asar")
        self.file(self.root / "DSHU/resources/runtime/cli/bin/dsh-uncensored.cmd", True)
        self.file(self.root / "WorkBuddyAI/WorkBuddyAI.exe", True)
        self.file(self.root / "WorkBuddyAI" / installations.BUNDLED_WORKBUDDY)
        self.file(self.root / "bin/codebuddy.cmd", True)
        self.file(self.root / "bin/codebuddy")
        self.assertEqual(agent_sources.discovered(directory=str(self.root)), [])
        self.assertEqual(agent_sources.discovered(directory=str(self.root / "WorkBuddyAI")), [])
