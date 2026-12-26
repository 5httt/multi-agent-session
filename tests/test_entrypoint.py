"""Exercise the documented launcher outside the checkout, with no account or browser."""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

from backend import ROOT
from backend.room_app import data_lock, open_existing


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.command = [sys.executable, "-X", "utf8", "-B", str(ROOT / "main.py")]

    def test_help_works_from_another_directory(self):
        result = subprocess.run([*self.command, "--help"], cwd=self.folder, capture_output=True,
                                encoding="utf8", check=True, timeout=15)
        for text in ("Agent Workbench", "--open", "--port", "--data", ".room-data"):
            self.assertIn(text, result.stdout)
        self.assertFalse(list(self.folder.iterdir()))

    def test_short_launcher_forwards_arguments_without_touching_caller(self):
        launcher = ROOT / ("workbench.cmd" if os.name == "nt" else "workbench")
        env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        for args, code, message in [
            (["--help"], 0, "--no-open"),
            (["--no-open", "--data", "临时 目录", "--port", "bad"], 2, "invalid int value"),
        ]:
            with self.subTest(args=args):
                result = subprocess.run([str(launcher), *args], cwd=self.folder, env=env, timeout=15,
                                        capture_output=True, encoding="utf8")
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(message, result.stdout + result.stderr)
        self.assertFalse(list(self.folder.iterdir()))

    @unittest.skipUnless(os.name == "posix", "Source ZIP can lose execute bits")
    def test_zip_can_launch_with_sh_and_missing_download_tools_are_reported(self):
        launcher = self.folder / "workbench"
        launcher.write_bytes((ROOT / "workbench").read_bytes())
        (self.folder / "main.py").write_text("import sys; print(sys.argv[1:])", encoding="utf8")
        result = subprocess.run(["/bin/sh", str(launcher), "--no-open", "--data", "中文 目录"],
                                capture_output=True, text=True, timeout=10, check=True)
        self.assertIn("['--open', '--no-open', '--data', '中文 目录']", result.stdout)
        for name in ("dirname", "uname"):
            (self.folder / name).symlink_to("/usr/bin/" + name)
        result = subprocess.run(["/bin/sh", str(launcher)], env={"PATH": str(self.folder)},
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("curl", result.stderr)
        self.assertFalse((self.folder / ".runtime").exists())

    @unittest.skipUnless(os.name == "nt", "Windows retries refused loopback connections")
    def test_open_free_port_does_not_wait_for_a_refused_connection(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with patch("backend.room_app.HTTPConnection", side_effect=AssertionError("connect on unused port")):
            self.assertFalse(open_existing(port, self.folder))

    @unittest.skipUnless(os.name == "posix", "Graceful SIGINT test for POSIX")
    def test_clean_start_serves_ui_and_catalog_then_releases_data_lock(self):
        data = self.folder / "临时 存档"
        env = dict(HOME=str(self.folder), PATH=str(self.folder), BROWSER="/usr/bin/true %s")
        browser = build_opener(ProxyHandler({}))
        with subprocess.Popen([*self.command, "--open", "--port", "0", "--data", data.name],
                              cwd=self.folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              encoding="utf8") as server:
            timeout = threading.Timer(20, server.kill)
            timeout.start()
            try:
                greeting = server.stdout.readline()
                self.assertTrue(greeting.startswith("工作台 http://127.0.0.1:"), greeting)
                link = greeting.split()[1]
                base = link.split("/?", 1)[0]
                self.assertIn("?library_setup=", link)
                with browser.open(link, timeout=5) as response:
                    self.assertIn(b'/js/app.js', response.read())
                for path in ("/js/app.js", "/style.css", "/api/clock"):
                    with browser.open(base + path, timeout=5) as response:
                        self.assertEqual(response.status, 200)
                with browser.open(base + "/api/workflows", timeout=5) as response:
                    self.assertIn("approved_delivery", {w["id"] for w in json.load(response)["workflows"]})
            finally:
                if server.poll() is None:
                    server.send_signal(signal.SIGINT)
                server.wait()
                timeout.cancel()
            self.assertEqual(server.returncode, 0, server.stdout.read())
        self.assertTrue((data / "rooms.sqlite").is_file())
        with data_lock(data):
            self.assertFalse((self.folder / ".room-data").exists())
