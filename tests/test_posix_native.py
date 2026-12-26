"""Exercise real POSIX launchers with isolated, local CLI fixtures only."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.agents import antigravity, drivers, runner_catalog


@unittest.skipUnless(os.name == "posix", "POSIX executable discovery")
class PosixNativeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="客户端 ")))
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.home / "bin")}, clear=True))
        self.enterContext(patch.object(drivers, "ROOT", self.home))
        self.enterContext(patch.object(antigravity, "ROOT", self.home))

    def test_local_binaries_expose_their_own_models_and_are_used_for_dispatch(self):
        # Fail on any unplanned operation, including an interactive sign-in.
        fixture = """#!/bin/sh
case "$1 $2" in
    '--version ') echo '1.2.3' ;;
    'login status') exit 0 ;;
    'debug models') echo '{"models":[{"slug":"fixture-codex"}]}' ;;
    'auth status') echo '{"loggedIn":true}' ;;
    '--print --verbose') echo '{"type":"control_response","response":{"request_id":"catalog","subtype":"success","response":{"models":[{"value":"fixture-claude"}]}}}' ;;
    'models -o') echo '[{"id":"fixture-gemini"}]' ;;
    *) exit 1 ;;
esac
"""
        config = self.home / "custom-gcloud"
        config.mkdir()
        (config / "application_default_credentials.json").write_text('{"refresh_token":"fixture"}')
        win = self.home / "codex.exe"
        win.touch(mode=0o755)
        os.environ.update(GOOGLE_GENAI_USE_VERTEXAI="true", CLOUDSDK_CONFIG=str(config),
                          CODEX_APP_RUNTIME_CLI_PATH=str(win))
        for actor, name in drivers.NAMES.items():
            with self.subTest(actor=actor):
                path = self.bin / name
                path.write_text(fixture)
                path.chmod(0o755)
                self.assertEqual(drivers._launcher(actor), [str(path)])
                info = runner_catalog.inspect_runner(actor)
                self.assertEqual(info["version"], "1.2.3")
                model = f"fixture-{name}"
                self.assertEqual(info["models"], {model: {}})
                command = drivers._args(actor, "review", None, self.home, {"model": model})
                self.assertEqual(command[0], str(path))
                self.assertIn(model, command)

    def test_antigravity_skips_non_executable_and_uses_native_cli_for_models(self):
        bundled = self.home / ".runtime/agy/agy"
        bundled.parent.mkdir(parents=True)
        bundled.touch(mode=0o600)
        path = self.home / ".local/agy/bin/agy"
        path.parent.mkdir(parents=True)
        path.write_text("""#!/bin/sh
[ "$1" = "--settings" ] || exit 1
case "$3" in
    models) echo 'fixture-agy-high' ;;
    --print) echo '{"status":"SUCCESS","command":{"data":{"id":"fixture-agy-high"}}}' ;;
    *) exit 1 ;;
esac
""")
        path.chmod(0o755)
        with patch.object(drivers.cli_paths, "which", return_value=None):
            self.assertEqual(antigravity.launcher(), [str(path)])
            self.assertEqual(antigravity.model_catalog(), ({"fixture-agy": {"high": "high"}}, "fixture-agy-high"))
            self.assertEqual(antigravity.command(chat=True)[0], str(path))
        link = self.bin / "agy"
        link.symlink_to(path)
        self.assertEqual(antigravity.launcher(), [str(link)])

    def test_macos_codex_bundle_fallback_checks_execution_permission(self):
        path = self.home / "Applications/Codex.app/Contents/Resources/codex"
        path.parent.mkdir(parents=True)
        path.touch(mode=0o600)
        with patch.object(sys, "platform", "darwin"), patch.object(drivers.cli_paths, "which", return_value=None):
            path.chmod(0o755)
            self.assertEqual(drivers._launcher("gpt"), [str(path)])
            path.chmod(0o600)
            self.assertNotIn(str(path), drivers._launcher("gpt"))

    def test_missing_cli_does_not_execute_catalog_arguments_as_programs(self):
        with patch.object(drivers, "_launcher", return_value=[]), patch.object(runner_catalog, "_command") as run:
            for actor in drivers.NAMES:
                self.assertEqual(runner_catalog.scan_models(actor), ("unavailable", {}))
            run.assert_not_called()

    def test_gemini_script_uses_same_prefix_package_not_an_unrelated_runtime(self):
        path = self.home / "bin/gemini"
        path.parent.mkdir()
        path.write_text("#!/bin/sh\n")
        package = self.home / "lib/node_modules/@google/gemini-cli"
        (package / "bundle").mkdir(parents=True)
        (package / "package.json").write_text('{"name":"@google/gemini-cli","bin":{"gemini":"bundle/gemini.js"}}')
        (package / "bundle/gemini.js").write_text('import "./dist-current.js"')
        (package / "bundle/dist-current.js").touch()
        node = self.bin / "node"
        node.touch(mode=0o755)
        with patch.object(runner_catalog, "_command") as run:
            runner_catalog._gemini_core([str(path)], "fixture")
            self.assertIn((package / "bundle/dist-current.js").resolve().as_uri(), run.call_args.args)
            run.reset_mock()
            (package / "package.json").write_text('{"name":"wrong","bin":"bundle/gemini.js"}')
            with self.assertRaises(ValueError):
                runner_catalog._gemini_core([str(path)], "fixture")
            run.assert_not_called()
