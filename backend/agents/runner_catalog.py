"""Local CLI discovery and model choices. Probes never send a model prompt."""

import json
import os
import re
import subprocess
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from backend.agents import antigravity, cli_paths, drivers
from backend.agents.drivers import gemini_home


READY_LOGINS = ("logged_in", "configured")
LOGIN_TIMEOUT = 360
CLIENT_NAMES = {"gemini": "Gemini CLI", "antigravity": "Antigravity", "claude": "Claude Code", "gpt": "Codex"}


def model_options(models):
    order = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
    return [{"id": model, "efforts": ["auto", *(v for v in order if v in levels),
                                     *sorted(set(levels) - set(order) - {"auto"})]}
            for model, levels in models.items()]


def _command(argv, *args, input_text=None):
    return subprocess.run(
        [*argv, *args],
        cwd=drivers.ROOT,
        stdin=subprocess.DEVNULL if input_text is None else None,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf8",
        errors="replace",
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _json(path):
    return json.loads(path.read_text("utf-8-sig")) if path.is_file() else {}


def gemini_trust(work):
    if (
        os.getenv("GEMINI_RESTRICTED_MODE") == "true"
        or os.getenv("GEMINI_CLI_TRUST_WORKSPACE") == "false"
    ):
        return "needs_trust"
    if os.getenv("GEMINI_CLI_TRUST_WORKSPACE") == "true":
        return "trusted"
    home = gemini_home()
    if drivers.gemini_settings().get("security", {}).get("folderTrust", {}).get("enabled") is False:
        return "disabled"
    rules = _json(
        Path(os.environ.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH") or home / "trustedFolders.json")
    )
    longest = -1
    selected = None
    for value, level in rules.items():
        rule = Path(value).resolve()
        base = rule.parent if level == "TRUST_PARENT" else rule
        if work.is_relative_to(base) and len(str(rule)) > longest:
            longest, selected = len(str(rule)), level
    return "trusted" if selected in ("TRUST_PARENT", "TRUST_FOLDER") else "needs_trust"


def _login(actor, argv):
    if actor == "gemini":
        home = gemini_home()
        auth = drivers.gemini_auth_method()
        if auth == "oauth-personal":
            creds = _json(home / "oauth_creds.json")
            cached = creds.get("refresh_token") or (
                creds.get("access_token") and creds.get("expiry_date", 0) > time.time() * 1000
            )
            supplied = os.getenv("GOOGLE_GENAI_USE_GCA") == "true" and os.getenv("GOOGLE_CLOUD_ACCESS_TOKEN")
            if cached or supplied:
                return "logged_in"
            if os.getenv("GEMINI_FORCE_ENCRYPTED_FILE_STORAGE") == "true":
                found = _gemini_keychain(argv, "gemini-cli-oauth/main-account")
                return "logged_in" if found == "configured" else found
            return "needs_login"
        if auth == "vertex-ai":
            config = Path(os.getenv("APPDATA") or Path.home() / ".config") if os.name == "nt" else Path.home() / ".config"
            cloud = Path(os.getenv("CLOUDSDK_CONFIG") or config / "gcloud")
            adc = os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or cloud / "application_default_credentials.json"
            credentials = _json(Path(adc))
            if (
                os.getenv("GOOGLE_API_KEY") or credentials.get("refresh_token")
                or (credentials.get("client_email") and credentials.get("private_key"))
                or (credentials.get("audience") and credentials.get("credential_source"))
            ):
                return "configured"
            return "needs_login"
        if auth == "gemini-api-key" and not os.getenv("GEMINI_API_KEY"):
            return _gemini_keychain(argv, "gemini-cli-api-key/default-api-key")
        if auth in (None, "gemini-api-key", "gateway"):
            return "configured" if os.getenv("GEMINI_API_KEY") else "needs_login"
        return "unknown"
    if actor == "claude":
        r = _command(argv, "auth", "status", "--json")
        status = json.loads(r.stdout).get("loggedIn")
        return {True: "logged_in", False: "needs_login"}.get(status, "unknown")
    r = _command(argv, "login", "status")
    if r.returncode == 0:
        return "logged_in"
    return "needs_login" if "not logged in" in (r.stdout + r.stderr).lower() else "unknown"


def _gemini_core(argv, script, *args, input_text=None, with_settings=False):
    entry = Path(argv[-1]).resolve()
    if entry.suffix.lower() not in (".js", ".mjs", ".cjs"):
        # An npm wrapper can sit in <prefix>/bin. Never use a different CLI's keychain module.
        prefix = entry.parent.parent
        entry = (drivers._npm_entry(prefix / "lib/node_modules", "gemini")
                 or drivers._npm_entry(entry.parent / "node_modules", "gemini")
                 or drivers._npm_entry(prefix, "gemini"))
        if not entry:
            raise ValueError("找不到当前 Gemini CLI 的本机模块")
    source = entry.read_text("utf8")
    core = re.search(r'["\']\./(dist-[\w-]+\.js)["\']', source)
    node = cli_paths.which("node")
    if not core or not node:
        raise ValueError("找不到 Gemini CLI 的本机模块")
    modules = [entry.with_name(core[1]).as_uri()]
    if with_settings:
        # Use the settings writer imported by this installed CLI build (bundle names are hashed).
        main = re.search(r'import\(["\']\./(gemini-[\w-]+\.js)["\']\)', source)
        settings = main and re.search(r'import\s*\{[^{}]*\bloadSettings\b[^{}]*\}\s*from\s*["\']\./([\w-]+\.js)["\']',
                                      entry.with_name(main[1]).read_text("utf8"))
        if not settings:
            raise ValueError("找不到 Gemini CLI 的设置模块")
        modules.append(entry.with_name(settings[1]).as_uri())
    return _command([node], "--input-type=module", "-e", script, *modules, *args, input_text=input_text)


def _verify_gemini_api_key(key):
    request = Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1")
    request.add_unredirected_header("x-goog-api-key", key)
    try:
        with urlopen(request, timeout=10) as response:
            if not isinstance(json.load(response).get("models"), list):
                raise RuntimeError("Google 未返回模型目录，API Key 尚未保存。")
    except HTTPError as exc:
        exc.close()
        if exc.code in (400, 401, 403):
            raise ValueError("Google 未接受此 API Key，或该 Key 无权读取 Gemini API 模型目录。") from None
        raise RuntimeError(f"Google 模型目录暂时不可用（HTTP {exc.code}），请稍后重试。") from None
    except (URLError, OSError, ValueError, AttributeError):
        raise RuntimeError("未能验证 Google 模型目录，请检查网络后重试。") from None


def configure_gemini_api_key(key):
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,512}", key.strip()):
        raise ValueError("请输入有效的 Gemini API Key。")
    key = key.strip()
    argv = drivers._launcher("gemini")
    if not argv:
        raise ValueError("请先安装 Gemini CLI。")
    if os.getenv("GEMINI_API_KEY") and os.environ["GEMINI_API_KEY"] != key:
        raise ValueError("启动工作台的环境已指定其他 GEMINI_API_KEY，请先更新该环境变量。")
    _verify_gemini_api_key(key)
    save = """
        import { readFileSync } from 'node:fs';
        const {loadApiKey, saveApiKey} = await import(process.argv[1]);
        const {loadSettings} = await import(process.argv[2]);
        const settings = loadSettings();
        if (settings.errors?.length) process.exit(6);
        const method = 'gemini-api-key', path = 'security.auth.selectedType';
        const key = readFileSync(0, 'utf8');
        const enforced = settings.merged.security.auth.enforcedType;
        if (enforced && enforced !== method) process.exit(3);
        if (process.env.GEMINI_API_KEY && process.env.GEMINI_API_KEY !== key) process.exit(4);
        const oldMethod = settings.user.settings.security?.auth?.selectedType;
        const oldKey = await loadApiKey();
        try {
            await saveApiKey(key);
            if (await loadApiKey() !== key) throw Error();
            if (oldMethod !== method) settings.setValue('User', path, method);
            if (loadSettings().user.settings.security?.auth?.selectedType !== method) throw Error();
        } catch {
            if (oldKey !== key) await saveApiKey(oldKey || '');
            if (oldMethod !== method && loadSettings().user.settings.security?.auth?.selectedType === method)
                settings.setValue('User', path, oldMethod);
            process.exitCode = 5;
        }
    """
    try:
        result = _gemini_core(argv, save, input_text=key, with_settings=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        result = None
    if result and result.returncode == 3:
        raise ValueError("Gemini CLI 当前强制使用其他认证方式，请检查其认证设置。")
    if result and result.returncode == 4:
        raise ValueError("Gemini CLI 环境已指定其他 GEMINI_API_KEY，请先更新该环境变量。")
    if result and result.returncode == 6:
        raise ValueError("Gemini CLI 设置文件含有错误，请修正后重试。")
    if not result or result.returncode:
        raise RuntimeError("Gemini CLI 未能保存 API Key 或选择认证方式，请检查本机凭据存储。")


def _gemini_keychain(argv, target):
    # Only the presence of a usable credential crosses the process boundary.
    check = """
        const {KeychainService} = await import(process.argv[1]);
        const [service, account] = process.argv[2].split('/');
        const value = await new KeychainService(service).getPassword(account);
        const token = value && JSON.parse(value).token;
        const ready = token?.refreshToken || (token?.accessToken && (!token.expiresAt || token.expiresAt > Date.now()));
        process.exitCode = ready ? 0 : 3;
    """
    r = _gemini_core(argv, check, target)
    return {0: "configured", 3: "needs_login"}.get(r.returncode, "unknown")


def gemini_account_stamp():
    # Detect a different native login without storing an account identifier.
    for filename in ("google_accounts.json", "oauth_creds.json"):
        try:
            return (gemini_home() / filename).stat().st_mtime_ns
        except OSError:
            continue
    return None


def gemini_access():
    """Check Code Assist eligibility with the cached account. No onboarding or model request."""
    check = """
        const {AuthType, getOauthClient, CodeAssistServer} = await import(process.argv[1]);
        const client = await getOauthClient(AuthType.LOGIN_WITH_GOOGLE, {
            getProxy: () => process.env.HTTPS_PROXY || process.env.HTTP_PROXY,
            isBrowserLaunchSuppressed: () => true, isInteractive: () => false
        });
        const project = process.env.GOOGLE_CLOUD_PROJECT || process.env.GOOGLE_CLOUD_PROJECT_ID;
        const server = new CodeAssistServer(client, project, {}, '');
        const access = await server.loadCodeAssist({
            cloudaicompanionProject: project,
            metadata: {ideType: 'IDE_UNSPECIFIED', platform: 'PLATFORM_UNSPECIFIED', pluginType: 'GEMINI', duetProject: project}
        });
        if (access.currentTier && (access.cloudaicompanionProject || project)) process.exitCode = 0;
        else if (!project && access.ineligibleTiers?.some(t => t.reasonCode === 'UNSUPPORTED_CLIENT')) process.exitCode = 10;
        else process.exitCode = 11;
    """
    try:
        result = _gemini_core(drivers._launcher("gemini"), check)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        result = None
    if result and result.returncode == 0:
        return "ready", None
    if result and result.returncode == 10:
        return "blocked", "Google 已确认登录。当前个人账号档位无法使用 Gemini CLI（UNSUPPORTED_CLIENT）。"
    return "unknown", "暂未确认 Code Assist 可用性，可重新检查。"


def login_status(actor, argv=None):
    argv = drivers._launcher(actor) if argv is None else argv
    if not argv:
        return "missing"
    try:
        return _login(actor, argv)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, AttributeError, TypeError):
        return "unknown"


def _gemini_sign_in(argv):
    # Keeping stdin open lets the native OAuth callback finish before ACP exits.
    with subprocess.Popen(
        [*argv, "--acp"], cwd=drivers.ROOT,
        env={**os.environ, "GEMINI_CLI_NO_RELAUNCH": "true"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        timer = threading.Timer(LOGIN_TIMEOUT, proc.kill)
        timer.start()
        try:
            for number, (method, params) in enumerate((
                ("initialize", {"protocolVersion": 1, "clientCapabilities": {}}),
                ("authenticate", {"methodId": "oauth-personal"}),
            ), 1):
                request = dict(jsonrpc="2.0", id=number, method=method, params=params)
                proc.stdin.write(json.dumps(request) + "\n")
                proc.stdin.flush()
                for line in proc.stdout:
                    message = json.loads(line)
                    if message.get("id") == number:
                        if "result" not in message:
                            raise ValueError("Gemini 未完成授权")
                        break
                else:
                    raise ValueError("Gemini 登录已中断")
        finally:
            timer.cancel()
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


# Only the installed adapter chooses the command. Web requests select a method ID.
LOGIN_METHODS = {
    "gpt": {"default": {"args": ["login"]}, "device": {"args": ["login", "--device-auth"], "name": "设备码登录"}},
    "claude": {"default": {"args": ["auth", "login"], "menu_enabled": True}},
    "gemini": {"default": {"args": ["--acp"], "acp_method": "oauth-personal",
                           "env": {"GEMINI_CLI_NO_RELAUNCH": "true", "NO_BROWSER": "true"}}},
    "antigravity": {"default": {"args": ["login", "--no-browser"], "fallback": ["acp", "--login"],
                               "hosts": ("accounts.google.com", "antigravity.google"), "check": ["login", "--status"]}},
}


def login_methods(client):
    return [{"id": key, "name": spec["name"]} for key, spec in LOGIN_METHODS.get(client, {}).items() if key != "default"]


def run_login(actor, *, account=False, interaction=None, method_id=None, env=None):
    """Open the installed provider's own browser sign-in, without a model prompt."""
    google_account = actor == "gemini" and account
    argv = antigravity.launcher() if google_account else drivers._launcher(actor)
    if not argv:
        raise FileNotFoundError("agy" if google_account else drivers.NAMES[actor])
    if interaction:
        spec = LOGIN_METHODS["antigravity" if google_account else actor][method_id or "default"]
        if google_account:
            env = antigravity.account_env()
        if "env" in spec:
            env = {**(env if env is not None else os.environ), **spec["env"]}
        used_primary = interaction.run(
            [*argv, *spec["args"]], drivers.ROOT, env, timeout=LOGIN_TIMEOUT,
            acp_method=spec.get("acp_method"), menu_enabled=spec.get("menu_enabled", False),
            hosts=spec.get("hosts"), fallback=[*argv, *spec["fallback"]] if "fallback" in spec else None,
        )
        if used_primary and "check" in spec:
            interaction.check_command = [*argv, *spec["check"]]
            interaction.check_env = env
        return
    if actor == "gemini" and not google_account:
        return _gemini_sign_in(argv)
    args = {"gemini": ["acp", "--login"], "claude": ["auth", "login"], "gpt": ["login"]}[actor]
    # The native console owns its callback and cancellation, including npm child processes.
    subprocess.run(
        [*argv, *args], cwd=drivers.ROOT, check=True, timeout=LOGIN_TIMEOUT,
        env=antigravity.account_env() if google_account else None,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def login_failure(exc):
    # CLI diagnostics may include a one-time code or an OAuth URL.
    if isinstance(exc, FileNotFoundError):
        return "未找到原生登录程序，请安装对应 CLI 后重试。"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "原生登录等待授权超时，可重新登录。"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"原生登录程序已退出（退出码 {exc.returncode}），可重试登录。"
    return "登录已取消或打开失败，可重新登录。"


def _codex_rate_limits(proc):
    def send(packet):
        proc.stdin.write(json.dumps(packet) + "\n")
        proc.stdin.flush()

    send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "room-workbench", "version": "1"}}})
    for line in proc.stdout:
        packet = json.loads(line)
        if packet.get("id") == 1:
            if "result" not in packet:
                break
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read", "params": {}})
        elif packet.get("id") == 2:
            return packet
    raise ValueError("Codex 未返回额度")


