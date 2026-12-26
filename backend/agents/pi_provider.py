"""Bind Pi to one workbench API for one dispatch without exporting upstream keys to its tools."""

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from backend.agents import model_providers as api
from backend.workbench import ApiError

PROTOCOLS = {
    "openai_compatible": ("openai-completions", "/v1", "/chat/completions"),
    "ollama": ("openai-completions", "/v1", "/chat/completions"),
    "anthropic": ("anthropic-messages", "", "/messages"),
    "gemini_api": ("google-generative-ai", "/v1beta", None),
}
RESERVED = {"model", "messages", "input", "contents", "stream", "tools", "tool_choice"}


def validate(provider, model, options=None, *, require_model=True):
    if not provider.get("enabled", True):
        raise ApiError(409, "Pi 绑定的提供方已禁用")
    if provider["protocol"] not in PROTOCOLS:
        raise ApiError(400, "Pi 需要 OpenAI、Anthropic、Gemini 或 Ollama 兼容的提供方")
    if not model and require_model:
        raise ApiError(400, "请为 Pi 选择 API 模型")
    if model and (not isinstance(model, str) or not api.MODEL.fullmatch(model) or len(model) > 160):
        raise ApiError(400, "Pi 的 API 模型 ID 无效")
    if model and provider.get("models") and model not in provider["models"]:
        raise ApiError(400, "请重新选择当前 Pi 提供方的模型")
    options = options or {}
    if options.get("api") and provider["protocol"] != "openai_compatible":
        raise ApiError(400, "仅 OpenAI 兼容提供方可选择 Pi 请求模式")
    if any(RESERVED.intersection(d.get("extra_body", {})) for d in (provider, options)):
        raise ApiError(400, "extra_body 不能覆盖模型、正文和工具")


def _endpoint(protocol, suffix, target, body, model):
    path = unquote(urlsplit(target).path)
    if protocol == "gemini_api":
        for method in ("generateContent", "streamGenerateContent"):
            name = f"/models/{model}:{method}"
            if path in (name, "/v1beta" + name):
                return f"/models/{quote(model, safe='')}:{method}" + ("?alt=sse" if method.startswith("stream") else "")
    elif path == "/v1" + suffix and body.get("model") == model:
        return suffix
    raise ValueError("Pi 请求与所选模型或协议不符")


def _handler(provider, model, opts, suffix, key, stopped):
    # Only the chosen inference route is exposed. Never pass through caller URLs or authorization headers.
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError):
                # Pi can close an unused preconnected socket when its RPC session ends.
                if getattr(self, "raw_requestline", b""):
                    raise
                self.close_connection = True

        def do_POST(self):
            token = (self.headers.get("x-api-key") or self.headers.get("x-goog-api-key")
                     or self.headers.get("Authorization", "").removeprefix("Bearer "))
            if not secrets.compare_digest(token.encode(), key.encode()) or stopped.is_set():
                return self.send_error(403)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or self.headers.get("Transfer-Encoding"):
                    raise ValueError
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError
                route = _endpoint(provider["protocol"], suffix, self.path, body, model)
            except ValueError:
                return self.send_error(400)

            sent = False
            try:
                body.update(api.resolve({**provider.get("extra_body", {}), **opts.get("extra_body", {})}))
                with api.http(provider, api.prefix(provider) + route, body, opts, cancel=stopped) as response:
                    self.send_response(response.status)
                    self.send_header("Content-Type", response.headers.get_content_type())
                    self.end_headers()
                    sent = True
                    while not stopped.is_set() and (chunk := response.read1(65536)):
                        self.wfile.write(chunk)
            except Exception as exc:
                if not sent:
                    match = re.fullmatch(r"提供方返回 HTTP (\d{3})", str(exc))
                    self.send_error(int(match[1]) if match else 502)

    return Handler


def _env_refs(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _env_refs(v)
    elif isinstance(value, list):
        for v in value:
            yield from _env_refs(v)
    elif isinstance(value, str) and value.startswith("env:"):
        yield value[4:]


@contextmanager
def connect(source, cwd, options):
    provider, model = source["provider"], options.get("model")
    validate(provider, model, options)
    name, prefix, suffix = PROTOCOLS[provider["protocol"]]
    if options.get("api") == "responses":
        name, suffix = "openai-responses", "/responses"
    if options.get("session_dir"):
        sessions = Path(options["session_dir"])
    else:
        scope = f"{provider['id']}|{Path(cwd).resolve()}"
        sessions = Path(source["pi_data_root"]) / hashlib.sha256(scope.encode()).hexdigest()
    sessions.mkdir(exist_ok=True, parents=True)
    stopped = threading.Event()
    key = secrets.token_hex(32)
    handler = _handler(provider, model, options, suffix, key, stopped)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, tempfile.TemporaryDirectory(prefix="pi-") as tmp:
        settings = dict(api=name, apiKey=key, baseUrl=f"http://127.0.0.1:{server.server_port}{prefix}",
                        models=[dict(id=model, reasoning=bool(provider.get("models", {}).get(model))
                                     or options.get("effort") not in (None, "off", "auto"))])
        Path(tmp, "models.json").write_text(json.dumps({"providers": {"workbench": settings}}), encoding="utf8")
        env = {**os.environ, **options.get("process_env", {})}
        refs = set(_env_refs([provider.get("secret_ref"), provider.get("headers"), provider.get("extra_body"),
                              options.get("extra_headers"), options.get("extra_body")]))
        if os.name == "nt":
            refs = {v.upper() for v in refs}
        for ref in refs:
            env.pop(ref, None)
        env.update(PI_CODING_AGENT_DIR=tmp, PI_CODING_AGENT_SESSION_DIR=str(sessions))
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield env
        finally:
            stopped.set()
            server.shutdown()
            worker.join()
