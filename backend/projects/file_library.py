"""Project-owned files in SQLite. Downloads address immutable byte ranges."""

import base64
import hashlib
import hmac
import json
import mimetypes
import re
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote

from backend.paths import legacy_attachment
from backend.projects import library_storage
from backend.workbench import ApiError


CHUNK_SIZE = 256 * 1024
TOOL_CHUNK = 3072
PAGE_SIZE = 20
META = "id,name,mime,size,sha256"
SCHEMA = """
CREATE TABLE IF NOT EXISTS attachments(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
 room_id TEXT REFERENCES rooms(id) ON DELETE SET NULL, name TEXT NOT NULL,mime TEXT NOT NULL,
 size INTEGER NOT NULL,sha256 TEXT NOT NULL,bound_event INTEGER,published INTEGER NOT NULL,
 stored INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS project_files ON attachments(project_id,published);
CREATE INDEX IF NOT EXISTS room_attachments ON attachments(room_id);
CREATE TABLE IF NOT EXISTS attachment_chunks(
 file_id TEXT NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
 part INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(file_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS attachment_events(
 file_id TEXT NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
 event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,PRIMARY KEY(file_id,event_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS linked_file_events ON attachment_events(event_id);
CREATE INDEX IF NOT EXISTS room_events_with_files ON events(room_id,id) WHERE attachments!='[]';
CREATE TABLE IF NOT EXISTS attachment_deliveries(
 run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
 attachment_id TEXT NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
 event_id INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',PRIMARY KEY(run_id,attachment_id));
CREATE TABLE IF NOT EXISTS file_library_seats(
 room_id TEXT NOT NULL, participant_id TEXT NOT NULL,PRIMARY KEY(room_id,participant_id),
 FOREIGN KEY(room_id,participant_id) REFERENCES chat_participants(room_id,id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS file_library_owner(
 id INTEGER PRIMARY KEY CHECK(id=1),token TEXT NOT NULL);
"""


