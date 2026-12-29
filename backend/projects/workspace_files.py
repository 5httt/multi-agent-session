"""Resolve user-facing file references against the workspace of their originating run."""

import hashlib
import os
import subprocess
from pathlib import Path

from backend.paths import file_reference, is_session_path, resolved_folder
from backend.workbench import ApiError


RASTER = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
SKIP_DIRS = {"node_modules", ".venv", "__pycache__"}
SNAPSHOT_SKIP = SKIP_DIRS | {".next", "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache", "target", "venv"}


def walk_project(start, data_root, *, snapshot=False):
    """Read a directory once, without following links or indexing the running service."""
    skip = SNAPSHOT_SKIP if snapshot else SKIP_DIRS
    pending = [(start, "")]
    while pending:
        base, prefix = pending.pop()
        dirs, files = [], []
        with os.scandir(base) as items:
            for item in items:
                if item.is_symlink() or item.name.casefold() == ".git" or (
                        item.name.casefold() == "sessions" and is_session_path(item.path)):
                    continue
                if item.is_dir(follow_symlinks=False):
                    name = item.name if snapshot else item.name.casefold()
                    # pytest numbers its per-run scratch directories under pytest-of-<user>.
                    if (snapshot and base.name.startswith("pytest-of-") and name.startswith("pytest-")
                            and (name[7:].isdigit() or name == "pytest-current")):
                        continue
                    if (name not in skip and base / item.name != data_root
                            and not (os.name == "nt" and os.path.isjunction(item.path))):
                        dirs.append(item.name)
                elif item.is_file(follow_symlinks=False):
                    files.append(item)
        if not snapshot:
            dirs.sort()
        yield prefix, dirs, files
        pending.extend((base / name, prefix + name + "/") for name in reversed(dirs))


def _windows_snapshot_opener(path, flags):
    try:
        return os.open(path, flags)
    except PermissionError:
        # The CRT denies delete sharing. A live NamedTemporaryFile already holds
        # delete access, even when its owner permits other processes to read it.
        import _winapi
        import msvcrt
        share = 1 | 2 | 4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, share, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            return msvcrt.open_osfhandle(handle, flags)
        except OSError:
            _winapi.CloseHandle(handle)
            raise


def file_state(cwd, data_root):
    try:
        return _file_state(cwd, data_root)
    except FileNotFoundError:
        # A file or directory disappeared after scandir. Rebuild once from disk
        # so real deletions remain visible and no partial snapshot is returned.
        return _file_state(cwd, data_root)


def _file_state(cwd, data_root):
    # Reuse one buffer, but always hash the bytes. Review must catch edits even
    # when a program has restored both the old file length and timestamp.
    files = {}
    buffer = memoryview(bytearray(256 * 1024))
    opener = _windows_snapshot_opener if os.name == "nt" else None
    for prefix, _, entries in walk_project(resolved_folder(cwd), data_root, snapshot=True):
        for item in entries:
            # Runtime mutexes can be byte-locked for the application's whole lifetime.
            # Exclude them consistently even while unlocked. Keep dependency lockfiles.
            if ("/" + prefix).casefold().endswith("/.data/") and item.name.casefold().endswith(".lock"):
                continue
            relative = prefix + item.name
            digest = hashlib.sha256()
            try:
                with open(item.path, "rb", buffering=0, opener=opener) as stream:
                    while size := stream.readinto(buffer):
                        digest.update(buffer[:size])
            except PermissionError as exc:
                # readinto on Windows may return EACCES without a filename.
                raise PermissionError(f"项目快照无法读取 {relative}，文件可能被占用或没有读取权限") from exc
            files[relative] = digest.hexdigest()
    return files


def locate(service, rid, params):
    root = service.workspace(rid)
    if run_id := params.get("run_id"):
        with service.condition:
            row = service.db.execute("SELECT coalesce(r.worktree,CASE WHEN r.participant_id IS NULL THEN c.legacy_dir END) "
                                     "FROM runs r LEFT JOIN chats c ON c.id=r.chat_id WHERE r.id=? AND r.room_id=?",
                                     (run_id, rid)).fetchone()
        if not row:
            raise ApiError(404, "运行不属于此群")
        if row[0]:
            root = Path(row[0])
    try:
        root = resolved_folder(root)
        path, line, end, column = file_reference(root, params.get("path", "."), service.root)
    except PermissionError as exc:
        raise ApiError(403, "文件不在本项目可浏览范围内") from exc
    except (ValueError, RuntimeError, OSError) as exc:
        raise ApiError(400, "文件路径或行列范围无效") from exc
    if not path.exists():
        raise ApiError(404, "项目文件已移除或工作树已不存在")
    return root, path, line, end, column


def browse(service, rid, action, params):
    root, path, line, end, column = locate(service, rid, params)
    relative = path.relative_to(root).as_posix()
    if action == "files":
        if not path.is_dir():
            raise ApiError(400, "需要目录")
        query = str(params.get("q", "")).replace("\\", "/").casefold()
        entries = []
        parent = "" if relative == "." else relative + "/"
        try:
            for prefix, dirs, files in walk_project(path, service.root):
                for kind, names in (("directory", dirs), ("file", sorted(item.name for item in files))):
                    for name in names:
                        key = parent + prefix + name
                        if query and query not in (key if "/" in query else name).casefold():
                            continue
                        if len(entries) == 300:
                            return 200, {"entries": entries, "truncated": True}
                        entries.append(dict(path=key, name=name, kind=kind))
                if not query:
                    break
        except OSError as exc:
            raise ApiError(403, "无法列出项目目录") from exc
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
