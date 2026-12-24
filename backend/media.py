"""Chat attachment references, explicit forwards and delivery receipts."""

import base64
import json
from collections import deque

from backend.paths import legacy_attachment
from backend.projects import file_library
from backend.workbench import ApiError


def read_event(db, rid, seq, participant):
    event = db.execute("SELECT * FROM events WHERE room_id=? AND id=?", (rid, seq)).fetchone()
    if not event or event["visibility"] == "private" and participant not in json.loads(event["targets"]):
        raise ApiError(404, "此频道没有这条消息")
    return event


def discard(service, db, rid, aid, *, deleting_room=False):
    row = db.execute("SELECT bound_event,published,stored FROM attachments WHERE room_id=? AND id=?", (rid, aid)).fetchone()
    if not row:
        return
    if row["bound_event"] and not deleting_room:
        raise ApiError(409, "已发送的资料随项目或群聊保留")
    if not deleting_room or not row["published"]:
        db.execute("DELETE FROM attachments WHERE room_id=? AND id=?", (rid, aid))
    elif not row["stored"]:
        return
    if legacy := legacy_attachment(service.root, rid, aid):
        legacy.unlink(missing_ok=True)


def content(service, rid, aid, params, byte_range=None):
    with service.condition:
        room = service.find(service.db, rid)
        row = service.db.execute("SELECT * FROM attachments WHERE project_id=? AND id=?", (room["project_id"], aid)).fetchone()
        if not row:
            raise ApiError(404, "附件不存在")
        if row["bound_event"] or row["published"]:
            event = read_event(service.db, rid, params.get("event_id"), params.get("participant"))
            if aid not in [m["id"] for m in json.loads(event["attachments"])]:
                raise ApiError(404, "该消息没有此附件")
        elif row["room_id"] != rid:
            raise ApiError(404, "附件不存在")
        return file_library.download(service.db, row, params, byte_range)


def bind(db, rid, seq, ids, forwarded=()):
    if not isinstance(ids, list) or len(ids) > 16 or any(not isinstance(a, str) for a in ids) or len(set(ids)) != len(ids):
        raise ApiError(400, "请选择至多 16 个不同的资料")
    entries = []
    for aid in ids:
        row = db.execute("SELECT a.* FROM attachments a JOIN rooms r ON r.project_id=a.project_id WHERE r.id=? AND a.id=?",
                         (rid, aid)).fetchone()
        if not row or (not row["published"] and (row["room_id"] != rid or row["bound_event"] and aid not in forwarded)):
            raise ApiError(400, "请选择本项目资料或本群草稿，私聊附件请从原消息转交")
        entries.append({k: row[k] for k in ("id", "name", "mime", "size", "sha256")})
        db.execute("INSERT INTO attachment_events VALUES(?,?)", (aid, seq))
        db.execute("UPDATE attachments SET bound_event=coalesce(bound_event,?), "
                   "published=max(published,(SELECT visibility='public' FROM events WHERE id=?)) WHERE id=?", (seq, seq, aid))
    db.execute("UPDATE events SET attachments=? WHERE id=?", (json.dumps(entries, ensure_ascii=False), seq))


def track_reference(db, run_id, aid, seq, allowed):
    db.execute("INSERT INTO attachment_deliveries(run_id,attachment_id,event_id,status) VALUES(?,?,?,?) "
               "ON CONFLICT(run_id,attachment_id) DO UPDATE SET status=excluded.status "
               "WHERE status IN ('pending','restricted') AND status!=excluded.status",
               (run_id, aid, seq, "pending" if allowed else "restricted"))


