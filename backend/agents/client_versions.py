"""Local version inventory. Browsing the catalog never starts a client."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from backend.agents import antigravity, drivers, installations


NPM_PACKAGES = {
    "codex": drivers.PACKAGES["gpt"],
    "gemini": drivers.PACKAGES["gemini"],
    "claude": drivers.PACKAGES["claude"],
    "pi": "@earendil-works/pi-coding-agent",
    "kimi": "@moonshot-ai/kimi-code",
    "dsh": "@deepseek-ai/dsh",
    "qwen": "@qwen-code/qwen-code",
    "opencode": "@opencode/cli",
    "codebuddy": "@tencent-ai/codebuddy-code",
}
_LEGACY_PACKAGES = {"pi": "@mariozechner/pi-coding-agent", "opencode": "opencode-ai"}
_WORKBUDDY = {"workbuddy": "WorkBuddyAI", "workbuddy-cn": "WorkBuddy"}
CLIENTS = frozenset((*NPM_PACKAGES, *_WORKBUDDY, "antigravity", "aider", "ollama"))
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:\.\d+)?(?:-[\w.-]+)?(?:\+[\w.-]+)?", re.ASCII)


def _workbuddy(stem):
    # Both editions use the same embedded CLI filename. Identify the launcher first.
    locations = list(installations.windows_workbuddy()) if os.name == "nt" else []
    if path := shutil.which(stem):
        locations.append(Path(path))
    if local := os.getenv("LOCALAPPDATA"):
        locations.extend([Path(local) / "Programs" / stem, Path(local) / stem])
    for path in locations:
        if path.is_dir():
            path /= stem + ".exe"
        if path.stem.casefold() == stem.casefold() and path.suffix.lower() in (".exe", "") and path.is_file():
            return str(path)


def _command(client):
    if client in ("codex", "claude", "gemini"):
        return drivers._launcher("gpt" if client == "codex" else client)
    if client == "antigravity":
        return antigravity.launcher()
    if client in _WORKBUDDY:
        path = _workbuddy(_WORKBUDDY[client])
    elif client == "codebuddy":
        path = next((item["path"] for item in installations.candidates() if item["name"] == "CodeBuddy Code"), None)
    else:
        dirs = [*os.get_exec_path(), str(Path.home() / ".local/bin")]
        if client == "ollama" and os.getenv("LOCALAPPDATA"):
            dirs.append(str(Path(os.environ["LOCALAPPDATA"]) / "Programs/Ollama"))
        path = shutil.which(client, path=os.pathsep.join(dirs))
    return [path] if path else []


def _file_version(path):
    """Read an executable's fixed Windows version resource without loading the executable."""
    if os.name != "nt" or path.suffix.lower() != ".exe":
        return None
    import ctypes

    api = ctypes.windll.version
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if size <= 0:
        return None
    data = ctypes.create_string_buffer(size)
    ptr = ctypes.POINTER(ctypes.c_uint32)()
    length = ctypes.c_uint()
    if (api.GetFileVersionInfoW(str(path), 0, size, data)
            and api.VerQueryValueW(data, "\\", ctypes.byref(ptr), ctypes.byref(length))
            and length.value >= 16 and ptr[0] == 0xFEEF04BD and (ptr[2] or ptr[3])):
        parts = [ptr[2] >> 16, ptr[2] & 65535, ptr[3] >> 16, ptr[3] & 65535]
        return ".".join(map(str, parts if parts[-1] else parts[:3]))


def _metadata(client, path):
    if client in _WORKBUDDY and (bundle := installations.workbuddy_bundle(path.parent)):
        root = bundle.parents[len(installations.BUNDLED_WORKBUDDY.parts) - 1]
        if root.parent.name == "versions" and _VERSION.fullmatch(root.name):
            return root.name
    if client == "pi":
        current = path.parent.parent / "install/current-version"
        if current.is_file() and _VERSION.fullmatch(version := current.read_text("utf-8-sig").strip()):
            return version
    if package := NPM_PACKAGES.get(client):
        # npm uses command shims on Windows and symlinks or direct JS entry points elsewhere.
        entry = path.resolve()
        names = [package]
        if client in _LEGACY_PACKAGES:
            names.append(_LEGACY_PACKAGES[client])
        packages = [entry.parent / "node_modules" / name for name in names]
        for root in [*packages, *entry.parents[:3]]:
            manifest = root / "package.json"
            if not manifest.is_file():
                continue
            try:
                info = json.loads(manifest.read_text("utf-8-sig"))
            except (ValueError, OSError):
                continue
            if (isinstance(info, dict) and info.get("name") in names
                    and _VERSION.fullmatch(str(info.get("version")))):
                return info["version"]
    return _file_version(path)


def _probe(client, command):
    # A desktop launcher or a custom runtime override must never be started as a version probe.
    name = "agy" if client == "antigravity" else client
    program = Path(command[0]).stem.lower()
    native = len(command) == 1 and program == name
    node = (client in ("gemini", "codex", "claude") and len(command) == 2 and program == "node"
            and Path(command[1]).suffix.lower() in (".js", ".mjs", ".cjs"))
    if client in _WORKBUDDY or not (native or node):
        return None
    env = dict(os.environ, NO_UPDATE_NOTIFIER="1", DISABLE_AUTOUPDATER="1")
    with tempfile.TemporaryDirectory() as cwd:
        with drivers._start_cli([*command, "--version"], cwd, env) as proc, \
             drivers._process_tree(proc, suspended=bool(drivers.SUSPENDED)):
            out, err = proc.communicate(timeout=5)
    if proc.returncode:
        return None
    # Ollama can report the server version in stdout and a different client version in stderr.
    if client == "ollama" and (match := re.search(r"client version is v?(" + _VERSION.pattern + ")", err, re.I)):
        return match[1]
    for line in (out + "\n" + err).splitlines():
        value = line.strip()
        if (re.fullmatch(r"v?" + _VERSION.pattern + r"(?:\s+\(Claude Code\))?", value, re.I)
                or re.match(rf"(?:{name}\b|(?:warning:\s*)?client version\b)", value, re.I)):
            if found := _VERSION.search(value):
                return found[0]


def local_client(client_id, *, probe=False):
    if not isinstance(client_id, str) or client_id not in CLIENTS:
        raise ValueError("未知客户端")
    result = dict(installed=False, version=None, path=None)
    try:
        command = _command(client_id)
        if not command:
            return result
        path = Path(command[-1])
        result.update(installed=True, path=str(path))
        result["version"] = _metadata(client_id, path)
        if probe and not result["version"]:
            result["version"] = _probe(client_id, command)
    except (OSError, ValueError, subprocess.SubprocessError, drivers.ProcessExitUnknown):
        pass
    return result
