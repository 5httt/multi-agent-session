"""Direct model protocols. No global CLI configuration."""

import json
import os
import queue
import re
import socket
import threading
from contextlib import contextmanager, suppress
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from backend.workbench import ApiError

PROTOCOLS = ("openai_compatible", "anthropic", "gemini_api", "ollama", "webhook")
SECRET_FIELD = re.compile(r"authorization|cookie|(?:api[_-]?key|access[_-]?token|password|secret|credential)", re.I)
MODEL = re.compile(r"[\w][\w./:-]*(?:\[[\w.-]+\])?", re.ASCII)


def vault(name, value=None, *, remove=False):
    service = "multi-agent-session"
    try:
        import keyring
    except ImportError:
        if os.name != "nt":
            raise ApiError(409, "请安装 keyring 或使用 env:变量名")
    else:
        if remove:
            return keyring.delete_password(service, name)
        return keyring.get_password(service, name) if value is None else keyring.set_password(service, name, value)
    import ctypes
    from ctypes import wintypes as w

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", w.DWORD),
            ("Type", w.DWORD),
            ("TargetName", w.LPWSTR),
            ("Comment", w.LPWSTR),
            ("LastWritten", w.FILETIME),
            ("CredentialBlobSize", w.DWORD),
            ("CredentialBlob", ctypes.c_void_p),
            ("Persist", w.DWORD),
            ("AttributeCount", w.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", w.LPWSTR),
            ("UserName", w.LPWSTR),
        ]

    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    name = service + "/" + name
    if remove:
        if not api.CredDeleteW(name, 1, 0) and ctypes.get_last_error() != 1168:
            raise OSError("系统凭据删除失败")
    elif value is not None:
        blob = value.encode("utf-16-le")
        buf = ctypes.create_string_buffer(blob)
        cred = Credential(
            Type=1,
            TargetName=name,
            CredentialBlobSize=len(blob),
            CredentialBlob=ctypes.addressof(buf),
            Persist=2,
            UserName=service,
        )
        if not api.CredWriteW(ctypes.byref(cred), 0):
            raise OSError("系统凭据写入失败")
    else:
        ptr = ctypes.POINTER(Credential)()
        if not api.CredReadW(name, 1, 0, ctypes.byref(ptr)):
            return None
        try:
            return ctypes.string_at(ptr.contents.CredentialBlob, ptr.contents.CredentialBlobSize).decode(
                "utf-16-le"
            )
        finally:
            api.CredFree(ptr)


def check_ref(ref):
    if not isinstance(ref, str) or not re.fullmatch(
        r"env:[A-Za-z_]\w{0,127}|keyring:[a-zA-Z0-9_.-]{1,128}", ref, re.ASCII
    ):
        raise ApiError(400, "密钥请使用 env:NAME 或系统凭据引用")
    return ref


def secret(ref):
    if not ref:
        return None
    kind, name = check_ref(ref).split(":", 1)
    value = os.getenv(name) if kind == "env" else vault(name)
    if not value:
        raise ApiError(409, "凭据引用尚未配置")
    return value


def public_json(obj, headers=False):
    if not isinstance(obj, dict):
        raise ApiError(400, "参数必须是 JSON 对象")

    def walk(item):
        if isinstance(item, dict):
            for k, v in item.items():
                if SECRET_FIELD.search(k):
                    check_ref(v)
                else:
                    walk(v)
        elif isinstance(item, list):
            for v in item:
                walk(v)
        elif isinstance(item, str) and re.search(r"(?:sk-|AIza|ya29\.)[\w.-]{8,}|\bBearer\s+\S+", item, re.I):
            raise ApiError(400, "凭据请使用引用")

    walk(obj)
    if headers and any(
        not re.fullmatch(r"[\w-]+", k, re.ASCII)
        or k.lower() in ("host", "content-length", "transfer-encoding", "proxy-authorization")
        or not isinstance(v, str)
        or re.search(r"[\r\n]", v)
        for k, v in obj.items()
    ):
        raise ApiError(400, "请求头格式无效")
    return obj


