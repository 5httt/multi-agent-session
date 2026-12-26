import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.agents import cli_paths


@unittest.skipUnless(os.name == "posix", "POSIX launcher lookup")
class CliPathsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.home / "bin")}, clear=True))

    def command(self, name):
        path = self.home / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch(mode=0o755)
        return str(path)

    def test_explicit_scan_and_client_specific_paths_are_isolated(self):
        # An unrelated system-wide Pi must not mask the private launcher under test.
        self.enterContext(patch.object(cli_paths, "search_path", return_value=os.environ["PATH"]))
        pi = self.command(".pi/agent/bin/pi")
        self.command(".pi/agent/bin/kimi")
        self.assertEqual(cli_paths.which("pi"), pi)
        self.assertIsNone(cli_paths.which("pi", path=str(self.home / "empty")))
        self.assertIsNone(cli_paths.which("kimi", path=str(self.home / "bin")))
        self.assertNotIn(str(Path(pi).parent), cli_paths.search_path().split(":"))
        custom = self.command("my profile/bin/pi")
        os.environ["PI_CODING_AGENT_DIR"] = str(self.home / "my profile")
        self.assertEqual(cli_paths.which("pi"), custom)
        override = self.command("bin/pi")
        self.assertEqual(cli_paths.which("pi"), override)

    def test_npm_prefix_and_path_priority_without_resolving_shims(self):
        os.environ["npm_config_prefix"] = str(self.home / "node prefix")
        script = self.command("node prefix/lib/entry.mjs")
        command = self.home / "node prefix/bin/tool"
        command.parent.mkdir()
        command.symlink_to(script)
        self.assertEqual(cli_paths.which("tool"), str(command))
        override = self.command("bin/tool")
        self.assertEqual(cli_paths.which("tool"), override)
        Path(override).chmod(0o644)
        self.assertEqual(cli_paths.which("tool"), str(command))

    def test_wsl_skips_windows_path_and_preserves_explicit_search(self):
        self.enterContext(patch("sys.platform", "linux"))
        win = "/mnt/c/Users/demo/AppData/Roaming/npm"
        os.environ.update(WSL_DISTRO_NAME="Ubuntu", PATH=f".:{win}:/usr/bin:/usr/bin")
        paths = cli_paths.search_path().split(":")
        self.assertNotIn(win, paths)
        self.assertNotIn(".", paths)
        self.assertEqual(paths.count("/usr/bin"), 1)
        self.assertEqual(cli_paths.search_path(win), win)
