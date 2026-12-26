"""Exercise POSIX launchers with isolated homes and local protocol peers."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.agents import agent_sources, cli_paths, installations, local_agents, opencode
from tests.test_client_imports import PEER


@unittest.skipUnless(os.name == "posix", "POSIX executable and symlink semantics")
class PosixImportTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "用户 home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), PATH="", clear=True))
        # Use the same launcher setup as room_app.main, without picking up a real client.
        bins = [p for p in cli_paths.search_path().split(os.pathsep) if Path(p).is_relative_to(self.home)]
        os.environ["PATH"] = os.pathsep.join(bins)
        self.enterContext(patch.object(cli_paths, "search_path", return_value=os.environ["PATH"]))
        scripts = self.home / ".local/bin"
        scripts.mkdir(parents=True)
        (scripts / "test-interpreter").symlink_to(sys.executable)

    def launcher(self, location, name):
        path = self.home / location
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/usr/bin/env test-interpreter\nimport sys\nsys.argv.insert(1, {name!r})\n"
                        "if sys.argv[2:] == ['--version']: print('2.1.0'); sys.exit()\n" + PEER, "utf8")
        path.chmod(0o755)
        return path

    def paths(self, directory=None):
        return {i["name"]: Path(i["path"]) for i in agent_sources.discovered(
            directory=str(directory) if directory else None) if i["kind"] in ("cli", "acp")}

    def test_pi_private_bin_catalog_and_session(self):
        pi = self.launcher(".pi/agent/bin/pi", "pi")
        self.assertEqual(self.paths().get("pi"), pi)
        self.assertEqual(self.paths(self.home).get("pi"), pi)
        self.assertNotIn("pi", self.paths(self.home.parent))
        catalog = installations.cli_catalog("pi", [str(pi)])
        self.assertEqual(catalog["login_status"], "configured")
        self.assertIn("team/chat", catalog["models"])
        self.assertEqual(self.call("pi", pi), "pi team/chat")
        self.assertEqual(self.call("pi", "pi"), "pi team/chat")
        pi.chmod(0o644)
        self.assertNotEqual(self.paths().get("pi"), pi)
        custom = self.launcher("custom pi/bin/pi", "pi")
        os.environ["PI_CODING_AGENT_DIR"] = str(custom.parents[1])
        self.assertEqual(self.paths().get("pi"), custom)

    def call(self, name, path):
        source = dict(kind="custom_cli", adapter=name, command=[str(path)])
        return local_agents.call(source, "say which model", None, self.home, {"model": "team/chat"},
                                 lambda *_: None, threading.Event())[0]

    def test_kimi_symlink_keeps_acp_subcommand(self):
        entry = self.launcher("tools/kimi-native", "kimi")
        alias = self.home / ".local/bin/kimi"
        alias.symlink_to(entry)
        path = self.paths()["Kimi Code"]
        self.assertEqual(installations.acp_command(path), [str(alias), "acp"])
        self.assertEqual(installations.verify(path)["chat"], "protocol_ready")

    def test_local_commands_find_interpreter_from_launcher_path(self):
        for name in ("opencode", "qwen", "aider"):
            with self.subTest(name=name):
                folder = ".opencode" if name == "opencode" else ".local"
                binary = self.launcher(f"{folder}/bin/{name}", name)
                self.assertEqual(self.paths()[name], binary)
                if name == "opencode":
                    self.assertEqual(opencode.major([name]), 2)
                self.assertEqual(self.call(name, binary), name + " team/chat")