def resolve(obj):
    if isinstance(obj, dict):
        return {k: resolve(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve(v) for v in obj]
    return secret(obj) if isinstance(obj, str) and obj.startswith(("env:", "keyring:")) else obj


def check_url(url):
    if not isinstance(url, str):
        raise ApiError(400, "base_url 需要 HTTP 地址")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ApiError(400, "base_url 需要无内嵌凭据和查询参数的 HTTP(S) 地址")
    return url.rstrip("/")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("提供方地址发生重定向，请确认并更新 base_url")


class RunHTTPHandler(HTTPSHandler, HTTPHandler):
    def __init__(self, cancel, read_timeout, on_sent=None):
        super().__init__()
        self.cancel = cancel
        self.read_timeout = read_timeout
        self.on_sent = on_sent
        self.finished = threading.Event()

    def interrupt_on_stop(self, sock):
        while not self.finished.wait(0.1):
            if self.cancel.is_set():
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                return

    def do_open(self, connection_type, req, **kwargs):
        class Connection(connection_type):
            def request(conn, *args, **options):
                super().request(*args, **options)
                if self.on_sent:
                    self.on_sent()

            def connect(conn):
                super().connect()
                if self.cancel.is_set():
                    raise InterruptedError("本轮已取消")
                # The connect deadline ends before waiting for model output or SSE.
                conn.sock.settimeout(self.read_timeout)
                threading.Thread(target=self.interrupt_on_stop, args=(conn.sock,), daemon=True).start()

        return super().do_open(Connection, req, **kwargs)


@contextmanager
def http(provider, suffix, body=None, opts=None, *, cancel=None, on_sent=None):
    opts = opts or {}
    headers = {"Content-Type": "application/json"}
    protocol = provider["protocol"]
    key = secret(provider.get("secret_ref"))
    if protocol == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    if key:
        header = {"anthropic": "x-api-key", "gemini_api": "x-goog-api-key"}.get(protocol, "Authorization")
        headers[header] = ("Bearer " if header == "Authorization" else "") + key
    headers.update(resolve(provider.get("headers", {})))
    headers.update(resolve(opts.get("extra_headers", {})))
    url = provider["base_url"].rstrip("/") + suffix
    req = Request(
        url, headers=headers, data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    )
    seconds = opts.get("timeout_sec")
    handler = RunHTTPHandler(cancel, seconds, on_sent) if cancel is not None else None
    opener = build_opener(NoRedirect, handler) if handler else build_opener(NoRedirect)
    try:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("本轮已取消")
        with opener.open(req, timeout=min(45, seconds) if seconds is not None else 45) as response:
            yield response
    except HTTPError as exc:
        # A gateway may echo arbitrary credentials or request content in an error.
        exc.close()
        raise RuntimeError(f"提供方返回 HTTP {exc.code}") from None
    except Exception:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("本轮已取消") from None
        raise
    finally:
        if handler:
            handler.finished.set()


def prefix(p):
    end = urlsplit(p["base_url"]).path.rstrip("/").rsplit("/", 1)[-1]
    if p["protocol"] == "gemini_api":
        return "" if end in ("v1", "v1beta", "v1alpha") else "/v1beta"
    return "" if re.fullmatch(r"v\d+(?:beta)?", end) else "/v1"


def models(p):
    proto = p["protocol"]
    path = "/api/tags" if proto == "ollama" else prefix(p) + "/models"
    if proto == "webhook":
        return {"models": {}, "source": "manual"}
    entries = {}
    for _ in range(40):
        with http(p, path) as resp:
            obj = json.load(resp)
        for m in obj.get("data", obj.get("models", [])):
            name = m.get("id") or m.get("name") or m.get("model")
            if isinstance(name, str):
                levels = m.get("supported_reasoning_efforts", m.get("reasoning_efforts", []))
                entries[name.removeprefix("models/")] = {level: level for level in levels if isinstance(level, str)}
        token = obj.get("nextPageToken")
        if proto == "gemini_api" and token:
            path = prefix(p) + "/models?pageToken=" + quote(token, safe="")
        elif proto == "anthropic" and obj.get("has_more") and obj.get("last_id"):
            path = prefix(p) + "/models?after_id=" + quote(obj["last_id"], safe="")
        else:
            break
    return {"models": entries, "source": "api"}


def request_body(p, opts, prompt):
    from backend import media

    proto = p["protocol"]
    model = opts.get("model")
    stream = opts.get("stream", True)
    effort = opts.get("effort", "auto")
    budget = opts.get("thinking_budget")
    messages = [dict(role="user", content=prompt)]
    images = opts.get("input_images", ())
    params = {k: opts[k] for k in ("temperature", "top_p", "max_tokens") if k in opts}
    if proto == "openai_compatible":
        responses = opts.get("api", "chat") == "responses"
        body = dict(model=model, stream=stream, **params)
        if responses:
            path = prefix(p) + "/responses"
            body["input"] = ([dict(role="user", content=[dict(type="input_text", text=prompt),
                                                         *media.blocks(images, "responses")])] if images else prompt)
            if "max_tokens" in body:
                body["max_output_tokens"] = body.pop("max_tokens")
            if effort != "auto":
                body["reasoning"] = {"effort": effort}
        else:
            path = prefix(p) + "/chat/completions"
            if images:
                messages[0]["content"] = [dict(type="text", text=prompt), *media.blocks(images, "chat")]
            body["messages"] = messages
            if effort != "auto":
                body["reasoning_effort"] = effort
            if stream:
                body["stream_options"] = {"include_usage": True}
    elif proto == "anthropic":
        if images:
            messages[0]["content"] = [dict(type="text", text=prompt), *media.blocks(images, proto)]
        path = prefix(p) + "/messages"
        body = {"model": model, "messages": messages, "stream": stream, "max_tokens": 4096, **params}
        if budget is not None:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget} if budget else {"type": "disabled"}
        if effort != "auto":
            body["output_config"] = {"effort": effort}
    elif proto == "gemini_api":
        path = (
            prefix(p)
            + "/models/"
            + quote(model, safe="-._")
            + (":streamGenerateContent?alt=sse" if stream else ":generateContent")
        )
        generation = {{"top_p": "topP", "max_tokens": "maxOutputTokens"}.get(k, k): v for k, v in params.items()}
        if budget is not None or effort != "auto":
            generation["thinkingConfig"] = (
                {"thinkingBudget": budget} if budget is not None else {"thinkingLevel": effort.upper()}
            )
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}, *media.blocks(images, proto)]}], "generationConfig": generation}
    elif proto == "ollama":
        if images:
            messages[0]["images"] = media.blocks(images, proto)
        path = "/api/chat"
        if "max_tokens" in params:
            params["num_predict"] = params.pop("max_tokens")
        body = {"model": model, "messages": messages, "stream": stream, "options": params}
        if effort != "auto":
            body["think"] = False if effort == "off" else effort
    else:
        if images:
            raise ValueError("该 Webhook 未声明图片输入协议")
        path = ""
        body = {
            "prompt": prompt,
            "model": model,
            "effort": effort,
            "session_id": opts.get("session_id"),
            **params,
        }
    extra = {**p.get("extra_body", {}), **opts.get("extra_body", {})}
    reserved = {"model", "messages", "input", "contents", "stream", "tools", "tool_choice"}
    if proto == "webhook":
        reserved.update(("prompt", "session_id", "effort"))
    if extra.keys() & reserved:
        raise ValueError("extra_body 不能覆盖投递正文、模型和工具边界")
    body.update(resolve(extra))
    return path, body