def plan(db, room, run, *, queued=False):
    """Follow this task's sources and explicit references with recipient visibility at each hop."""
    rid, pid = room["id"], run["participant_id"] or run["actor"]
    allowed = file_library.permitted(db, run)
    pending = deque([run["source_id"], *json.loads(run["supplement_ids"] or "[]")])
    if queued:
        pending.extend(json.loads(run["params"]).get("_carry_supplements", []))
    if run["role"] in ("backend", "frontend", "single", "worktree", "review", "direct_review"):
        pending.append(room["contract_id"])
    if run["round_id"]:
        board = db.execute("SELECT source_id FROM discussion_rounds WHERE id=?", (run["round_id"],)).fetchone()
        if board:
            pending.extend(row[0] for row in db.execute(
                "SELECT id FROM events WHERE room_id=? AND id BETWEEN ? AND ? AND visibility='public' AND attachments!='[]' "
                "AND kind IN ('user','note') ORDER BY id", (rid, board[0], run["cutoff"])))
            pending.append(board[0])
    seen, references = set(), {}
    explicit = {run["source_id"]}
    while pending:
        seq = pending.popleft()
        if not seq or seq in seen or seq < (room["history_floor"] or 0):
            continue
        e = db.execute("SELECT e.*,r.source_id AS parent,r.supplement_ids AS supplements FROM events e "
                       "LEFT JOIN runs r ON r.id=e.run_id WHERE e.room_id=? AND e.id=?", (rid, seq)).fetchone()
        # Implicit history and cached retry IDs never revive a discarded file.
        # A user can still explicitly quote or forward the old message.
        if e and e["superseded_by"] is not None and seq not in explicit:
            continue
        seen.add(seq)
        if not e or e["visibility"] != "public" and (pid not in json.loads(e["targets"]) or
                e["visibility"] == "private" and run["visibility"] != "private"):
            continue
        for entry in json.loads(e["attachments"] or "[]"):
            aid = entry["id"]
            if aid not in references:
                references[aid] = dict(entry, event_id=seq)
                track_reference(db, run["id"], aid, seq, allowed)
        refs = json.loads(e["refs"] or "[]")
        if seq == run["source_id"] or e["actor"] == "user":
            explicit.update(refs)
        pending.extend(refs)
        pending.extend(json.loads(e["supplements"] or "[]"))
        pending.append(e["parent"])
    return list(references.values()) if allowed else []


def plan_queued(db, rid, run_id):
    if db.execute("SELECT 1 FROM events WHERE room_id=? AND attachments!='[]' LIMIT 1", (rid,)).fetchone():
        plan(db, db.execute("SELECT * FROM rooms WHERE id=?", (rid,)).fetchone(),
             db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone(), queued=True)


def reference_text(entries):
    if not entries:
        return ""
    return ("\n本次引用的资料（event_id 对应消息号，编号不代表已读）。需要查看时单独回复 "
            "[[READ_LIBRARY 资料ID 0 3072]]，按 next_offset 续读至 eof。\n" + json.dumps(entries, ensure_ascii=False))


def reference_note(db, room, run):
    if not db.execute("SELECT 1 FROM events WHERE room_id=? AND attachments!='[]' LIMIT 1", (room["id"],)).fetchone():
        return ""
    entries = plan(db, room, run)
    run["_references"] = [e["id"] for e in entries]
    return reference_text(entries)


def receipts(db, rid, participant=None):
    return [dict(r) for r in db.execute(
        "SELECT d.run_id,d.attachment_id,d.event_id,coalesce(r.participant_id,r.actor) AS participant_id,r.error,"
        "CASE WHEN d.status='pending' AND r.status='needs_review' THEN 'unknown' WHEN d.status='pending' AND "
        "r.status NOT IN ('queued','running','stopping') THEN 'failed' ELSE d.status END AS status FROM attachment_deliveries d "
        "JOIN runs r ON r.id=d.run_id WHERE r.room_id=? AND " +
        ("r.visibility='private' AND r.participant_id=?" if participant else "r.visibility!='private'") +
        " ORDER BY d.run_id,d.rowid", (rid, participant) if participant else (rid,))]


def blocks(images, protocol):
    result = []
    for image in images:
        path = image["path"]
        if path.is_symlink() or not path.is_file():
            raise ValueError("附件原图已移除")
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        mime = image["mime"]
        url = "data:" + mime + ";base64," + data
        if protocol == "acp":
            result.append(dict(type="image", mimeType=mime, data=data))
        elif protocol == "anthropic":
            result.append(dict(type="image", source=dict(type="base64", media_type=mime, data=data)))
        elif protocol == "gemini_api":
            result.append(dict(inlineData=dict(mimeType=mime, data=data)))
        elif protocol == "chat":
            result.append(dict(type="image_url", image_url=dict(url=url)))
        elif protocol == "responses":
            result.append(dict(type="input_image", image_url=url))
        elif protocol == "codex":
            result.append(dict(type="image", url=url))
        elif protocol == "ollama":
            result.append(data)
        else:
            raise ValueError("当前接入无法接收图片")
    return result
