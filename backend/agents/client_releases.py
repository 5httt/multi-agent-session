"""Read public client release metadata. Downloads and installation stay with the user."""

import json
import platform
import re
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener

from backend.agents.client_versions import NPM_PACKAGES


def _npm(client, name, website):
    options = " --ignore-scripts" if client == "pi" else ""
    return name, website, f"npm install -g{options} {NPM_PACKAGES[client]}"


CLIENTS = {
    "codex": _npm("codex", "Codex", "https://github.com/openai/codex"),
    "claude": _npm("claude", "Claude Code", "https://code.claude.com/docs/en/quickstart"),
    "antigravity": ("Antigravity CLI", "https://antigravity.google/docs/getting-started/?tab=cli", None),
    "gemini": _npm("gemini", "Gemini CLI", "https://github.com/google-gemini/gemini-cli"),
    "workbuddy": ("WorkBuddy 国际版", "https://www.workbuddy.ai/", None),
    "workbuddy-cn": ("WorkBuddy 中国版", "https://www.workbuddy.cn/", None),
    "codebuddy": _npm("codebuddy", "CodeBuddy Code", "https://www.codebuddy.cn/docs/cli/quickstart"),
    "kimi": _npm("kimi", "Kimi Code", "https://github.com/MoonshotAI/kimi-code"),
    "pi": _npm("pi", "Pi", "https://pi.dev/"),
    "opencode": _npm("opencode", "OpenCode", "https://opencode.ai/docs/"),
    "qwen": _npm("qwen", "Qwen Code", "https://github.com/QwenLM/qwen-code"),
    "aider": ("Aider", "https://aider.chat/docs/install.html", "python -m pip install --upgrade aider-chat"),
    "ollama": ("Ollama", "https://ollama.com/download", None),
    "dsh": _npm("dsh", "DeepSeek Harness", "https://github.com/deepseek-ai/deepseek-harness"),
}

_WINDOWS_X64 = platform.system() == "Windows" and platform.machine().lower() in ("amd64", "x86_64")
_AGY = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/windows_amd64.json"
_LIMIT = 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_open = build_opener(_NoRedirect).open


def _metadata(url):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Agent-Workbench"})
    try:
        with _open(request, timeout=6) as response:
            body = response.read(_LIMIT + 1)
    except HTTPException as exc:
        raise OSError("版本服务连接中断") from exc
    if len(body) > _LIMIT:
        raise ValueError("版本信息过大")
    data = json.loads(body.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("无法读取版本信息")
    return data


def _version(value):
    if not isinstance(value, str) or len(value) > 80 or not re.fullmatch(
            r"[0-9]+(?:\.[0-9]+){2,3}(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?", value):
        raise ValueError("版本号无效")
    return value


def _item(version, url=None, label=None):
    return dict(latest=version, download_url=url, download_label=label if url else None)


def _github(repo, prefix, filename, label):
    data = _metadata(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith(prefix):
        raise ValueError("发布标签无效")
    version = _version(tag[len(prefix):])
    expected = f"https://github.com/{repo}/releases/download/{tag}/{filename}"
    if _WINDOWS_X64 and isinstance(data.get("assets"), list):
        for asset in data["assets"]:
            if isinstance(asset, dict) and asset.get("name") == filename and asset.get("browser_download_url") == expected:
                return _item(version, expected, label)
    return _item(version)


def release(client_id):
    if not isinstance(client_id, str) or client_id not in CLIENTS:
        raise ValueError("未知客户端")
    if client_id == "codex" and _WINDOWS_X64:
        try:
            native = _github("openai/codex", "rust-v", "codex-x86_64-pc-windows-msvc.exe.zip", "下载 CLI（ZIP）")
            if native["download_url"]:
                return native
        except (OSError, ValueError):
            pass  # The public npm channel also publishes Codex.
    if client_id in NPM_PACKAGES:
        package = NPM_PACKAGES[client_id]
        data = _metadata(f"https://registry.npmjs.org/{package.replace('/', '%2f')}/latest")
        version = _version(data.get("version"))
        url = f"https://registry.npmjs.org/{package}/-/{package.split('/')[-1]}-{version}.tgz"
        dist = data.get("dist")
        if data.get("name") != package or not isinstance(dist, dict) or dist.get("tarball") != url:
            raise ValueError("npm 包信息与客户端不匹配")
        item = _item(version, url, "下载 npm 包（TGZ）")
        engines = data.get("engines")
        node = engines.get("node") if isinstance(engines, dict) else None
        if isinstance(node, str) and re.fullmatch(r"[0-9. xXv~^|>=<*-]{1,100}", node):
            item["node_requirement"] = node
        return item
    if client_id == "ollama":
        return _github("ollama/ollama", "v", "OllamaSetup.exe", "下载 Windows 安装包")
    if client_id == "aider":
        data = _metadata("https://pypi.org/pypi/aider-chat/json")
        info = data.get("info")
        if not isinstance(info, dict) or info.get("name") != "aider-chat":
            raise ValueError("PyPI 包信息不匹配")
        version = _version(info.get("version"))
        wheel = f"aider_chat-{version}-py3-none-any.whl"
        for asset in data["urls"] if isinstance(data.get("urls"), list) else ():
            if isinstance(asset, dict) and asset.get("filename") == wheel and not asset.get("yanked"):
                url = asset.get("url")
                if isinstance(url, str) and re.fullmatch(
                        r"https://files\.pythonhosted\.org/packages/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{60}/" + re.escape(wheel), url):
                    return _item(version, url, "下载 Python 包（WHL）")
        return _item(version)
    if not _WINDOWS_X64:
        raise ValueError("此平台请在官网查看可用版本")
    if client_id == "antigravity":
        data = _metadata(_AGY)
        version = _version(data.get("version"))
        target = (r"https://storage\.googleapis\.com/antigravity-public/antigravity-cli/"
                  + re.escape(version) + r"-[0-9]+/windows-x64/cli_windows_x64\.exe")
        label = "下载 agy（x64）"
    else:
        region = "ai" if client_id == "workbuddy" else "cn"
        data = _metadata(f"https://www.workbuddy.{region}/v2/update?platform=workbuddy-win32-x64-user")
        build = _version(data.get("version"))
        version = ".".join(build.split(".")[:3])  # Desktop installation folders omit the build number.
        target = (rf"https://download\.codebuddy\.{region}/workbuddy/saas/win32-x64-user/"
                  + "WorkBuddy-win32-x64-user-" + re.escape(build) + r"-[a-fA-F0-9]+\.exe")
        label = "下载 Windows 安装包"
    url = data.get("url")
    if not isinstance(url, str) or not re.fullmatch(target, url):
        raise ValueError("官方发布地址与版本不匹配")
    return _item(version, url, label)
