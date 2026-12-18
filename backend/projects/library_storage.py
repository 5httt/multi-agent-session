"""The active folder selects new writes. Each file retains its original project archive."""

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from backend.paths import FILE_LIBRARY, portable_name
from backend.workbench import ApiError, absolute_folder


ARCHIVE = "files.sqlite3"


def configure(db, data_dir):
    db.execute("CREATE TABLE IF NOT EXISTS file_library_root(id INTEGER PRIMARY KEY CHECK(id=1),path TEXT NOT NULL)")
    if not db.execute("SELECT 1 FROM file_library_root").fetchone():
        default = data_dir / FILE_LIBRARY
        default.mkdir(exist_ok=True)
        db.execute("INSERT INTO file_library_root VALUES(1,?)", (str(default),))
    columns = {row[1] for row in db.execute("PRAGMA table_info(attachments)")}
    if "storage_root" not in columns:
        db.execute("ALTER TABLE attachments ADD COLUMN storage_root TEXT")
    if "folder" not in columns:
        db.execute("ALTER TABLE attachments ADD COLUMN folder TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS located_files ON attachments(storage_root,project_id,published,folder)")
    db.execute("CREATE TABLE IF NOT EXISTS file_library_cleanup(root TEXT NOT NULL,project_id TEXT NOT NULL,"
               "file_id TEXT PRIMARY KEY)")
    db.execute("CREATE TRIGGER IF NOT EXISTS discard_stored_file AFTER DELETE ON attachments "
               "WHEN OLD.storage_root IS NOT NULL BEGIN INSERT OR IGNORE INTO file_library_cleanup "
               "VALUES(OLD.storage_root,OLD.project_id,OLD.id); END")


def active_root(db):
    return Path(db.execute("SELECT path FROM file_library_root WHERE id=1").fetchone()[0])


def root_setting(db, data_dir, update=None):
    if update is not None:
        if set(update) != {"path"} or not isinstance(update["path"], str):
            raise ApiError(400, "请选择一个已有的绝对文件夹路径")
        path = absolute_folder(update["path"])
        if not path.is_dir() or path.is_relative_to(data_dir) and path != data_dir / FILE_LIBRARY:
            raise ApiError(400, "请选择可访问的资料文件夹")
        db.execute("UPDATE file_library_root SET path=? WHERE id=1", (str(path),))
    path = active_root(db)
    return dict(path=str(path), available=path.is_dir())


def relative_folder(value):
    if not isinstance(value, str) or len(value) > 2000:
        raise ApiError(400, "资料子目录路径无效")
    parts = value.replace("\\", "/").split("/") if value else []
    if any(not portable_name(part, 255) for part in parts):
        raise ApiError(400, "仅允许根文件夹内的相对子目录")
    return "/".join(parts)


@contextmanager
def archive(root, pid, *, write=False, create=False):
    root = Path(root)
    if not re.fullmatch("[a-f0-9]{32}", pid):
        raise ApiError(409, "项目编号无效")
    directory = root / pid
    path = directory / ARCHIVE
    try:
        if root.resolve() != root or not root.is_dir():
            raise ApiError(503, "原资料根文件夹暂不可用，请检查磁盘")
        if path.resolve() != path:
            raise ApiError(409, "资料目录或数据库指向了其他位置")
        exists = path.is_file()
        if not exists and not create:
            raise ApiError(410, "原项目资料库不在此位置")
        if create:
            directory.mkdir(exist_ok=True)
        mode = "rw" if exists and write else "rwc" if create else "ro"
        with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)) as data:
            data.execute("PRAGMA foreign_keys=ON")
            data.execute("PRAGMA trusted_schema=OFF")
            with data:
                if not exists:
                    data.execute("BEGIN IMMEDIATE")
                    data.execute("CREATE TABLE library_project(id TEXT PRIMARY KEY)")
                    data.execute("INSERT INTO library_project VALUES(?)", (pid,))
                    data.execute("CREATE TABLE files(id TEXT PRIMARY KEY,name TEXT,folder TEXT,mime TEXT,size INTEGER,sha256 TEXT)")
                    data.execute("CREATE TABLE attachment_chunks(file_id TEXT REFERENCES files(id) ON DELETE CASCADE,"
                                 "part INTEGER,data BLOB NOT NULL,PRIMARY KEY(file_id,part)) WITHOUT ROWID")
                elif data.execute("SELECT id FROM library_project").fetchall() != [(pid,)]:
                    raise ApiError(409, "此编号目录下已有其他资料库")
                yield data
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise ApiError(409, "此编号目录已有其他数据库，请选择其他资料根目录") from exc
        raise ApiError(503, "项目资料数据库暂不可用，请检查磁盘或占用情况") from exc
    except sqlite3.DatabaseError as exc:
        raise ApiError(409, "项目资料数据库格式或内容无效") from exc
    except OSError as exc:
        raise ApiError(503, "无法打开项目资料目录，请检查磁盘与权限") from exc