def codex_quota(env):
    """Read subscription limits from this profile's native client without starting a turn."""
    unavailable = {"status": "unavailable", "detail": "暂未取得 Codex 账号额度，可点击刷新重试。"}
    argv = drivers._launcher("gpt")
    if not argv:
        return {**unavailable, "detail": "未找到 Codex CLI。"}
    try:
        with ThreadPoolExecutor(1) as reader, subprocess.Popen(
            [*argv, "app-server"], cwd=drivers.ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt",
        ) as proc, drivers._process_tree(proc):
            packet = reader.submit(_codex_rate_limits, proc).result(timeout=20)
            proc.stdin.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        if "error" in packet:
            error = str(packet["error"]).lower()
            if re.search(r"api[ _-]?key|chatgpt authentication", error):
                return {**unavailable, "detail": "ChatGPT 订阅额度仅对账号登录可用。API Key 的用量在其提供方查看。"}
            return unavailable
        result = packet["result"]
        groups = dict(result.get("rateLimitsByLimitId") or {})
        default = result.get("rateLimits")
        if default:
            groups.setdefault(default.get("limitId") or "codex", default)
        windows = []
        for limit_id, group in groups.items():
            for name in ("primary", "secondary"):
                window = group.get(name) or {}
                used = window.get("usedPercent")
                if type(used) in (int, float) and 0 <= used <= 100:
                    windows.append(dict(limit_id=limit_id, minutes=window.get("windowDurationMins"),
                                        remaining_percent=100 - used, resets_at=window.get("resetsAt")))
        return {"status": "ready", "windows": windows} if windows else unavailable
    except TimeoutError:
        return {**unavailable, "detail": "读取 Codex 账号额度超时，可点击刷新重试。"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return unavailable


def _efforts(levels):
    return {v: v for v in levels if isinstance(v, str) and v != "auto" and re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", v)}


def _gemini_api_models(argv):
    # Keep the Key inside the native credential process. Only model capabilities cross stdout.
    query = """
        const {loadApiKey} = await import(process.argv[1]);
        const key = process.env.GEMINI_API_KEY || await loadApiKey();
        if (!key) process.exit(1);
        const base = (process.env.GOOGLE_GEMINI_BASE_URL || 'https://generativelanguage.googleapis.com').replace(/\\/+$/, '');
        const url = new URL(base + '/v1beta/models');
        url.searchParams.set('pageSize', '1000');
        const rows = [], seen = new Set();
        for (;;) {
            const res = await fetch(url, {headers: {'x-goog-api-key': key}, redirect: 'error'});
            if (!res.ok) process.exit(2);
            const page = await res.json();
            for (const m of page.models || []) {
                if (m.supportedGenerationMethods?.includes('generateContent') && m.name?.startsWith('models/')) {
                    rows.push({id: m.name.slice(7), thinking: m.thinking, supportedThinkingLevels: m.supportedThinkingLevels});
                }
            }
            if (!page.nextPageToken) break;
            if (seen.has(page.nextPageToken)) process.exit(3);
            seen.add(page.nextPageToken);
            url.searchParams.set('pageToken', page.nextPageToken);
        }
        console.log(JSON.stringify(rows));
    """
    return _gemini_core(argv, query)


def _models(actor, argv, selected=None):
    if actor == "claude":
        request = {"type": "control_request", "request_id": "catalog", "request": {"subtype": "initialize"}}
        result = _command(argv, "--print", "--verbose", "--input-format", "stream-json", "--output-format",
                          "stream-json", "--no-session-persistence", "--strict-mcp-config", "--tools", "",
                          "--setting-sources", "user", "--settings", '{"disableAllHooks":true}',
                          *(["--model", selected] if selected else []), input_text=json.dumps(request) + "\n")
        result.check_returncode()
        for line in result.stdout.splitlines():
            if not line.startswith("{"):
                continue
            packet = json.loads(line)
            response = packet.get("response", {})
            if packet.get("type") == "control_response" and response.get("request_id") == "catalog" and response.get("subtype") == "success":
                return "claude", {m["value"]: _efforts(m.get("supportedEffortLevels") or [])
                                 for m in response["response"]["models"] if m.get("value")}
        raise ValueError("Claude 未返回模型目录")
    if actor == "gemini":
        key = drivers.gemini_auth_method() == "gemini-api-key"
        result = _gemini_api_models(argv) if key else _command(argv, "models", "-o", "json")
        result.check_returncode()
        mappings = {}
        # The native keychain can print its storage backend before our one-line catalog.
        raw = result.stdout.rstrip().splitlines()[-1] if key else result.stdout
        for entry in json.loads(raw):
            model = entry["id"]
            if entry.get("thinking") is False:
                mappings[model] = {}
            elif entry.get("supportedThinkingLevels"):
                mappings[model] = {v.lower(): v.upper() for v in entry["supportedThinkingLevels"] if isinstance(v, str)}
            # These two native wire formats are verified for these discovered IDs.
            elif model in ("gemini-2.5-pro", "gemini-2.5-flash"):
                mappings[model] = {"low": 1024, "medium": 4096, "high": 8192}
            elif model == "gemini-3.8-flash":
                mappings[model] = {v: v.upper() for v in ("low", "medium", "high")}
            else:
                mappings[model] = {}
        return "gemini-api" if key else "gemini", mappings
    result = _command(argv, "debug", "models")
    result.check_returncode()
    return "codex", {
        m["slug"]: _efforts(i["effort"] for i in m.get("supported_reasoning_levels", []))
        for m in json.loads(result.stdout)["models"]
        if m.get("visibility") != "hide"
    }


def scan_models(actor, argv=None, *, selected=None):
    try:
        argv = drivers._launcher(actor) if argv is None else argv
        if not argv:
            return "unavailable", {}
        return _models(actor, argv, selected)
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError, KeyError, IndexError, TypeError):
        return "unavailable", {}


def local_info(actor, *, account=False):
    """Resolve the executable without starting a CLI or checking credentials."""
    argv = antigravity.launcher() if account else drivers._launcher(actor)
    return argv, dict(
        runner=actor,
        path=argv[-1] if argv else None,
        version=None,
        installed=bool(argv),
        login="unknown" if argv else "missing",
        model_source="antigravity" if account else "cli",
        models={},
        **({"cli_status": "unknown" if argv else "unchecked", "cli_detail": None} if account else {}),
    )


def inspect_runner(actor):
    argv, info = local_info(actor)
    if not argv:
        return info
    try:
        r = _command(argv, "--version")
        match = re.search(r"\b\d+\.\d+\.\d+[\w.-]*", r.stdout)
        info["version"] = match[0] if match and r.returncode == 0 else None
        info["login"] = login_status(actor, argv)
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError, TypeError):
        pass
    if info["login"] in READY_LOGINS:
        info["model_source"], info["models"] = scan_models(actor, argv)
    return info