def write_chunks(db, fid, stream):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK_SIZE):
        db.execute("INSERT INTO attachment_chunks VALUES(?,?,?)", (fid, size // CHUNK_SIZE, chunk))
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()


def migrate(db, root, *, collect=True):
    # Keep IDs, message visibility and historical delivery receipts when importing the disk-backed format.
    if not db.in_transaction:
        db.execute("BEGIN")
    old = {r[1] for r in db.execute("PRAGMA table_info(attachments)")}
    if old and "project_id" not in old:
        db.execute("ALTER TABLE attachment_deliveries RENAME TO old_media_deliveries")
        db.execute("ALTER TABLE attachments RENAME TO old_media_files")
        db.execute("DROP INDEX IF EXISTS room_attachments")
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    if old and "project_id" not in old:
        db.execute("INSERT INTO attachments(id,project_id,room_id,name,mime,size,sha256,bound_event,published,stored) "
                   "SELECT a.id,r.project_id,a.room_id,a.name,a.mime,a.size,a.sha256,a.bound_event,0,0 "
                   "FROM old_media_files a JOIN rooms r ON r.id=a.room_id")
        db.execute("INSERT INTO attachment_events SELECT a.id,e.id FROM events e,json_each(e.attachments) j "
                   "JOIN attachments a ON a.id=json_extract(j.value,'$.id') AND a.room_id=e.room_id")
        db.execute("UPDATE attachments SET published=1 WHERE EXISTS (SELECT 1 FROM attachment_events f "
                   "JOIN events e ON e.id=f.event_id WHERE f.file_id=attachments.id AND e.visibility='public')")
        db.execute("INSERT INTO attachment_deliveries SELECT * FROM old_media_deliveries")
        db.execute("DROP TABLE old_media_deliveries")
        db.execute("DROP TABLE old_media_files")
    for row in db.execute("SELECT id,room_id,size,sha256 FROM attachments WHERE stored=0").fetchall():
        path = legacy_attachment(root, row["room_id"] or "", row["id"])
        if not path:
            continue
        try:
            with path.open("rb") as stream:
                size, digest = write_chunks(db, row["id"], stream)
        except OSError:
            db.execute("DELETE FROM attachment_chunks WHERE file_id=?", (row["id"],))
            continue
        if (size, digest) == (row["size"], row["sha256"]):
            db.execute("UPDATE attachments SET stored=1 WHERE id=?", (row["id"],))
        else:
            db.execute("DELETE FROM attachment_chunks WHERE file_id=?", (row["id"],))
    db.execute("INSERT OR IGNORE INTO file_library_owner VALUES(1,lower(hex(randomblob(32))))")
    library_storage.configure(db, root)
    if collect:
        library_storage.collect(db)
    return db.execute("SELECT token FROM file_library_owner WHERE id=1").fetchone()[0]


def project(db, project_id):
    row = db.execute("SELECT id,file_access FROM projects WHERE id=? AND library_deleting=0", (project_id,)).fetchone()
    if not row:
        raise ApiError(404, "项目不存在")
    return row


def access(db, project_id, update=None):
    mode = project(db, project_id)["file_access"]
    if update is not None:
        mode, seats = update.get("mode"), update.get("seats", [])
        if (set(update) - {"mode", "seats"} or mode not in ("all", "selected") or
                not isinstance(seats, list) or mode == "all" and seats):
            raise ApiError(400, "请选择全部席位，或提交指定群聊及席位列表")
        grants = set()
        for seat in seats:
            if (not isinstance(seat, dict) or set(seat) != {"chat_id", "participant_id"} or
                    not all(isinstance(v, str) for v in seat.values())):
                raise ApiError(400, "每项授权需要 chat_id 和 participant_id")
            key = seat["chat_id"], seat["participant_id"]
            if key in grants or not db.execute(
                    "SELECT 1 FROM chat_participants s JOIN rooms r ON r.id=s.room_id "
                    "WHERE s.room_id=? AND s.id=? AND s.removed=0 AND r.project_id=? AND r.library_deleting=0",
                    (*key, project_id)).fetchone():
                raise ApiError(400, "席位重复或不属于本项目的有效群聊")
            grants.add(key)
        db.execute("UPDATE projects SET file_access=? WHERE id=?", (mode, project_id))
        db.execute("DELETE FROM file_library_seats WHERE room_id IN (SELECT id FROM rooms WHERE project_id=?)",
                   (project_id,))
        db.executemany("INSERT INTO file_library_seats VALUES(?,?)", sorted(grants))
    seats = db.execute("SELECT g.room_id AS chat_id,g.participant_id FROM file_library_seats g "
                       "JOIN rooms r ON r.id=g.room_id JOIN chat_participants s ON s.room_id=g.room_id AND s.id=g.participant_id "
                       "WHERE r.project_id=? AND s.removed=0 ORDER BY g.room_id,g.participant_id", (project_id,))
    return dict(mode=mode, seats=[dict(s) for s in seats])


def permitted(db, run):
    return db.execute(
        "SELECT 1 FROM chat_participants s JOIN rooms r ON r.id=s.room_id JOIN projects p ON p.id=r.project_id "
        "WHERE r.id=? AND s.id=? AND s.removed=0 AND r.library_deleting=0 AND p.library_deleting=0 "
        "AND (p.file_access='all' OR EXISTS(SELECT 1 FROM file_library_seats g "
        "WHERE g.room_id=r.id AND g.participant_id=s.id))", (run["room_id"], run["participant_id"] or run["actor"])
    ).fetchone() is not None


def visible_files(db, room, run):
    if not permitted(db, run):
        raise ApiError(403, "本席位无资料库读取权限")
    seat = run["participant_id"] or run["actor"]
    # A turn can already be preparing the next prompt. Only persisted receipts extend its cutoff.
    where = ("project_id=? AND (published=1 OR EXISTS (SELECT 1 FROM attachment_events f JOIN events e ON e.id=f.event_id "
             "WHERE f.file_id=attachments.id AND e.room_id=? AND e.id>=? "
             "AND (e.id<=? OR (e.visibility='directed' AND EXISTS ("
             "SELECT 1 FROM attachment_deliveries d JOIN runs r ON r.id=d.run_id "
             "WHERE r.id=? AND r.room_id=e.room_id AND coalesce(r.participant_id,r.actor)=? AND r.status='running' "
             "AND d.attachment_id=f.file_id AND d.event_id=e.id AND d.status='referenced' "
             "AND e.id IN (SELECT value FROM json_each(r.supplement_ids))))) "
             "AND (e.visibility='directed' OR (e.visibility='private' AND ?)) "
             "AND EXISTS(SELECT 1 FROM json_each(e.targets) WHERE value=?)))")
    return where, (room["project_id"], room["id"], room["history_floor"] or 0, run["cutoff"],
                   run["id"], seat, run["visibility"] == "private", seat)


def visible_file(db, where, args, fid):
    row = db.execute(f"SELECT * FROM attachments WHERE {where} AND id=?", (*args, fid)).fetchone()
    if not row:
        raise ApiError(404, "没有可见的该项资料")
    return row


def authorization(service, run, fid):
    identity = f"{run['room_id']}/{run['id']}/{run['created_at']}/{fid}".encode("ascii")
    return "Bearer wb-file-" + hmac.digest(service.download_key, identity, "sha256").hex()


def run_download(service, run_id, fid, auth, query, span):
    with service.condition:
        db = service.db
        run = db.execute("SELECT * FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone()
        if not run or not auth or not auth.isascii() or not hmac.compare_digest(auth, authorization(service, run, fid)):
            raise ApiError(403, "下载凭据无效或本次运行已结束")
        room = service.find(db, run["room_id"])
        where, args = visible_files(db, room, run)
        return download(db, visible_file(db, where, args, fid), query, span)


def tool_receipt(service, db, room, run, command):
    """The caller supplies the actual run. None of the tool arguments identifies an actor or path."""
    try:
        where, args = visible_files(db, room, run)
        match command[2:-2].split():
            case ["LIST_LIBRARY", page]:
                return dict(ok=True, **catalog(db, where, args, page))
            case ["READ_LIBRARY", fid, start, count] if re.fullmatch("[a-f0-9]{32}", fid):
                row = visible_file(db, where, args, fid)
                start, count = number(start, "offset"), number(count, "length", 1, TOOL_CHUNK)
                raw = read_part(db, row, start, count)
                encoding, data = "base64", base64.b64encode(raw).decode("ascii")
                if row["mime"].startswith("text/") or row["mime"] in ("application/json", "application/xml"):
                    try:
                        data = raw.decode("utf-8")
                        encoding = "utf-8"
                    except UnicodeDecodeError:
                        pass  # A partial UTF-8 character must round-trip byte for byte.
                end = start + len(raw)
                return dict(ok=True, id=fid, name=row["name"], mime=row["mime"], size=row["size"], sha256=row["sha256"],
                            offset=start, length=len(raw), next_offset=end, eof=end == row["size"],
                            encoding=encoding, data=data)
            case ["DOWNLOAD_LIBRARY", fid] if re.fullmatch("[a-f0-9]{32}", fid):
                row = visible_file(db, where, args, fid)
                if not row["stored"]:
                    raise ApiError(410, "旧附件原件缺失或校验不符")
                if not service.download_port:
                    raise ApiError(409, "下载服务尚未监听，可使用 READ_LIBRARY 分段读取")
                return dict(ok=True, **{key: row[key] for key in META.split(",")}, max_chunk_bytes=CHUNK_SIZE,
                            url=f"http://127.0.0.1:{service.download_port}/api/file-downloads/{run['id']}/{fid}",
                            authorization=authorization(service, run, fid))
            case _:
                raise ApiError(400, "用 LIST_LIBRARY 页码、READ_LIBRARY 资料ID 字节偏移 字节数，或 DOWNLOAD_LIBRARY 资料ID")
    except ApiError as exc:
        return dict(ok=False, code=exc.code, error=str(exc))


def store(service, project_id, room_id, name, mime, stream, length, folder=""):
    if not isinstance(length, int) or not 0 <= length < 2**63:
        raise ApiError(400, "需要有效的文件字节数")
    name = Path(str(name).replace("\\", "/")).name
    if not name or len(name) > 255 or any(ord(c) < 32 for c in name):
        raise ApiError(400, "文件名无效")
    if not mime or mime == "application/octet-stream":
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    folder = library_storage.relative_folder(folder)
    with service.condition:
        if room_id:
            project_id = service.find(service.db, room_id)["project_id"]
        project(service.db, project_id)
        root = library_storage.active_root(service.db)
        if not root.is_dir():
            raise ApiError(503, "当前资料根文件夹暂不可用，请检查磁盘")
    # The slow HTTP reader must not hold the SQLite writer lock. Staging is discarded on failure.
    with tempfile.TemporaryFile() as staged:
        remaining = length
        while remaining:
            chunk = stream.read(min(remaining, CHUNK_SIZE))
            if not chunk:
                raise ApiError(400, "上传中断，文件未入库")
            staged.write(chunk)
            remaining -= len(chunk)
        staged.seek(0)
        fid = uuid.uuid4().hex
        # A crash between the two commits leaves a durable cleanup entry, never a visible partial upload.
        with service.condition:
            with service.tx() as db:
                project(db, project_id)
                if room_id:
                    service.find(db, room_id)
                library_storage.collect(db, root, project_id)
            with library_storage.archive(root, project_id, write=True, create=True) as archive:
                with service.tx() as db:
                    db.execute("INSERT INTO file_library_cleanup VALUES(?,?,?)", (str(root), project_id, fid))
                archive.execute("INSERT INTO files VALUES(?,?,?,?,?,'')", (fid, name, folder, mime, length))
                _, digest = write_chunks(archive, fid, staged)
                archive.execute("UPDATE files SET sha256=? WHERE id=?", (digest, fid))
            with service.tx() as db:
                db.execute("INSERT INTO attachments(id,project_id,room_id,name,mime,size,sha256,published,storage_root,folder) "
                           "VALUES(?,?,?,?,?,?,?,?,?,?)", (fid, project_id, room_id, name, mime, length, digest,
                                                          room_id is None, str(root), folder))
                db.execute("DELETE FROM file_library_cleanup WHERE file_id=?", (fid,))
    return dict(id=fid, name=name, mime=mime, size=length, sha256=digest)


def read_notice(result):
    if not result["ok"]:
        return "资料库：" + result["error"]
    if "files" in result:
        return f"查看资料目录 · 第 {result['page']} 页"
    if "url" in result:
        return f"取得资料 {result['id']} 的本轮分段下载凭据"
    return f"读取资料 {result['id']} · 偏移 {result['offset']} · {result['length']} 字节"


def receipt_text(result, recent_parts):
    # A stateless provider needs some preceding context. Only repeat ranges of the same, freshly authorized file.
    if recent_parts is not None:
        if "data" not in result:
            recent_parts.clear()
        else:
            prior = [part for fid, part in recent_parts if fid == result["id"] and part["offset"] != result["offset"]]
            recent_parts[:] = [(result["id"], part) for part in prior[-2:]]
            recent_parts.append((result["id"], {k: result[k] for k in ("offset", "length", "encoding", "data")}))
            if prior:
                result = dict(result, previous_parts=prior)
    return json.dumps(result, ensure_ascii=False)


def number(value, name, low=0, high=2**63-1):
    if not re.fullmatch(r"[0-9]{1,19}", str(value)) or not low <= int(value) <= high:
        raise ApiError(400, f"{name} 应在 {low} 到 {high} 之间")
    return int(value)


def catalog(db, where, args, page):
    page = number(page, "page", 1, 2**31-1)
    selected = db.execute(f"SELECT {META} FROM attachments WHERE {where} ORDER BY rowid "
                          "LIMIT ? OFFSET ?", (*args, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
    return dict(files=[dict(row) for row in selected[:PAGE_SIZE]], page=page,
                next_page=page + 1 if len(selected) > PAGE_SIZE else None)


def read_part(db, row, offset, limit):
    if not row["stored"]:
        raise ApiError(410, "旧附件原件缺失或校验不符")
    if offset > row["size"]:
        raise ApiError(416, "偏移超出文件末尾")
    end = min(offset + limit, row["size"])
    if row["storage_root"]:
        with library_storage.archive(row["storage_root"], row["project_id"]) as archive:
            info = archive.execute("SELECT size,sha256 FROM files WHERE id=?", (row["id"],)).fetchone()
            if info != (row["size"], row["sha256"]):
                raise ApiError(410, "原位置的资料缺失或版本不符")
            return chunk_bytes(archive, row["id"], offset, end)
    return chunk_bytes(db, row["id"], offset, end)


def chunk_bytes(db, fid, offset, end):
    if end == offset:
        return b""
    chunks = db.execute("SELECT data FROM attachment_chunks WHERE file_id=? AND part BETWEEN ? AND ? ORDER BY part",
                        (fid, offset // CHUNK_SIZE, (end - 1) // CHUNK_SIZE))
    data = b"".join(r[0] for r in chunks)[offset % CHUNK_SIZE:offset % CHUNK_SIZE + end - offset]
    if len(data) != end - offset:
        raise ApiError(410, "资料分段不完整")
    return data


def download(db, row, query, byte_range=None):
    size = row["size"]
    if byte_range:
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", byte_range)
        if not match or "offset" in query or "limit" in query:
            raise ApiError(416, "请指定单一字节范围")
        offset = number(match[1], "offset")
        if offset >= size:
            raise ApiError(416, "请求范围超出文件")
        limit = number(match[2], "end") - offset + 1 if match[2] else CHUNK_SIZE
        if not 1 <= limit <= CHUNK_SIZE:
            raise ApiError(416, f"单次下载最多 {CHUNK_SIZE} 字节")
    else:
        offset = number(query.get("offset", 0), "offset")
        limit = number(query.get("limit", CHUNK_SIZE), "limit", 1, CHUNK_SIZE)
    data = read_part(db, row, offset, limit)
    end = offset + len(data)
    headers = {"Accept-Ranges": "bytes", "ETag": '"' + row["sha256"] + '"',
               "X-Next-Offset": str(end), "X-EOF": "true" if end == size else "false",
               "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe="")}
    partial = bool(data) and (byte_range or offset or end < size)
    if partial:
        headers["Content-Range"] = f"bytes {offset}-{end - 1}/{size}"
    return (206 if partial else 200), data, "application/octet-stream", headers
