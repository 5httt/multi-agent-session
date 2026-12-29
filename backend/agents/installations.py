"""Desktop discovery is metadata-only. An explicit ACP probe verifies a CLI separately."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

from backend.agents import cli_paths
from backend.agents.login_session import browser_url
from backend.workbench import ApiError

BUNDLED_WORKBUDDY = Path("resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs")
WORKBUDDY_ARGS = ["--serve", "--acp", "--host", "127.0.0.1", "--port", "0"]
WORKBUDDY_TIERS = frozenset(("auto", "default-model", "fast-model", "balanced-model", "primary-model", "deep-model", "max-model"))
_BUDDY_NAMES = {"WorkBuddyAI": ("WorkBuddyAI", "WorkBuddy AI", "workbuddy-ai", "workbuddyai"),
                "WorkBuddy": ("WorkBuddy", "workbuddy")}


def _desktop_bases():
    if sys.platform == "darwin":
        return Path("/Applications"), Path.home() / "Applications"
    data = Path(os.getenv("XDG_DATA_HOME", ""))
    return (Path("/opt"), Path("/usr/lib"), Path.home() / ".local/opt",
            data if data.is_absolute() else Path.home() / ".local/share")


def _desktop_homes(root, names):
    yield root / "Contents" if sys.platform == "darwin" and root.suffix == ".app" else root
    for name in names:
        if sys.platform == "darwin":
            yield root / (name + ".app") / "Contents"
        yield root / name


def _resources(home):
    return home / ("Resources" if home.name == "Contents" and home.parent.suffix == ".app" else "resources")


def _desktop_executable(home, names):
    if os.name == "nt":
        path = home / (names[0] + ".exe")
        return path if path.is_file() else None
    folder = home / "MacOS" if home.name == "Contents" and home.parent.suffix == ".app" else home
    return next((p for name in names if (p := folder / name).is_file() and os.access(p, os.X_OK)), None)


def posix_workbuddy(stem, directory=None):
    names = _BUDDY_NAMES[stem]
    if directory is None:
        for name in names:
            if path := cli_paths.which(name):
                yield Path(path).resolve()
    for root in _desktop_bases() if directory is None else (Path(directory),):
        for home in _desktop_homes(root, names):
            if home.is_dir() and (launcher := _desktop_executable(home, names)):
                yield launcher


def is_workbuddy(command):
    return len(command) > 1 and Path(command[1]).name.lower() == BUNDLED_WORKBUDDY.name


def _workbuddy_root(path):
    if not path.is_absolute() or len(path.parts) <= len(BUNDLED_WORKBUDDY.parts):
        return None
    root = path.parents[len(BUNDLED_WORKBUDDY.parts) - 1]
    if path != _resources(root) / BUNDLED_WORKBUDDY.relative_to("resources"):
        return None
    if root.parent.name == "versions" and re.fullmatch(r"\d+(?:\.\d+){1,3}", root.name):
        root = root.parent.parent
    return root


def workbuddy_env(command, env):
    """Use the matching desktop's product file only for its bundled child process."""
    if not is_workbuddy(command) or command[2:] != WORKBUDDY_ARGS:
        return env
    base = os.environ if env is None else env
    if any(k.startswith("ACC_PRODUCT_CONFIG") or k in ("CODEBUDDY_CONFIG_DIR", "CODEBUDDY_DATA_ROOT",
                                                      "WORKBUDDY_CONFIG_DIR") for k in base):
        return env
    root = _workbuddy_root(Path(command[1]))
    if not root:
        return env
    if _desktop_executable(root, _BUDDY_NAMES["WorkBuddyAI"]):
        product, folder = "WorkBuddy AI", ".workbuddy-ai"
    elif _desktop_executable(root, _BUDDY_NAMES["WorkBuddy"]):
        product, folder = "WorkBuddy", ".workbuddy"
    else:
        return env
    # Never mix the two editions or pass account data, credentials or agent templates through the API.
    try:
        home = Path.home().resolve() / folder
        snapshots = sorted((home / "product-snapshots").glob("acc-product-config-v3-*.json"),
                           key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except (OSError, RuntimeError):
        return env
    for path in [*snapshots[:3], home / "cache" / "acc-product-config-v3.json"]:
        try:
            if not path.is_file() or path.resolve() != path or path.stat().st_size > 4_000_000:
                continue
            doc = json.loads(path.read_text("utf-8-sig"))
            if (isinstance(doc, dict) and doc.get("productName") == product and doc.get("dataFolderName") == folder
                    and isinstance(doc.get("models"), list) and doc["models"] and isinstance(doc.get("agents"), list)
                    and any(isinstance(a, dict) and a.get("name") == "cli" and isinstance(a.get("models"), list)
                            and a["models"] for a in doc["agents"])):
                return {**base, "ACC_PRODUCT_CONFIG_PATH": str(path)}
        except (OSError, ValueError, RecursionError, RuntimeError):
            continue
    return env


def workbuddy_bundle(root):
    """Find the bundled ACP entry point under the launcher or a numbered release."""
    if root.name == "MacOS" and root.parent.name == "Contents":
        root = root.parent
    if os.name != "nt" and any((root / (stem + ".exe")).is_file() for stem in _BUDDY_NAMES):
        return None
    direct = _resources(root) / BUNDLED_WORKBUDDY.relative_to("resources")
    if direct.is_file():
        return direct
    versions = root / "versions"
    if not versions.is_dir():
        return None
    try:
        releases = {p.name: p / BUNDLED_WORKBUDDY for p in versions.iterdir()
                    if re.fullmatch(r"\d+(?:\.\d+){1,3}", p.name) and (p / BUNDLED_WORKBUDDY).is_file()}
    except OSError:
        return None
    if not releases:
        return None
    try:
        record = (root / "activation.record").read_text("utf-8-sig").splitlines()
    except (OSError, ValueError):
        record = []
    if len(record) >= 5 and record[0] == "WB-ACTIVATION-1":
        # Don't switch a working installation to a staged update before activation.
        order = (4, 3) if record[2] == "pending" else (3, 4)
        for index in order:
            if record[index] in releases:
                return releases[record[index]]
    return releases[max(releases, key=lambda version: tuple(map(int, version.split("."))))]


def updated_workbuddy_path(source):
    """Follow only auto-imported WorkBuddy commands within their original install."""
    path = Path(source.get("discovered_from") or "")
    command = source.get("command") or []
    root = _workbuddy_root(path)
    if not root or command[1:] != [str(path), *WORKBUDDY_ARGS]:
        return None
    if not any(_desktop_executable(root, names) for names in _BUDDY_NAMES.values()):
        return None
    bundle = workbuddy_bundle(root)
    if bundle and bundle != path:
        return str(bundle)


def _windows_app_paths(keyword):
    if os.name != "nt":
        return
    import winreg

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                key = winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                                     0, winreg.KEY_READ | view)
            except OSError:
                continue
            with key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as app:
                            if keyword not in str(winreg.QueryValueEx(app, "DisplayName")[0]).casefold():
                                continue
                            for field in ("DisplayIcon", "InstallLocation"):
                                try:
                                    value = str(winreg.QueryValueEx(app, field)[0]).rsplit(",0", 1)[0].strip('"')
                                    if value and Path(os.path.expandvars(value)).exists():
                                        yield Path(os.path.expandvars(value))
                                        break
                                except OSError:
                                    continue
                    except OSError:
                        continue


