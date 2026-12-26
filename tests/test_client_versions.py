"""Local client discovery must stay passive until an explicit version check."""

import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.agents import client_versions as versions


class LocalVersionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.start = self.enterContext(patch.object(versions.drivers, "_start_cli"))
        self.enterContext(patch.object(versions.drivers, "_process_tree", return_value=nullcontext()))

    def entry(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_launcher_uses_npm_package_in_runtime_not_node(self):
        pkg = self.root / ".runtime/node_modules/@google/gemini-cli"
        cli = self.entry(pkg / "bundle/gemini.js")
        (pkg / "package.json").write_text(json.dumps({
            "name":"@google/gemini-cli", "version":"0.71.1", "bin":{"gemini":"bundle/gemini.js"}}), "utf8")
        node = str(self.entry("node.exe"))
        with patch.object(versions.drivers, "ROOT", self.root), \
             patch.object(versions.cli_paths, "which", side_effect=lambda n, **kw: node if n=="node" else None), \
             patch.object(subprocess, "Popen") as spawn:
            result = versions.local_client("gemini")
            self.assertEqual(result, dict(installed=True, version="0.71.1", path=str(cli)))
            self.assertEqual(versions.local_client("gemini", probe=True), result)
        spawn.assert_not_called()
        self.start.assert_not_called()

    def test_managed_pi_and_global_dsh_without_process(self):
        pi = self.entry("agent/bin/pi.cmd")
        self.entry("agent/install/current-version").write_text("1.0.4\n", "utf8")
        dsh = self.entry("npm/dsh.cmd")
        self.entry("npm/node_modules/@deepseek-ai/dsh/package.json").write_text(
            '{"name":"@deepseek-ai/dsh","version":"0.1.0-rc.6"}', "utf8")
        with patch.object(versions.cli_paths, "which", side_effect=lambda n, **kw: str({"pi":pi, "dsh":dsh}[n])):
            self.assertEqual(versions.local_client("pi")["version"], "1.0.4")
            self.assertEqual(versions.local_client("dsh")["version"], "0.1.0-rc.6")
        self.start.assert_not_called()

    def test_workbuddy_checks_the_correct_release_channel_and_never_runs_desktop(self):
        suffix = ".exe" if versions.os.name == "nt" else ""
        desktop = self.entry("international/WorkBuddyAI" + suffix)
        local = self.entry("cn/WorkBuddy" + suffix)
        for path in (desktop, local):
            path.chmod(0o755)
        bundle = versions.installations.BUNDLED_WORKBUDDY
        self.entry(Path("international/versions/5.12.4") / bundle)
        self.entry(Path("cn/versions/2.4.3") / bundle)
        paths = {"WorkBuddyAI": str(desktop), "WorkBuddy": str(local)}
        with patch.object(versions.installations, "_desktop_bases", return_value=[]), \
             patch.object(versions.installations, "windows_workbuddy", return_value=[]), \
             patch.object(versions.cli_paths, "which", side_effect=lambda n, **kw: paths.get(n)), \
             patch.dict(versions.os.environ, LOCALAPPDATA=str(self.root)):
            for explicit in (False, True):
                self.assertEqual(versions.local_client("workbuddy", probe=explicit)["version"], "5.12.4")
                self.assertEqual(versions.local_client("workbuddy-cn", probe=explicit)["version"], "2.4.3")
            paths.pop("WorkBuddy")
            self.assertFalse(versions.local_client("workbuddy-cn", probe=True)["installed"])
            self.assertTrue(versions.local_client("workbuddy", probe=True)["installed"])
        self.start.assert_not_called()

    def test_only_version_is_probed_and_failed_checks_preserve_installation(self):
        executable = str(self.entry("codex.exe"))
        proc = MagicMock(returncode=0)
        self.start.return_value.__enter__.return_value = proc
        with patch.object(versions.drivers, "_launcher", return_value=[executable]):
            self.assertEqual(versions.local_client("codex"), dict(installed=True, path=executable, version=None))
            self.start.assert_not_called()
            proc.communicate.return_value = ("codex-cli 0.174.0-alpha.17\n", "")
            self.assertEqual(versions.local_client("codex", probe=True)["version"], "0.174.0-alpha.17")
            self.assertEqual(self.start.call_args.args[0], [executable, "--version"])
            self.assertGreater(proc.communicate.call_args.kwargs["timeout"], 0)
            proc.communicate.return_value = ("Node v24.0.0\n", "")
            self.assertIsNone(versions.local_client("codex", probe=True)["version"])
            proc.communicate.side_effect = subprocess.TimeoutExpired(executable, 2)
            self.assertEqual(versions.local_client("codex", probe=True),
                             dict(installed=True, path=executable, version=None))

    def test_missing_and_untrusted_commands_never_start(self):
        with patch.object(versions.cli_paths, "which", return_value=None):
            self.assertEqual(versions.local_client("aider", probe=True), dict(installed=False, path=None, version=None))
        with self.assertRaises(ValueError):
            versions.local_client("cmd.exe", probe=True)
        with patch.object(versions.drivers, "_launcher", return_value=[str(self.entry("different.exe"))]):
            self.assertIsNone(versions.local_client("codex", probe=True)["version"])
        self.start.assert_not_called()

    def test_compound_command_and_version_reported_with_client_suffix(self):
        entry = str(self.entry("runtime/@anthropic-ai/claude-code/cli.js"))
        node = str(self.entry("runtime/node.exe"))
        proc = MagicMock(returncode=0)
        self.start.return_value.__enter__.return_value = proc
        proc.communicate.return_value = ("2.1.216 (Claude Code)\n", "")
        with patch.object(versions.drivers, "_launcher",return_value=[node,entry]):
            self.assertEqual(versions.local_client("claude", probe=True)["version"], "2.1.216")
            self.assertEqual(self.start.call_args.args[0], [node,entry,"--version"])
        proc.communicate.return_value = ("ollama version is 3.1.0\n", "Warning: client version is 3.0.0\n")
        with patch.object(versions.cli_paths, "which", return_value=str(self.entry("ollama"))):
            self.assertEqual(versions.local_client("ollama", probe=True)["version"], "3.0.0")

    def test_legacy_cli_manifests_and_malformed_metadata(self):
        for client, package in [("opencode","opencode-ai"), ("pi","@mariozechner/pi-coding-agent")]:
            shim = self.entry("npm/" + client + ".cmd")
            manifest = self.entry("npm/node_modules/" + package + "/package.json")
            with patch.object(versions.cli_paths, "which", return_value=str(shim)):
                for invalid in ("not-json", "[]", '{"name":"node","version":"22.0.0"}'):
                    manifest.write_text(invalid, "utf8")
                    self.assertIsNone(versions.local_client(client)["version"])
                manifest.write_text(json.dumps(dict(name=package, version="1.2.3")), "utf8")
                self.assertEqual(versions.local_client(client)["version"], "1.2.3")
        self.start.assert_not_called()
