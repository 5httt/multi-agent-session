"""Keep account and session evidence separate. The native client owns credentials."""

import tempfile
import threading
import time
from pathlib import Path

from backend.agents import cli_paths, installations, native_turns


def managed(source):
    """Do not execute custom commands or unverified imports on a timer."""
    command = source.get("command") or []
    path = Path(source.get("discovered_from") or "")
    catalog = source.get("local_catalog") or {}
    verified = ((source.get("verified_capabilities") or {}).get("chat") == "protocol_ready" or
                (catalog.get("checked_at") and "auth_methods" in catalog))
    if not verified or not installations.is_workbuddy(command) or command[1:] != [str(path), *installations.WORKBUDDY_ARGS]:
        return False
    root = installations._workbuddy_root(path)
    return bool(root and path.is_file() and installations.workbuddy_bundle(root) == path
                and command[0] == cli_paths.which("node"))


class AuthRequired(RuntimeError):
    def __init__(self, method, account):
        self.workbuddy_account = account
        detail = ("桌面账号已登录，但会话授权未通过。请在账号中心验证会话或重新登录。"
                  if account == "logged_in" else "请在 WorkBuddy 客户端确认登录。")
        super().__init__(f"WorkBuddy {method} · Authentication required · {detail}")


def account_status(client, hello, command):
    auth = (hello.get("agentCapabilities") or {}).get("auth") or {}
    if isinstance(auth.get("status"), dict):
        try:
            result = client.call("auth/status", {})
        except native_turns.RpcError as exc:
            if exc.code == -32000:
                return "needs_login"
            if exc.code != -32601:
                raise
        else:
            state = result.get("state") if isinstance(result, dict) else None
            status = {"authenticated": "logged_in", "unauthenticated": "needs_login",
                      "not_required": "not_required"}.get(state)
            if status:
                return status
    return installations.codebuddy_auth_status(client, command) or "unknown"


def probe(command, cancel):
    """No session, prompt or interactive authentication during a status check."""
    with tempfile.TemporaryDirectory(prefix="workbench-account-") as tmp:
        with installations.acp_probe("WorkBuddy", command, Path(tmp), 12, cancel) as (client, hello):
            return dict(login_status=account_status(client, hello, command),
                        auth_methods=installations.auth_methods(hello))


_restore_lock = threading.Lock()


def open_session(client, hello, command, status, method, params, *, selected=None):
    """Only a rejected open/load can be repeated. Never replay a prompt."""
    if method not in ("session/new", "session/load"):
        raise ValueError("授权恢复仅限创建或加载会话")
    if status == "needs_login":
        raise AuthRequired(method, status)
    try:
        return native_turns.acp_config_call(client, method, params)
    except native_turns.RpcError as exc:
        if exc.code != -32000:
            raise
    methods = installations.auth_methods(hello)
    if selected:
        methods = [item for item in methods if item["id"] == selected]
    if (status != "logged_in" or command[2:] != installations.WORKBUDDY_ARGS or
            len(methods) != 1 or methods[0]["type"] != "agent"):
        raise AuthRequired(method, status)

    def stop_on_interaction(message):
        if message.get("method") == "_codebuddy.ai/authUrl":
            # Let the caller close the transport. Never open or persist this URL.
            raise AuthRequired(method, status)

    deadline = time.monotonic() + 8
    while not _restore_lock.acquire(timeout=0.1):
        client.check_cancel()
        if time.monotonic() >= deadline:
            raise TimeoutError("WorkBuddy 正在恢复其他会话的授权，请稍后重试")
    try:
        client.check_cancel()
        client.auth_deadline = time.monotonic() + 8
        reply = client.call("authenticate", {"methodId": methods[0]["id"]}, event=stop_on_interaction)
        if isinstance(reply, dict) and (reply.get("authUrl") or reply.get("authenticated") is False):
            raise AuthRequired(method, status)
    except native_turns.RpcError as exc:
        if exc.code not in (-32000, -32601):
            raise RuntimeError("WorkBuddy 原生授权检查暂不可用，请稍后重试") from None
        raise AuthRequired(method, status) from None
    finally:
        client.auth_deadline = None
        _restore_lock.release()
    try:
        return native_turns.acp_config_call(client, method, params)
    except native_turns.RpcError as exc:
        if exc.code != -32000:
            raise
        raise AuthRequired(method, status) from None


def present(catalog):
    account = catalog.get("login_status", "unknown")
    session = catalog.get("session_status", "unknown")
    dispatch = catalog.get("dispatch_status")
    if dispatch == "quota_exhausted":
        status = dispatch
    elif account == "needs_login":
        status = "needs_login"
    elif session == "rejected" or dispatch == "needs_login":
        status = "session_rejected"
    elif catalog.get("check_failed"):
        status = "temporarily_unavailable"
    elif session == "verified":
        status = "logged_in"
    elif account == "logged_in":
        status = "account_only"
    else:
        status = account
    return status, dict(account_status=account, session_status=session, check_failed=bool(catalog.get("check_failed")),
                        checked_at=catalog.get("checked_at"),
                        session_checked_at=catalog.get("session_checked_at"))