def windows_workbuddy():
    yield from _windows_app_paths("workbuddy")
    for var in ("APPDATA", "PROGRAMDATA"):
        if base := os.getenv(var):
            yield from (Path(base) / "Microsoft/Windows/Start Menu/Programs").rglob("*WorkBuddy*.lnk")


_HARNESS = {
    "dsh": ("DeepSeek Harness", "DSH"),
    "dsh-uncensored": ("DeepSeek Harness Uncensored", "DSHU"),
}
_HARNESS_BIN = Path("resources/runtime/cli/bin")


def _harness_edition(path):
    return _HARNESS["dsh-uncensored" if path.stem.casefold() in ("dshu", "dsh-uncensored") else "dsh"]


def harness_name(path):
    path = Path(path)
    title, short = _harness_edition(path)
    return f"{title} ({short})" if _harness_home(path) else title


def _harness_home(cli):
    if cli.parent.match(_HARNESS_BIN) or cli.parent.match("Resources/runtime/cli/bin"):
        return cli.parents[len(_HARNESS_BIN.parts)]


def _harness_launcher(home, title):
    return _desktop_executable(home, (title, title.lower().replace(" ", "-")))


def harness_candidates(directory, search_path):
    """Discover packaged launchers without starting Electron or changing PATH."""
    if directory is None:
        roots = ({p if p.is_dir() else p.parent for p in _windows_app_paths("deepseek harness")}
                 if os.name == "nt" else _desktop_bases())
    else:
        roots = {Path(directory)}
    commands = []
    for stem, (title, short) in _HARNESS.items():
        for root in sorted(roots):
            # A manual selection may be the app itself or the parent of both installs.
            for home in _desktop_homes(root, (short.lower(), short, title, title.lower().replace(" ", "-"))):
                if home.is_dir() and _harness_launcher(home, title):
                    folder = _resources(home) / "runtime/cli/bin"
                    cli = folder / (stem + ".cmd" if os.name == "nt" else stem)
                    if os.name != "nt" and short == "DSHU" and not cli.exists() and (folder / "dshu").is_file():
                        cli = folder / "dshu"
                    commands.append(cli)
    for name in (*_HARNESS, "dshu"):
        if path := cli_paths.which(name, path=search_path):
            path = Path(path)
            # Resolve a desktop's symlink once. Preserve standalone shims and their command names.
            target = path.resolve()
            commands.append(target if _harness_home(target) else path)

    for cli in dict.fromkeys(commands):
        home = _harness_home(cli)
        if home:
            title, _ = _harness_edition(cli)
            missing = [p.name for p in (cli, _resources(home) / "app.asar") if not p.is_file()]
            if not _harness_launcher(home, title):
                missing.append(title)
            if os.name != "nt" and cli.is_file() and not os.access(cli, os.X_OK):
                missing.append(cli.name + " 执行权限")
            if missing:
                yield dict(kind="installed_cli", runner="custom_cli", name=harness_name(cli), path=str(home),
                           status="incomplete", runnable=False, detail="桌面版缺少 " + "、".join(missing))
                continue
            # Normalize the casing from PATHEXT, a drive scan and the uninstall registry.
            cli = cli.resolve()
        yield dict(kind="cli", runner="custom_cli", name=harness_name(cli), adapter="dsh", path=str(cli),
                   detail=f"桌面版内置命令 · {cli.name}" if home else f"独立命令 · {cli.name}")


