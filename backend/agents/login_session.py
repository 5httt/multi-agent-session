"""Interactive sign-in shared by native accounts and terminal-capable agents."""

import codecs
import json
import re
import subprocess
import threading
import time
import uuid
from urllib.parse import urlsplit

from backend.agents.login_terminal import LoginTerminal


KEYS = {"up": b"\x1b[A", "down": b"\x1b[B", "right": b"\x1b[C", "left": b"\x1b[D",
        "tab": b"\t", "enter": b"\n", "space": b" ", "backspace": b"\x7f"}
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
LINK = re.compile(r"""https?://[^\s\x00-\x1f<>"'\\]+(?=[\s\x1b])""")
PROMPT = re.compile(r"\b(?:paste|enter|input|provide|type)\b[^\r\n]{0,80}\bcode\b|"
                    r"^\s*(?:authorization|verification|auth) code\s*[:>]|(?:输入|粘贴).{0,12}(?:授权码|验证码)", re.I | re.M)
DEVICE = re.compile(r"(?i:device code|one[- ]time code|user code|verification code|设备码|用户码|验证码)"
                    r"(?i: in (?:your |the )?browser)?\s*[:：]?\s*([A-Za-z0-9]{3,8}-[A-Za-z0-9]{2,8}|[A-Z0-9]{6,12})(?=\s|$)")
SEPARATE_CODE = re.compile(r"^\s*([A-Z0-9]{3,6}-[A-Z0-9]{3,6})\s*$", re.M)
OPTION = re.compile(r"^[│┃| ]*(?:[❯>→›•●○◉◆◇▸▶*✓◯◀◌◦]|\d{1,2}[.)])\s+.{1,80}$")
PRIVATE = re.compile(r"@|://|[\\=]|(?:key|token|password|secret|凭据|密码|密钥)\s*[:：]|[a-zA-Z0-9_-]{25,}", re.I)
UNSUPPORTED = re.compile(r"unknown (?:command|flag|option)|unrecognized (?:command|arguments|option)|"
                         r"flag provided but not defined|invalid (?:sub)?command", re.I)


def browser_url(url):
    if not isinstance(url, str) or len(url) > 8192 or re.search(r"[\x00-\x20\x7f\\]", url):
        return None
    try:
        parts = urlsplit(url)
        if not parts.hostname or parts.username is not None or parts.password is not None:
            return None
        if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")):
            return url
    except ValueError:
        pass
    return None


