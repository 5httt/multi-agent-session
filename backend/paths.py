"""Shared source locations, portable names and canonical workspace references."""

import ntpath
import os
import re
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

from backend import ROOT


DEFAULT_DATA = ROOT / ".room-data"
WEB_ROOT = ROOT / "web"
RUNTIME = ".runtime"
WORKSPACES = "workspaces"
FILE_LIBRARY = "file-library"
SESSION_DIR = ".agent/sessions"


def is_session_path(path):
    """Also shield nested projects while leaving .agent rules visible."""
    name = str(path).replace("\\", "/").casefold()
    return f"/{SESSION_DIR}/" in f"/{name}/"


def portable_name(value, maximum):
    if (not isinstance(value, str) or not 1 <= len(value) <= maximum or value.endswith((" ", "."))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', value)):
        return False
    if hasattr(ntpath, "isreserved"):
        return not ntpath.isreserved(value)
    return not PureWindowsPath(value).is_reserved()  # Python 3.12


def native_path(value):
    """Normalize extended Windows drive/UNC spelling without following links."""
    path = Path(value)
    if path.drive.startswith("\\\\?\\"):
        tail = str(path)[4:]
        if tail.upper().startswith("UNC\\"):
            return Path("\\\\" + tail[4:])
        if PureWindowsPath(tail).drive.endswith(":"):
            return Path(tail)
    return path


def resolved_folder(value):
    return native_path(Path(value).resolve())


def same_folder(work, stored):
    if work == native_path(stored):
        return True
    try:
        return work.samefile(stored)
    except (OSError, ValueError):
        return False


def file_reference(root, raw, data_root=None):
    """Resolve a local reference, keeping literal filenames distinct from line hints."""
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("文件路径无效")
    uri = raw.lower().startswith("file:")
    if uri:
        url = urlsplit(raw)
        drive = url.netloc if re.fullmatch(r"[a-zA-Z]:", url.netloc) else ""
        if (url.netloc.lower() not in ("", "localhost") and not drive) or url.query:
            raise PermissionError("仅允许项目本机文件")
        raw = drive + re.sub(r"^/(?=[a-zA-Z]:/)", "", url.path)
        if url.fragment:
            raw += "#" + url.fragment
    elif os.name == "nt":
        raw = str(native_path(re.sub(r"^/(?=[a-zA-Z]:/)", "", raw)))
    # Split before decoding so that an encoded '#' stays in the filename.
    mark = re.search(r"#L(\d+)(?:-L?(\d+))?$|:(\d+)(?::(\d+))?$", raw)
    line = end = column = 1
    if mark:
        if not uri and mark[1]:
            exact = project_file(root, raw, data_root)
            if exact.exists():
                return exact, line, end, column
        raw = raw[:mark.start()]
        line = int(mark[1] or mark[3])
        end, column = int(mark[2] or line), int(mark[4] or 1)
        if not (1 <= line <= end and column >= 1):
            raise ValueError("行列范围无效")
    if uri:
        raw = unquote(raw)
    if not raw or "\0" in raw:
        raise ValueError("文件路径无效")
    return project_file(root, raw, data_root), line, end, column


def project_file(root, name, data_root=None):
    """Resolve a file against a canonical project or run root, never against the server cwd."""
    if name.replace("\\", "/").startswith("//") or ":" in name[len(Path(name).drive):]:
        raise PermissionError("仅允许项目本机文件")
    if os.name != "nt" and "\\" in name and not (root / name).exists():
        name = name.replace("\\", "/")
    path = resolved_folder(root / name)
    if (not path.is_relative_to(root) or is_session_path(path) or any(p.casefold() == ".git" for p in path.relative_to(root).parts)
            or data_root is not None and data_root.is_relative_to(root) and path.is_relative_to(data_root)):
        raise PermissionError("文件不在本项目可浏览范围内")
    return path


def legacy_attachment(root, rid, aid):
    if not rid or not aid:
        return None
    base = root / "attachments"
    path = base / rid / aid
    if path.resolve() == path and path.is_relative_to(base):
        return path