def candidates(directory=None):
    desktops, clients = [], []
    if directory is None:
        if os.name == "nt":
            desktops.extend(windows_workbuddy())
            if path := cli_paths.which("WorkBuddy"):
                desktops.append(Path(path))
        if path := cli_paths.which("codebuddy"):
            clients.append(Path(path))
        roots = [path if path.is_dir() else path.parent for path in desktops if path.suffix.lower() != ".lnk"]
        if os.name == "nt" and (local := os.getenv("LOCALAPPDATA")):
            roots.extend((Path(local) / "Programs", Path(local) / "WorkBuddy"))
    else:
        if not isinstance(directory, str) or not Path(directory).is_absolute() or not Path(directory).is_dir():
            raise ApiError(400, "请选择已存在的安装目录")
        roots = [Path(directory)]
    if os.name != "nt":
        for stem in _BUDDY_NAMES:
            desktops.extend(posix_workbuddy(stem, directory))
        roots.extend(p.parent.parent if p.parent.name == "MacOS" else p.parent for p in desktops)
    for root in dict.fromkeys(roots):
        if os.name == "nt":
            desktops.extend(p for name in ("WorkBuddy.exe", "WorkBuddyAI.exe", "WorkBuddy/WorkBuddy.exe",
                                           "WorkBuddyAI/WorkBuddyAI.exe") if (p := root / name).is_file())
        for folder in (root, root / "bin", _resources(root) / "app/bin"):
            names = ("codebuddy", "codebuddy.exe", "codebuddy.cmd") if os.name == "nt" else ("codebuddy",)
            clients.extend(p for n in names if (p := folder / n).is_file()
                           and (os.name == "nt" or os.access(p, os.X_OK)))
    result = []
    for desktop in dict.fromkeys(desktops if os.name != "nt" else desktops[:1]):
        result.append(dict(kind="desktop", runner="desktop", name="WorkBuddy", path=str(desktop),
                           status="installed", runnable=False, capabilities=dict(chat="unknown",image="unknown",write="unknown"),
                           detail="已发现 WorkBuddy 桌面程序。接入群聊需要能响应 ACP 的命令行入口。"))
    install_roots = [p.parent for p in desktops if p.suffix.lower() == ".exe"]
    for root in dict.fromkeys([*roots, *install_roots]):
        if bundle := workbuddy_bundle(root):
            node = cli_paths.which("node")
            result.append(dict(kind="acp", runner="acp", name="WorkBuddy", path=str(bundle.resolve()),
                               status="unverified" if node else "missing_runtime", runnable=False,
                               detail="已发现 WorkBuddy 内置 CLI，导入时验证 ACP。" if node else "需要 Node.js 运行 WorkBuddy 内置 CLI。",
                               capabilities=dict(chat="unknown",image="unknown",write="unknown")))
    for path in dict.fromkeys(c.resolve() if os.name == "nt" else c.absolute() for c in clients):
        result.append(dict(kind="acp", runner="acp", name="CodeBuddy Code", path=str(path), status="unverified",
                           runnable=False, capabilities=dict(chat="unknown",image="unknown",write="unknown")))
    return result