class Login:
    """Expose only the current challenge. Never send a terminal transcript to the UI."""

    def __init__(self, label, stop, cancel=None):
        self.id = uuid.uuid4().hex
        self.label = label
        self.stop = stop
        self.cancel = cancel or threading.Event()
        self.lock = threading.Lock()
        self.status = "starting"
        self.submissions = 0
        self.url = self.device_code = self.terminal = None
        self.menu = []
        self.check_command = None
        self.check_env = None
        self.done = threading.Event()

    def snapshot(self, *, private=False):
        with self.lock:
            if not self.status:
                return None
            result = dict(attempt_id=self.id, label=self.label, status=self.status)
            if private:
                result.update(login_url=self.url, device_code=self.device_code, menu=self.menu)
            return result

    def close(self):
        with self.lock:
            self.url = self.device_code = self.terminal = self.status = None
            self.menu = []
        self.done.set()

    def confirmed(self):
        """A status-only command can confirm a login when the quota probe times out."""
        if self.stop.is_set() or not self.check_command:
            return False
        try:
            return subprocess.run(self.check_command, env=self.check_env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def send(self, data):
        from backend.workbench import ApiError
        with self.lock:
            if not self.status or self.cancel.is_set() or self.stop.is_set():
                raise ApiError(409, "本次登录已结束，请重新登录。")
            if set(data) == {"cancel"} and data["cancel"] is True:
                self.cancel.set()
                self.status = "cancelling"
            else:
                key, code = data.get("key"), data.get("code")
                if set(data) == {"key"} and isinstance(key, str) and key in KEYS:
                    allowed = self.status == "terminal"
                    value = KEYS[key]
                elif (set(data) == {"code"} and isinstance(code, str) and re.fullmatch(r"[!-~]{1,2048}", code)
                      and "://" not in code):
                    allowed = self.status in ("waiting", "browser")
                    value = (code + "\n").encode("ascii")
                else:
                    raise ApiError(400, "请使用登录界面提供的按键或单行授权码。")
                if not allowed or not self.terminal:
                    raise ApiError(409, "客户端当前未在等待这种输入，请检查登录状态。")
                try:
                    self.terminal.write(value)
                except OSError:
                    self.cancel.set()
                    raise ApiError(409, "登录终端已关闭，请重新登录。") from None
                if key:
                    return {"status": self.status}
                self.submissions += 1
                self.status = "submitted"
            self.url = self.device_code = None
            self.menu = []
            return {"status": self.status}

    def _prompt(self, text, *, menu_enabled, hosts):
        # Show only menu options and recognized login fields, never arbitrary output.
        for match in LINK.finditer(text):
            url = browser_url(match.group())
            if url and (not hosts or urlsplit(url).hostname in hosts):
                self.url = url
        device = DEVICE.search(text) or (self.url and SEPARATE_CODE.search(text))
        if device:
            self.status, self.device_code = "device", device[1]
        elif PROMPT.search(text):
            self.status = "waiting"
        elif self.url:
            self.status = "browser"
        elif menu_enabled:
            rows = [line.strip() for line in text.splitlines()]
            self.menu = [row for row in rows if OPTION.fullmatch(row) and not PRIVATE.search(row)][-12:]
            self.status = "terminal"
            return
        self.menu = []

    def run(self, command, cwd, env, *, timeout=360, menu_enabled=False, hosts=(), acp_method=None, fallback=None):
        deadline = time.monotonic() + timeout
        if self._read(command, cwd, env, deadline, menu_enabled, hosts, acp_method, bool(fallback)):
            return True
        # An older CLI rejected the syntax before showing any challenge.
        self._read(fallback, cwd, env, deadline, menu_enabled, hosts, acp_method, False)
        return False

    def _read(self, command, cwd, env, deadline, menu_enabled, hosts, acp_method, allow_fallback):
        if self.stop.is_set() or self.cancel.is_set():
            raise InterruptedError()
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        text, rpc_buffer = "", ""
        submissions, pending_line = 0, False
        with LoginTerminal(command, cwd, env, protocol=bool(acp_method)) as terminal:
            def request(number, method, params):
                packet = dict(jsonrpc="2.0", id=number, method=method, params=params)
                terminal.write((json.dumps(packet) + "\n").encode())

            if acp_method:
                expected_id = 1
                request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            with self.lock:
                self.terminal = terminal
            while True:
                if self.stop.is_set() or self.cancel.is_set():
                    raise InterruptedError()
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired("login", 0)
                chunk = terminal.read(timeout=.15)
                if chunk is None:
                    if terminal.poll() is not None:
                        break
                    self.cancel.wait(.03)
                    continue
                if not chunk:
                    # A CLI may wait for user action without printing a newline.
                    # Allow split URL chunks to arrive before publishing the link.
                    if pending_line:
                        pending_line = False
                        with self.lock:
                            if submissions == self.submissions and self.status not in ("submitted", "cancelling"):
                                self._prompt(ANSI.sub("", text) + "\n", menu_enabled=menu_enabled, hosts=hosts)
                    continue
                part = decoder.decode(chunk)
                if acp_method:
                    # Manual authorization can print plain text between protocol replies.
                    rpc_buffer = (rpc_buffer + part)[-262144:]
                    lines = rpc_buffer.split("\n")
                    rpc_buffer = lines.pop()
                    for line in lines:
                        line = ANSI.sub("", line)
                        if "{" not in line:
                            continue
                        try:
                            message = json.loads(line[line.index("{"):])
                        except ValueError:
                            continue
                        if not isinstance(message, dict) or message.get("id") != expected_id or "method" in message:
                            continue
                        if "result" not in message:
                            raise ValueError("客户端未完成授权")
                        if expected_id == 2:
                            return True
                        expected_id = 2
                        request(2, "authenticate", {"methodId": acp_method})
                with self.lock:
                    if self.status == "cancelling":
                        continue
                    if self.submissions != submissions:
                        submissions, text = self.submissions, ""
                    text = (text + part)[-16384:]
                    text = re.split(r"\x1b\[(?:2J|\d*A|H)", text)[-1]
                    clean = ANSI.sub("", text)
                    if self.status == "submitted":
                        # A second explicit prompt means the client rejected the
                        # previous code. Do not replay it or expose echoed output.
                        if not PROMPT.search(clean):
                            continue
                    pending_line = "://" in clean and not clean.endswith(("\n", "\r"))
                    self._prompt(clean, menu_enabled=menu_enabled, hosts=hosts)
            result = terminal.poll()
            if result or acp_method:
                if allow_fallback and self.status == "starting" and UNSUPPORTED.search(text):
                    return False
                raise subprocess.CalledProcessError(result or 1, "login")
            return True


class LoginSessions:
    def __init__(self, stop):
        self.stop = stop
        self.lock = threading.Lock()
        self.pending = {}

    def begin(self, key, label, cancel=None):
        with self.lock:
            login = Login(label, self.stop, cancel)
            self.pending[key] = login
            return login

    def finish(self, key, login):
        login.close()
        with self.lock:
            if self.pending.get(key) is login:
                self.pending.pop(key)

    def fields(self, key):
        with self.lock:
            login = self.pending.get(key)
        summary = login and login.snapshot()
        return {"login_input": summary} if summary else {}

    def handle(self, method, attempt_id, data):
        from backend.workbench import ApiError
        with self.lock:
            login = next((s for s in self.pending.values() if s.id == attempt_id), None)
        if method == "GET":
            return (login and login.snapshot(private=True)) or {"status": "idle"}
        if method != "POST":
            raise ApiError(405, "请求方法不适用")
        if not login:
            raise ApiError(409, "本次登录已结束，请重新登录。")
        return login.send(data)

    def close(self):
        with self.lock:
            remaining = list(self.pending.values())
        for login in remaining:
            login.cancel.set()
        for login in remaining:
            login.done.wait(2)
