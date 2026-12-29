"""Real pseudo terminals, disposable programs and no account access."""

import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from backend.agents.login_terminal import LoginTerminal


class LoginTerminalTests(unittest.TestCase):
    def setUp(self):
        self.cwd = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="登录 客户端 ")))
        self.env = dict(os.environ, LOGIN_TEST="试验")

    def launch(self, script):
        return LoginTerminal([sys.executable, "-I", "-B", "-c", script], self.cwd, self.env)

    def read_until(self, terminal, target=None):
        end = time.monotonic() + 6
        output = b""
        while time.monotonic() < end:
            part = terminal.read(.1)
            if part is None:
                if target is not None:
                    self.fail(f"terminal closed early: {output[:300]!r}")
                return output
            output += part
            if target and target in output:
                return output
        self.fail(f"terminal timed out: {output[:300]!r}")

    def test_terminal_handshake(self):
        script = """
import os, sys
assert sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()
assert os.environ["LOGIN_TEST"] == "试验" and "登录 客户端" in os.getcwd()
if os.name != "nt":
    with open("/dev/tty", "rb") as tty:
        assert tty.isatty()
print("https://example.invalid/?" + "q"*1800, file=sys.stderr)
value = input("请确认 code:")
sys.exit(0 if value == "测试-unique-only" else 1)
"""
        with self.launch(script) as term:
            prompt = self.read_until(term, b"code:")
            self.assertIn("请确认".encode(), prompt)
            self.assertIn(b"q" * 1800, prompt)
            self.assertIsNone(term.poll())
            term.write("测试-unique-only\n".encode())
            tail = self.read_until(term)
            self.assertNotIn(b"unique-only", tail)
            self.assertEqual(term.poll(), 0)

    def test_short_command(self):
        with self.launch('print("LOGIN-ENDED"); raise SystemExit(19)') as term:
            self.assertIn(b"LOGIN-ENDED", self.read_until(term))
            self.assertEqual(term.poll(), 19)
        with self.assertRaises(BrokenPipeError):
            term.write(b"late\n")

    def test_final_reply_not_lost_when_client_exits_immediately(self):
        with self.launch('input(); print("initialized", flush=True); input(); print("authenticated")') as term:
            term.write(b"initialize\n")
            self.read_until(term, b"initialized")
            term.write(b"authenticate\n")
            chunks = []
            end = time.monotonic() + 5
            while time.monotonic() < end:
                chunk = term.read(.001)
                if chunk is None:
                    break
                chunks.append(chunk)
            self.assertIn(b"authenticated", b"".join(chunks))
            self.assertEqual(term.poll(), 0)

    def test_cursor_query_and_arrow_input(self):
        script = r"""
import os, sys
if os.name == 'nt':
    import ctypes, msvcrt
    kernel = ctypes.WinDLL('kernel32')
    assert kernel.SetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(0)), 0x201)
    assert kernel.SetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(1)), 7)
else:
    import tty
    tty.setraw(0)
sys.stdout.write('\x1b[6n')
sys.stdout.flush()
cursor = b''
while not cursor.endswith(b'R') and len(cursor) < 24:
    cursor += os.read(0, 1)
assert cursor.startswith(b'\x1b[') and cursor.endswith(b'R')
print('picker-ready', flush=True)
assert b''.join(os.read(0, 1) for _ in range(3)) == b'\x1b[B'
"""
        with self.launch(script) as term:
            self.read_until(term, b"picker-ready")
            term.write(b"\x1b[B")
            self.read_until(term)
            self.assertEqual(term.poll(), 0)

    def test_rejects_non_argv_login(self):
        for value in ("arbitrary string", []):
            with self.assertRaises(ValueError), LoginTerminal(value, self.cwd, self.env):
                self.fail("invalid command")

    def test_cancel_cleans_up_descendants(self):
        script = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
print("child=%s;" % child.pid, flush=True)
time.sleep(30)
"""
        with self.launch(script) as term:
            output = self.read_until(term, b"child=")
            if not re.search(rb"child=(\d+);", output):
                output += self.read_until(term, b";")
            pid = int(re.search(rb"child=(\d+);", output)[1])
            self.assertIsNone(term.poll())
        if os.name == "nt":
            import _winapi
            try:
                handle = _winapi.OpenProcess(0x100000, 0, pid)
            except OSError as exc:
                self.assertEqual(exc.winerror, 87)
            else:
                try:
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_OBJECT_0)
                finally:
                    _winapi.CloseHandle(handle)
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            self.assertEqual(Path(f"/proc/{pid}/stat").read_text().split()[2], "Z")