def acp_command(path):
    if path.stem.lower() == "kimi":
        return [str(path), "acp"]
    if path.name == "codebuddy-lite-wb.mjs":
        if not (node := cli_paths.which("node")):
            raise ApiError(409, "需要 Node.js 运行 WorkBuddy 内置 CLI。")
        return [node, str(path), *WORKBUDDY_ARGS]
    return [str(path), "--acp"]


@contextmanager
def acp_probe(name, command, cwd, timeout, cancel=None, *, catalog_only=False):
    from backend.agents.native_turns import RpcProcess

    cancel = cancel or threading.Event()
    timer = threading.Timer(timeout, cancel.set)
    timer.daemon = True
    timer.start()
    try:
        with ExitStack() as stack:
            env = workbuddy_env(command, None)
            if catalog_only and is_workbuddy(command) and command[2:] == WORKBUDDY_ARGS and env:
                command = [*command, "--no-session-persistence"]
            client = RpcProcess(stack, name, command, cwd, env, lambda *_: None, cancel, jsonrpc=True)
            result = client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"auth": {"terminal": True}}})
            if result.get("protocolVersion") != 1 or not isinstance(result.get("agentCapabilities"), dict):
                raise ValueError("未返回 ACP v1 能力声明")
            yield client, result
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        raise ApiError(502, f"{name} 的 ACP 请求失败：{exc}") from exc
    finally:
        timer.cancel()


def verify(path, *, cancel=None):
    name = "WorkBuddy 内置 CLI" if path.name == BUNDLED_WORKBUDDY.name else path.stem
    with acp_probe(name, acp_command(path), path.parent, 10, cancel) as (_, info):
        vision = info["agentCapabilities"].get("promptCapabilities", {}).get("image") is True
        result = dict(chat="protocol_ready", image="declared" if vision else "unsupported", write="unknown")
        if "authMethods" in info:
            result["auth_methods"] = auth_methods(info)
        return result


def auth_methods(info):
    return [dict(id=m["id"], name=m.get("name") or m["id"], type=m.get("type", "agent"))
            for m in info.get("authMethods") or [] if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
            and m.get("type", "agent") in ("agent", "terminal")]


def catalog_driver(agent):
    if agent["source_kind"] == "acp":
        return "acp"
    if agent["source_kind"] == "custom_cli" and agent["source_config"].get("adapter") in ("pi", "opencode", "dsh"):
        return agent["source_config"]["adapter"]


