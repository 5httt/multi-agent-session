"""Exercise the documented launcher outside the checkout, with no account or browser."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from backend import ROOT
from backend.room_app import data_lock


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
