"""Project-local index of native CLI chats. Transcripts stay with each CLI."""

import re

ACTORS = ("gemini", "claude", "gpt")
SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
 id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id), actor TEXT NOT NULL,
 name TEXT NOT NULL, native TEXT, active INTEGER NOT NULL, since INTEGER NOT NULL DEFAULT 0,
 contract_id INTEGER, task_id INTEGER, legacy_dir TEXT, UNIQUE(room_id,actor,name));
CREATE UNIQUE INDEX IF NOT EXISTS selected_chat ON chats(room_id,actor) WHERE active=1;
"""


def initial(db, rid, actors=ACTORS):
    db.executemany(
        "INSERT INTO chats(room_id,actor,name,active) VALUES(?,?,'初始',1)",
        [(rid, a) for a in actors],
    )


def binding(row, account=False):
    row = dict(row)
    if row["actor"] == "gemini" and account:
        row.update(native=row["account_native"], native_client="antigravity", legacy_dir=None)
    else:
        row["native_client"] = row["actor"]
    row.pop("account_native", None)
    return row


def rows(db, rid, account=False):
    return [
        binding(r, account)
        for r in db.execute("SELECT * FROM chats WHERE room_id=? AND actor NOT LIKE 'private:%' ORDER BY id", (rid,))
    ]


def switch(db, room, actors, name, create, cutoff):
    rid = room["id"]
    task = db.execute(
        "SELECT max(id) FROM events WHERE room_id=? AND kind='user' AND id<=?",
        (rid, cutoff),
    ).fetchone()[0]
    targets = []
    for actor in actors:
        row = db.execute(
            "SELECT id FROM chats WHERE room_id=? AND actor=? AND name=?",
            (rid, actor, name),
        ).fetchone()
        if create and row:
            raise ValueError(f"{actor} 已有聊天「{name}」，可用切换聊天。")
        if not create and not row:
            raise ValueError(f"{actor} 在本项目没有聊天「{name}」。")
        targets.append((actor, row[0] if row else None))
    for actor, target in targets:
        db.execute(
            "UPDATE chats SET active=0 WHERE room_id=? AND actor=? AND active=1",
            (rid, actor),
        )
        if create:
            db.execute(
                "INSERT INTO chats(room_id,actor,name,active,since,contract_id,task_id) VALUES(?,?,?,1,?,?,?)",
                (rid, actor, name, cutoff, room["contract_id"], task),
            )
        else:
            db.execute("UPDATE chats SET active=1 WHERE id=?", (target,))
    if any(not actor.startswith("private:") for actor in actors):
        db.execute("UPDATE rooms SET native_index_title=NULL WHERE id=?", (rid,))


def command(text):
    verb, *args = text.split(maxsplit=2)
    if verb not in ("聊天列表", "新聊天", "切换聊天"):
        return None
    if verb == "聊天列表" and not args:
        return verb, (), ""
    if verb != "聊天列表" and len(args) == 2:
        actor, name = args[0].lower(), args[1].strip()
        actors = (
            ACTORS if actor == "全部" else (("gpt" if actor == "codex" else actor),)
        )
        if all(a in ACTORS for a in actors) and re.fullmatch(
            r"[^\x00-\x1f\x7f]{1,60}", name
        ):
            return verb, actors, name
    raise ValueError(
        "用法：聊天列表 / 新聊天 Claude|Gemini|GPT|全部 名称 / 切换聊天 Claude|Gemini|GPT|全部 名称"
    )