def cli_catalog(driver, command, model=None):
    from backend.agents import runner_catalog

    if driver == "opencode":
        from backend.agents import opencode
        if opencode.major(command) == 2:
            return opencode.v2_catalog(command)

    if driver == "pi":
        probe = runner_catalog._command(command, "--mode", "rpc", "--no-session",
                                        input_text='{"type":"get_available_models","id":"catalog"}\n')
        for line in probe.stdout.splitlines() if not probe.returncode else ():
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if not isinstance(reply, dict) or reply.get("id") != "catalog" or reply.get("success") is not True:
                continue
            data = reply.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                continue
            models, labels = {}, {}
            for entry in data["models"]:
                if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and entry[k].strip()
                                                          for k in ("provider", "id")):
                    continue
                key = entry["provider"] + "/" + entry["id"]
                mapping = entry.get("thinkingLevelMap")
                if not isinstance(mapping, dict):
                    mapping = {}
                levels = ("off", "minimal", "low", "medium", "high", "xhigh", "max") if entry.get("reasoning") else ("off",)
                models[key] = {level: level for level in levels if
                               mapping.get(level, None if level in ("xhigh", "max") else level) is not None}
                labels[key] = entry["name"] if isinstance(entry.get("name"), str) and entry["name"] else key
            providers = {m.split("/", 1)[0] for m in models}
            provider = model.split("/", 1)[0] if model and "/" in model else next(iter(providers)) if len(providers) == 1 else None
            status = "available" if models else "unknown"
            if provider and re.fullmatch(r"[\w.-]+", provider):
                check = runner_catalog._command(command, "auth", "check", "--provider", provider, "--json", "--no-refresh")
                try:
                    auth = json.loads(check.stdout)
                except ValueError:
                    auth = {}
                if isinstance(auth, dict) and auth.get("status") == "ready":
                    status = "logged_in" if auth.get("authType") == "oauth" else "configured"
                elif isinstance(auth, dict) and auth.get("status") in ("not_ready", "missing"):
                    status = "select_api"
            return dict(models=models, model_labels=labels, login_status=status)

    # Older pi releases can enumerate models without an RPC metadata response.
    args = ["--list-models"] if driver == "pi" else ["models", "--verbose"]
    proc = runner_catalog._command(command, *args)
    if proc.returncode and driver == "opencode":
        proc = runner_catalog._command(command, "models")
    if proc.returncode:
        raise ApiError(502, "客户端读取模型失败，请检查原生登录。")
    models = {}
    if driver == "opencode":
        labels = {}
        decoder = json.JSONDecoder()
        for match in re.finditer(r"^([\w.:@+-]+/[\w./:@+-]+)[ \t]*\r?$(?:\n(?=\{))?", proc.stdout, re.M):
            key = match[1]
            models[key] = {}
            if proc.stdout[match.end():match.end()+1] != "{":
                continue
            try:
                entry, _ = decoder.raw_decode(proc.stdout, match.end())
            except ValueError:
                continue
            if isinstance(entry.get("name"), str):
                labels[key] = entry["name"]
            models[key] = {k: k for k,v in (entry.get("variants") or {}).items()
                           if isinstance(v, dict) and not v.get("disabled")}
        return dict(models=models, model_labels=labels, login_status="available" if models else "unknown")
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 6 or parts[-2] not in ("yes", "no"):
            continue
        model = "/".join(parts[:2])
        if re.fullmatch(r"[\w./:@+-]+", model):
            models[model] = {}
    return dict(models=models, login_status="available" if models else "unknown")


def codebuddy_auth_status(client, command):
    """The desktop owns browser redirects. Ask the connected ACP process for presence only."""
    from backend.agents.native_turns import RpcError

    if not any(Path(arg).name.lower() in (BUNDLED_WORKBUDDY.name, "codebuddy", "codebuddy.cmd", "codebuddy.exe")
               for arg in command[:2]):
        return None
    try:
        result = client.call("_codebuddy.ai/getUserInfo", {})
    except RpcError as exc:
        return "needs_login" if exc.code == -32000 else None
    if not isinstance(result, dict):
        return None
    meta = result.get("_meta") or {}
    user = result.get("userInfo") or result.get("userinfo") or (
        meta.get("codebuddy.ai/userinfo") if isinstance(meta, dict) else None) or result
    flags = [info.get(k) for info in (result, user) if isinstance(info, dict) for k in ("isLoggedIn", "authenticated")]
    if any(value is False for value in flags):
        return "needs_login"
    if (isinstance(user, dict) and user.get("userId")) or any(value is True for value in flags):
        return "logged_in"
    return None