def collect(db, root=None, pid=None):
    query = "SELECT root,project_id,file_id FROM file_library_cleanup"
    args = ()
    if root is not None:
        query += " WHERE root=? AND project_id=?"
        args = (str(root), pid)
    for location, project_id, fid in db.execute(query, args).fetchall():
        try:
            with archive(location, project_id, write=True) as data:
                data.execute("DELETE FROM files WHERE id=?", (fid,))
        except ApiError:
            continue  # An offline volume can be collected when it returns.
        db.execute("DELETE FROM file_library_cleanup WHERE file_id=?", (fid,))


def tree(db, data_dir, params):
    root = active_root(db)
    if params.get("root") is not None and params["root"] != str(root):
        raise ApiError(409, "资料根目录已切换，请刷新目录树")
    rel = relative_folder(params.get("path", ""))
    base = root / rel
    if not root.is_dir():
        raise ApiError(503, "当前资料根文件夹暂不可用")
    if base.resolve() != base or (root != data_dir / FILE_LIBRARY and base.is_relative_to(data_dir)):
        raise ApiError(403, "该目录不在可浏览范围内")
    head, _, sub = rel.partition("/")
    pid = head if head and db.execute("SELECT 1 FROM projects WHERE id=?", (head,)).fetchone() else None
    folders, files = {}, []

    def folder(name):
        return folders.setdefault(name, dict(name=name, kind="directory", path="/".join(filter(None, (rel, name)))))

    on_disk = base.is_dir()
    if on_disk:
        try:
            with os.scandir(base) as entries:
                for entry in entries:
                    if entry.is_symlink() or (os.name == "nt" and os.path.isjunction(entry.path)):
                        continue
                    if pid and not sub and entry.name in (ARCHIVE, ARCHIVE + "-wal", ARCHIVE + "-shm", ARCHIVE + "-journal"):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if base / entry.name != data_dir:
                            folder(entry.name)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(dict(name=entry.name, kind="file", source="disk",
                                          path="/".join(filter(None, (rel, entry.name)))))
        except OSError as exc:
            raise ApiError(403, "无法列出该目录") from exc
    if not rel and folders:
        for project_id, name in db.execute("SELECT id,name FROM projects WHERE id IN (SELECT value FROM json_each(?))",
                                           (json.dumps(list(folders)),)):
            folders[project_id].update(project_id=project_id, project_name=name)
    if pid:
        sources = " FROM attachments WHERE storage_root=? AND project_id=? AND published=1"
        scope = (str(root), pid)
        files.extend(dict(row, kind="file", source="library") for row in db.execute(
            "SELECT id,name,mime,size" + sources + " AND folder=?", (*scope, sub)))
        prefix = sub + "/" if sub else ""
        # The range [name/, name0) uses the folder index and treats % and _ literally.
        suffix = " AND folder>=? AND folder<?" if sub else " AND folder>''"
        args = (*scope, prefix, sub + "0") if sub else scope
        for (child,) in db.execute("SELECT DISTINCT folder" + sources + suffix, args):
            folder(child[len(prefix):].split("/", 1)[0])
    if not on_disk and not (folders or files):
        raise ApiError(404, "资料子目录不存在")
    by_name = lambda e: (e["name"].casefold(), e.get("id", ""))
    return dict(root=str(root), path=rel, entries=sorted(folders.values(), key=by_name) + sorted(files, key=by_name))
