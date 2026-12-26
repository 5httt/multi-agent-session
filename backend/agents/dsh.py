"""DeepSeek Harness. Apply a per-invocation plugin without changing the user's profile."""

import json
import os
import re
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.agents import drivers, native_turns
from backend.workbench import ApiError


@contextmanager
def _client(command, cwd, env, notify, cancel, *, session_dir=None):
    # Some POSIX aliases omit the desktop wrapper's DSH_HOME mapping. Never mix editions.
    if os.name != "nt" and Path(command[0]).name in ("dshu", "dsh-uncensored"):
        home = env.get("DSH_UNCENSORED_HOME", "").strip() or str(Path.home() / ".dsh-uncensored")
        env = {**env, "DSH_HOME": home, "DSH_UNCENSORED_HOME": home}
    with ExitStack() as stack:
        temp = Path(stack.enter_context(TemporaryDirectory(prefix="workbench-dsh-")))
        overlay = temp / "workbench.yml"
        plugins = [
            {"id": "session-title-llm", "disabled": True},
            {"id": "headless-runner", "disabled": True},
            {"insert": [{"id": "workbench", "name": Path(__file__).with_name("dsh_plugin.mjs").resolve().as_uri()}]},
        ]
        if session_dir:
            plugins.append({"id": "session-persistence-jsonl", "config": {"root": session_dir}})
            # Desktop builds also cache a projection of the conversation under DSH_HOME.
            plugins.append({"id": "session-projection-cache", "disabled": True})
        overlay.write_text(json.dumps(plugins, ensure_ascii=False), encoding="utf-8")
        # The startup plugin also configures the native sandbox. Only the task runner is replaced.
        args = [*command, "--profile", "headless", "--patch", str(overlay), "workbench"]
        yield native_turns.JsonLines(stack, "DeepSeek Harness", args, cwd or temp, env, notify, cancel)


def _next(client):
    while True:
        event = client.receive()
        if event.get("workbench") != "dsh":
            continue
        if event.get("type") == "error":
            raise RuntimeError("DeepSeek Harness：" + drivers._diagnostic(event.get("message")))
        return event


def catalog(command, cancel):
    timer = threading.Timer(35, cancel.set)
    timer.start()
    try:
        with _client(command, None, os.environ.copy(), lambda *_: None, cancel) as client:
            client.send({"catalog": True})
            reply = _next(client)
    except InterruptedError as exc:
        raise ApiError(502, "DeepSeek Harness 模型读取超时或已取消") from exc
    except RuntimeError as exc:
        raise ApiError(502, str(exc)) from exc
    finally:
        timer.cancel()
    items = reply.get("models")
    if reply.get("type") != "catalog" or not isinstance(items, list):
        raise ApiError(502, "DeepSeek Harness 未返回模型目录")
    models, labels, providers = {}, {}, {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            continue
        key = item["id"]
        levels = item.get("efforts", [])
        models[key] = {v: v for v in levels if isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", v)}
        labels[key] = item.get("name") or key
        providers[key] = item.get("provider") or key.partition("/")[0]
    return dict(models=models, model_labels=labels, model_providers=providers,
                login_status="external",
                login_error=None if models else "未读取到模型。请在当前客户端核对桌面或 headless 的模型配置及登录状态，再刷新模型")


def run(command, packet, cwd, options, notify, cancel, role):
    previous = packet.get("session_id")
    if previous and not re.fullmatch(r"session-[0-9a-f-]{36}", previous):
        raise ValueError("DeepSeek Harness 会话编号无效")
    turn = drivers.Turn("dsh", role, cwd, notify, workflow=bool(options.get("workflow_step")))
    env = {**os.environ, **options.get("process_env", {})}
    with _client(command, cwd, env, notify, cancel, session_dir=options.get("session_dir")) as client, ExitStack() as stack:
        inbox = None

        def steer(text):
            client.send(dict(type="steer", id=inbox.inflight, session_id=turn.session, text=text))

        client.send(dict(packet, steering=bool(getattr(notify, "steering", None))))
        while True:
            event = _next(client)
            kind = event.get("type")
            if kind == "session":
                sid = event.get("id")
                if not sid or (previous and previous != sid):
                    raise RuntimeError("DeepSeek Harness 未接续原会话")
                turn.session = sid
                notify("session", sid)
                if event.get("model"):
                    notify("model", event["model"])
            elif kind == "sent":
                notify("request_sent", "")
                if turn.session and event.get("steering") is True and not inbox:
                    inbox = stack.enter_context(client.steering(notify, steer))
            elif kind == "steer" and inbox and inbox.inflight and event.get("id") == inbox.inflight:
                if event.get("session_id") == turn.session:
                    inbox.settle("accepted" if event.get("accepted") is True else "uncertain")
            elif kind == "tool":
                name = event.get("name") or ""
                turn.tool(name, event["status"], call_id=event.get("call_id"),
                          inputs=event.get("inputs"), output=event.get("output"),
                          local_read=drivers.file_read_tool(name))
            elif kind == "text":
                turn.public(event.get("text"))
            elif kind == "done":
                if not turn.session or not (event.get("text") or "").strip():
                    raise RuntimeError("DeepSeek Harness 未返回本轮完整回复")
                turn.public(event["text"], terminal=True)
                return turn.text, turn.session