def acp_catalog(name, command, *, methods_only=False, cancel=None, workbuddy_method=None):
    from backend.agents import workbuddy_auth
    from backend.agents.native_turns import RpcError, acp_config_call, acp_model_catalog

    with tempfile.TemporaryDirectory(prefix="workbench-models-") as tmp:
        with acp_probe(name, command, Path(tmp), 30, cancel, catalog_only=True) as (client, hello):
            capabilities = hello["agentCapabilities"]
            details = dict(auth_methods=auth_methods(hello))
            desktop = is_workbuddy(command)
            if desktop:
                details["login_status"] = workbuddy_auth.account_status(client, hello, command)
            elif isinstance((capabilities.get("auth") or {}).get("status"), dict):
                status = client.call("auth/status", {}).get("state")
                details["login_status"] = {"authenticated":"logged_in", "unauthenticated":"needs_login",
                                           "not_required":"not_required"}.get(status, "unknown")
            if methods_only:
                return details
            try:
                params = {"cwd": tmp, "mcpServers": []}
                if desktop:
                    info = workbuddy_auth.open_session(client, hello, command, details["login_status"],
                                                       "session/new", params, selected=workbuddy_method)
                else:
                    info = acp_config_call(client, "session/new", params)
            except workbuddy_auth.AuthRequired as exc:
                if exc.workbuddy_account == "needs_login":
                    return dict(details, catalog_error=str(exc))
                return dict(details, session_status="rejected", catalog_error=str(exc))
            except RpcError as exc:
                if desktop and details.get("login_status") == "logged_in" and exc.code == -32603:
                    return dict(details, check_failed=True, catalog_error="WorkBuddy 已登录，但会话初始化失败（-32603）。请刷新模型。")
                if exc.code != -32000:
                    raise
                return dict(details, models={}, model_labels={}, model_providers={}, login_status="needs_login")
            session = {"sessionId": info["sessionId"]}
            if not desktop and details.get("login_status", "unknown") == "unknown":
                if status := codebuddy_auth_status(client, command):
                    details["login_status"] = status
            supported = capabilities.get("sessionCapabilities") or {}
            if isinstance(supported.get("delete"), dict):
                client.call("session/delete", session)
            elif isinstance(supported.get("close"), dict):
                client.call("session/close", session)
            details.setdefault("login_status", "available")
            if desktop:
                details.update(catalog_error=None, session_status="verified", check_failed=False)
            return dict(details, **acp_model_catalog(info))


def terminal_login(command, cwd, env, interaction):
    if not interaction:
        raise ValueError("登录方式已变为终端，请重新读取客户端配置")
    interaction.run(command, cwd, env, menu_enabled=True)


def browser_login_url(message):
    if message.get("method") != "_codebuddy.ai/authUrl" or not isinstance(message.get("params"), dict):
        return None
    return browser_url(message["params"].get("authUrl"))


def authenticate(agent, method_id, cancel, on_url, *, interaction=None):
    driver = catalog_driver(agent)
    command = agent["source_config"]["command"]
    with tempfile.TemporaryDirectory(prefix="workbench-login-") as tmp:
        if driver != "acp":
            args = ["auth", "login"] if driver == "opencode" else ["--no-session"]
            terminal_login([*command, *args], tmp, None, interaction)
            return
        with acp_probe(agent["name"], command, Path(tmp), 360, cancel) as (client, info):
            method = next((m for m in info.get("authMethods", []) if m.get("id") == method_id), None)
            if method is None:
                raise ValueError("客户端已更改登录方式，请重新读取")
            if method.get("type", "agent") == "agent":
                def track_link(message):
                    if url := browser_login_url(message):
                        on_url(url)

                result = client.call("authenticate", {"methodId": method_id}, event=track_link)
                # Some clients return the browser challenge instead of sending a notification.
                if isinstance(result, dict) and result.get("authenticated") is not True:
                    if result.get("authUrl"):
                        url = browser_url(result["authUrl"])
                        if not url:
                            raise ValueError("客户端返回的授权地址无效")
                        on_url(url)
                        auth = (info.get("agentCapabilities") or {}).get("auth") or {}
                        for _ in range(180):
                            if cancel.wait(2):
                                raise InterruptedError()
                            if isinstance(auth.get("status"), dict):
                                status = client.call("auth/status", {})
                                if isinstance(status, dict) and status.get("state") == "authenticated":
                                    return
                        raise RuntimeError("等待浏览器授权超时，请重新登录")
                    if result.get("authenticated") is False:
                        raise ValueError("客户端未完成授权")
                return
            if method.get("type") != "terminal":
                raise ValueError("客户端未提供可用的登录流程")
            args, env = method.get("args") or [], method.get("env") or {}
            if (not isinstance(args, list) or not all(isinstance(a, str) for a in args) or not isinstance(env, dict)
                    or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
                raise ValueError("终端登录参数无效")
            if os.name == "nt" and command[0].lower().endswith((".cmd", ".bat")) and any(
                    not re.fullmatch(r"[\w./:@=+-]+", a) for a in args):
                raise ValueError("该登录参数需要直接绑定可执行文件")
            terminal_login([*command, *args], tmp, {**os.environ, **env}, interaction)