def unpack(proto, e):
    kind = e.get("type", "")
    if "error" in e or kind in ("error", "response.failed", "response.incomplete"):
        raise RuntimeError("提供方未完成本轮生成")
    reported = e.get("model") or e.get("modelVersion")
    usage = e.get("usage") or e.get("usageMetadata")
    text = ""
    done = False
    if proto == "anthropic":
        msg = e.get("message", e)
        reported = msg.get("model") or reported
        usage = msg.get("usage") or usage
        if kind == "content_block_delta":
            text = e.get("delta", {}).get("text", "")
        elif kind == "message" or "content" in e:
            text = "".join(b.get("text", "") for b in e["content"] if b.get("type") == "text")
        reason = e.get("delta", {}).get("stop_reason") if kind == "message_delta" else e.get("stop_reason")
        if reason is not None and reason not in ("end_turn", "stop_sequence"):
            raise ValueError("Anthropic 未完成本轮生成：stop_reason=" + str(reason))
        done = reason in ("end_turn", "stop_sequence")
    elif proto == "gemini_api":
        c = (e.get("candidates") or [{}])[0]
        text = "".join(b.get("text", "") for b in c.get("content", {}).get("parts", []) if not b.get("thought"))
        done = c.get("finishReason") == "STOP"
    elif proto == "ollama":
        text = e.get("message", {}).get("content", "")
        done = e.get("done") is True and e.get("done_reason") in (None, "stop")
        if done:
            usage = {k: e[k] for k in ("prompt_eval_count", "eval_count") if k in e}
    elif proto == "webhook":
        text = e.get("text", "")
        done = bool(text)
    elif "choices" in e:
        choice = (e["choices"] or [{}])[0]
        text = choice.get("delta", choice.get("message", {})).get("content") or ""
        done = choice.get("finish_reason") == "stop"
    else:
        response = e.get("response", e)
        reported = response.get("model") or reported
        usage = response.get("usage") or usage
        if kind == "response.output_text.delta":
            text = e.get("delta", "")
        elif ("output" in e and not kind) or e.get("object") == "response":
            text = "".join(
                c.get("text", "")
                for item in e.get("output", [])
                for c in item.get("content", [])
                if c.get("type") == "output_text"
            )
        done = kind == "response.completed" or e.get("status") == "completed"
    return text, reported, usage, done