def discover(account=False):
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {actor: (pool.submit(antigravity.inspect) if actor == "gemini" and account
                        else pool.submit(inspect_runner, actor)) for actor in drivers.NAMES}
        return {actor: job.result() for actor, job in jobs.items()}


def local_profiles(work=None):
    """Inventory names and source paths; leave profile contents and credentials local."""
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    found = []
    for actor, directory in (("claude", claude), ("gemini", gemini_home())):
        dirs = [directory]
        if work:
            dirs.append(work / ("." + actor))
        for d in dirs:
            found.extend(
                {"runner": actor, "kind": "agent", "name": p.stem, "path": str(p)}
                for p in sorted((d / "agents").glob("*.md"))
                if p.is_file()
            )
    for p in (gemini_home() / "extensions").glob("*/gemini-extension.json"):
        found.append({"runner": "gemini", "kind": "extension", "name": p.parent.name, "path": str(p)})
    paths = [codex / "config.toml"]
    if work:
        paths.append(work / ".codex/config.toml")
    for path in paths:
        if path.is_file():
            try:
                data = tomllib.loads(path.read_text("utf-8-sig"))
            except (OSError, ValueError):
                continue
            for section, kind in (("profiles", "profile"), ("model_providers", "provider")):
                names = data.get(section)
                if isinstance(names, dict):
                    for name in names:
                        item = {"runner": "gpt", "kind": kind, "name": name, "path": str(path)}
                        if kind == "provider":
                            item.update(config_section=f"model_providers.{name}", active=data.get("model_provider") == name,
                                        detail="Codex 配置中的模型服务来源，可供 Codex 使用。")
                        found.append(item)
    return found
