"""Resolve user-facing file references against the workspace of their originating run."""

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

from backend.workbench import ApiError


RASTER = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__"}


def locate(service, rid, params):
    root = service.workspace(rid).resolve()
    if run_id := params.get("run_id"):
        with service.condition:
            row = service.db.execute("SELECT coalesce(r.worktree,CASE WHEN r.participant_id IS NULL THEN c.legacy_dir END) "
                                     "FROM runs r LEFT JOIN chats c ON c.id=r.chat_id WHERE r.id=? AND r.room_id=?",
                                     (run_id, rid)).fetchone()
        if not row:
            raise ApiError(404, "运行不属于此群")
        if row[0]:
            root = Path(row[0]).resolve()
    raw = params.get("path", ".")
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ApiError(400, "文件路径无效")
    if raw.lower().startswith("file:"):
        uri = urlsplit(raw)
        drive = uri.netloc if re.fullmatch(r"[a-zA-Z]:", uri.netloc) else ""
        if uri.netloc.lower() not in ("", "localhost") and not drive or uri.query:
            raise ApiError(403, "仅允许项目本机文件")
        raw = drive + re.sub(r"^/(?=[a-zA-Z]:/)", "", unquote(uri.path))
        if uri.fragment:
            raw += "#" + uri.fragment
    mark = re.search(r"#L(\d+)(?:-L?(\d+))?$|:(\d+)(?::(\d+))?$", raw)
    line = end = column = 1
    if mark:
        raw = raw[:mark.start()]
        line = int(mark[1] or mark[3])
        end, column = int(mark[2] or line), int(mark[4] or 1)
        if not (1 <= line <= end and column >= 1):
            raise ApiError(400, "行列范围无效")
    path = Path(raw)
    if raw.replace("\\", "/").startswith("//") or ":" in raw[len(path.drive):]:
        raise ApiError(403, "仅允许项目本机文件")
    path = (root / path).resolve()
    if (not path.is_relative_to(root) or any(part.casefold() == ".git" for part in path.relative_to(root).parts)
            or service.root.is_relative_to(root) and path.is_relative_to(service.root)):
        raise ApiError(403, "文件不在本项目可浏览范围内")
    if not path.exists():
        raise ApiError(404, "项目文件已移除或工作树已不存在")
    return root, path, line, end, column


def browse(service, rid, action, params):
    root, path, line, end, column = locate(service, rid, params)
    relative = path.relative_to(root).as_posix()
    if action == "files":
        if not path.is_dir():
            raise ApiError(400, "需要目录")
        query = str(params.get("q", "")).casefold()
        entries = []
        for base, dirs, files in os.walk(path):
            base = Path(base)
            dirs[:] = sorted(d for d in dirs if d.casefold() not in SKIP_DIRS and not (base / d).is_symlink()
                             and not (base / d).is_junction() and base / d != service.root)
            for name in dirs + sorted(files):
                item = base / name
                if query in name.casefold() and not item.is_symlink() and name.casefold() != ".git":
                    entries.append(dict(path=item.relative_to(root).as_posix(), name=name,
                                        kind="directory" if name in dirs else "file"))
                    if len(entries) > 300:
                        return 200, {"entries": entries[:300], "truncated": True}
            if not query:
                break
        return 200, {"entries": entries, "truncated": False}
    if not path.is_file():
        raise ApiError(400, "需要文件")
    meta = dict(path=relative, line=line, end_line=end, column=column, size=path.stat().st_size)
    if action == "file/open":
        mode = params.get("action")
        if os.name != "nt" or mode not in ("editor", "reveal"):
            raise ApiError(400, "请选择 Windows 编辑器或资源管理器")
        windows = Path(os.environ["SystemRoot"])
        if mode == "reveal":
            args = [windows / "explorer.exe", "/select,", path]
        else:
            editors = [Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Microsoft VS Code/Code.exe",
                       Path(os.environ["ProgramFiles"]) / "Microsoft VS Code/Code.exe"]
            editor = next((p for p in editors if p.is_absolute() and p.is_file()), None)
            args = [editor, "--goto", f"{path}:{line}:{column}"] if editor else [windows / "System32/notepad.exe", path]
        subprocess.Popen(args, cwd=windows)
        return 200, dict(meta, opened=mode)
    mime = RASTER.get(path.suffix.lower())
    if action == "file/data":
        if not mime:
            raise ApiError(415, "仅提供栅格图片预览")
        if meta["size"] > 32 * 1024 * 1024:
            raise ApiError(413, "图片超过预览大小")
        return 200, path.read_bytes(), mime
    if mime:
        return 200, dict(meta, kind="image", mime=mime)
    first = max(1, int(params.get("start_line", max(1, line - 10))))
    with path.open("rb") as stream:
        if b"\0" in stream.read(8192):
            return 200, dict(meta, kind="binary")
        stream.seek(0)
        parts = []
        used = 0
        truncated_lines = []
        index = 0
        while raw := stream.readline(65537):
            index += 1
            if len(raw) > 65536:
                end_chunk = raw
                while end_chunk and not end_chunk.endswith(b"\n"):
                    end_chunk = stream.readline(65536)
                raw = raw[:65536] + b"\n"
                if index >= first:
                    truncated_lines.append(index)
            if index < first:
                continue
            parts.append(raw[:65536].decode("utf-8-sig" if index == 1 else "utf8", errors="replace"))
            used += len(raw)
            if used >= 262144 or len(parts) >= 400:
                break
        more = bool(stream.read(1))
    return 200, dict(meta, kind="text", text="".join(parts), start_line=first,
                     next_line=first + len(parts) if more else None, truncated_lines=truncated_lines)