def sse_data(response):
    """Join all data fields before decoding one event; an unfinished frame is discarded."""
    fields = []
    for raw in response:
        line = raw.rstrip(b"\r\n")
        if not line:
            if fields:
                yield b"\n".join(fields)
                fields.clear()
        elif line.startswith(b"data:") or line == b"data":
            fields.append(line[5:].removeprefix(b" "))


def generate(p, opts, prompt, notify, cancel):
    if cancel.is_set():
        raise InterruptedError("本轮已取消")
    path, body = request_body(p, opts, prompt)
    items = queue.Queue(maxsize=64)
    finished = threading.Event()

    def put(item):
        while not finished.is_set():
            try:
                items.put(item, timeout=0.1)
                return
            except queue.Full:
                pass

    def read():
        try:
            with http(p, path, body, opts, cancel=finished, on_sent=lambda: notify("request_sent", "")) as response:
                typ = response.headers.get_content_type()
                if typ in ("text/event-stream", "application/x-ndjson", "application/ndjson", "application/jsonl"):
                    for line in sse_data(response) if typ == "text/event-stream" else response:
                        if finished.is_set():
                            break
                        line = line.decode().strip()
                        if line == "[DONE]":
                            break
                        if line:
                            item = json.loads(line)
                            put(item)
                            if item.get("type") in ("message_stop", "response.completed") or (
                                p["protocol"] == "ollama" and item.get("done")
                            ):
                                break
                else:
                    put(json.load(response))
        except Exception as exc:
            put(exc)
        finally:
            put(None)

    threading.Thread(target=read, daemon=True).start()
    parts = []
    model = native = None
    usage = {}
    complete = False
    awaiting_message_stop = False
    try:
        while not cancel.is_set():
            try:
                item = items.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            chunk, reported, counts, done = unpack(p["protocol"], item)
            if p["protocol"] == "anthropic":
                if item.get("type") == "message_delta":
                    awaiting_message_stop = True
                elif item.get("type") == "message_stop":
                    awaiting_message_stop = False
            if reported and reported != model:
                model = reported
                notify("model", model)
            if item.get("choices"):
                summary = item["choices"][0].get("delta", {}).get("reasoning_content")
                if isinstance(summary, str) and summary:
                    notify("reasoning_delta", summary)
            if item.get("type") == "response.reasoning_summary_text.delta" and isinstance(item.get("delta"), str):
                notify("reasoning_delta", item["delta"])
            if counts:
                usage.update(counts)
            if chunk:
                parts.append(chunk)
                notify("delta", chunk)
            native = item.get("session_id") or native
            complete |= done
        if cancel.is_set():
            raise InterruptedError("本轮已取消")
        if usage:
            notify("usage", usage)
        if not complete or awaiting_message_stop or not "".join(parts).strip():
            raise ValueError("提供方缺少完整结束事件或正文")
        return "".join(parts).strip(), native
    finally:
        finished.set()
