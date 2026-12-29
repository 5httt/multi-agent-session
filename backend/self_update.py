"""Discover official releases. Never accept a URL, command or path from the browser."""

import hashlib
import os
import platform
import re
import time
from pathlib import Path
from urllib.request import urlopen

from backend import ROOT
from backend.agents.client_releases import _metadata
from backend.agents.release_api import compare


REPO = "5httt/multi-agent-session"
GITHUB = f"https://github.com/{REPO}"
API = f"https://api.github.com/repos/{REPO}"
SOURCE = "Agent-Workbench-source.zip"
WINDOWS = "Agent-Workbench-Windows-x64.zip"
MAX_DOWNLOAD = 128 * 1024 * 1024
VERSION_PATTERN = r"(?:0|[1-9][0-9]{0,7})(?:\.(?:0|[1-9][0-9]{0,7})){2}"


def version(root=ROOT):
    value = (root / "VERSION").read_text("utf8").strip()
    if not re.fullmatch(VERSION_PATTERN, value):
        raise ValueError("工作台 VERSION 格式错误")
    return value


def installation(root):
    if (root / ".git").exists():
        return "git"
    if os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64"):
        return "windows"
    return "zip"


def check(root=ROOT):
    local = version(root)
    release = _metadata(f"{API}/releases/latest")
    tag = release.get("tag_name")
    if (not isinstance(tag, str) or not re.fullmatch("v" + VERSION_PATTERN, tag)
            or release.get("draft") or release.get("prerelease")):
        raise ValueError("未找到正式发布版本")
    return dict(version=local, latest=tag[1:], method=installation(root),
                status=compare(local, tag[1:]), notes=str(release.get("body") or "")[:3000],
                url=f"{GITHUB}/releases/tag/{tag}"), release


def download(release, method, target):
    name = WINDOWS if method == "windows" else SOURCE
    url = f"{GITHUB}/releases/download/{release['tag_name']}/{name}"
    asset = next((a for a in release.get("assets", []) if isinstance(a, dict)
                  and a.get("name") == name and a.get("browser_download_url") == url), {})
    digest = asset.get("digest") or ""
    if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or not isinstance(asset.get("size"), int) or not 0 < asset["size"] <= MAX_DOWNLOAD):
        raise ValueError(f"发布页缺少可校验的 {name}，请稍后重试")
    total = 0
    hasher = hashlib.sha256()
    with urlopen(url, timeout=30) as response, Path(target).open("xb") as out:
        if not response.geturl().startswith("https://"):
            raise ValueError("更新包地址需要 HTTPS")
        deadline = time.monotonic() + 240
        while chunk := response.read(262144):
            total += len(chunk)
            if total > asset["size"] or time.monotonic() > deadline:
                raise ValueError("更新包过大或下载超时")
            hasher.update(chunk)
            out.write(chunk)
    if total != asset["size"] or "sha256:" + hasher.hexdigest() != digest:
        raise ValueError("更新包大小或 SHA-256 校验失败")


class WebUpdate:
    """One prepared download per server. Only the main loop can swap a stopped service."""

    def __init__(self, service):
        self.service = service
        self.preparing = False
        self.pending = None
        self.writers = 0

    def request(self, action, data):
        import tempfile
        import updater
        from backend.workbench import ApiError

        if action == "check" and not data:
            try:
                return check()[0]
            except updater.ERRORS as exc:
                raise ApiError(502, "无法检查工作台版本，请检查网络后重试。") from exc
        if action != "apply" or set(data) != {"version"} or not isinstance(data["version"], str) or not re.fullmatch(
                VERSION_PATTERN, data["version"]):
            raise ApiError(400, "请先检查版本，再选择要安装的正式版")
        with self.service.condition:
            if self.preparing or self.pending:
                raise ApiError(409, "另一窗口正在更新")
            if self.service.active or updater.busy(self.service.db):
                return {"status":"busy"}
            self.preparing = True
        folder = None
        try:
            folder = tempfile.TemporaryDirectory(prefix="workbench-update-")
            plan = updater.prepare(ROOT, Path(folder.name), expected=data["version"])
            with self.service.condition:
                if self.writers > 1 or self.service.active or updater.busy(self.service.db):
                    return {"status":"busy"}
                self.pending = (folder, plan)
                self.service.updating = True
                folder = None
            return {"status":"restarting", "version":plan["target"]}
        except updater.ERRORS as exc:
            raise ApiError(409, f"更新准备失败，{exc}") from exc
        finally:
            if folder:
                folder.cleanup()
            with self.service.condition:
                self.preparing = False

    def restart(self, port):
        import sys
        import updater

        folder, plan = self.pending
        try:
            with folder:
                updater.apply(ROOT, self.service.root, plan)
        except updater.ERRORS as exc:
            print(f"工作台更新失败，{exc}", file=sys.stderr, flush=True)
        args = [sys.executable, "-E", "-X", "utf8", "-B", str(ROOT / "main.py"),
                "--no-open", "--port", str(port), "--data", str(self.service.root)]
        # Keep the Windows console attached to the replacement interpreter.
        if os.name == "nt":
            import subprocess
            raise SystemExit(subprocess.call(args))
        os.execv(sys.executable, args)
