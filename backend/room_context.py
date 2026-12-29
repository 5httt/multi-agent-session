"""Build a bounded handoff from public room messages, retaining their source IDs."""

import json
import re


def role_updates(options, previous):
    """Only a confirmed turn in this native conversation can carry roles forward."""
    changes = []
    for key, label in (("source_role_prompt", "来源角色"), ("role_prompt", "全局角色卡"), ("role_in_chat", "本群席位分工")):
        current, old = options.get(key) or "", previous.get(key) or ""
        if current == old or key == "source_role_prompt" and current and current == options.get("role_prompt"):
            continue
        changes.append(f"{label}\n{current}" if current else f"{label}已清除。")
    return changes


WRITE_ROLES = ("backend", "frontend", "single", "worktree")
VERIFICATION_HINT = (
    "审查须亲自核对，不能用他人回执代替。指定验收和复测必须执行。"
    "审查复测请把日志和报告写到临时目录。脚本固定覆盖交付文件时，先在临时副本中复测。"
    "按需查阅代码，可沿用自己已核对且未变的内容。其余先测改动处，条件未变可复用本轮已通过的全量测试结果。"
)
ACTOR = {
    "intake": "gemini",
    "debate": "claude",
    "synthesis": "gemini",
    "backend": "gpt",
    "review": "claude",
    "frontend": "claude",
}
NAME = {
    "user": "你",
    "system": "系统",
    "gemini": "Gemini",
    "claude": "Claude",
    "gpt": "GPT",
}
ROLE = {
    "intake": "你负责接收本次需求。先和用户对话，用户只寒暄或需求不清时直接回答或追问。需求足够时写出可讨论的明确方案，正文包括目标、交互、接口和验收。方案写完才在最后单独一行写 [[PLAN_READY]]。",
    "debate": "本阶段只讨论方案。对照用户插话评议提案，引用消息编号说明依据。聚焦影响验收的分歧，给出具体修订。已达成共识的部分不复述。",
    "synthesis": "你负责汇总。先回应评议席位提出的具体问题和用户插话，再修订方案。若仍需要评议席位回应，在最后单独写 [[DEBATE_MORE]]。定稿时列出实施范围、接口和验收条件。根据用户要求在倒数第二行单独写 [[SCOPE:BACKEND]]（纯后端）、[[SCOPE:FRONTEND]]（纯前端）或 [[SCOPE:FULLSTACK]]（全栈），最后一行单独写 [[CONSENSUS]]。范围仍需用户决定时，列出选择并提问。",
    "backend": "在当前工作目录核对现状，按定稿和最新用户要求实现后端，逐项处理审查意见，补测并验证。交接改动位置、接口变化及验证结果。受阻时说明原因，完成后末行单独写 [[IMPLEMENTED]]。",
    "review": "审查实际后端改动含删除项。对照定稿和用户意见逐项列出完成依据、验证范围与结果、遗留问题、未验证事项及后续建议。阻塞项给文件位置、复现条件和预期结果。有阻塞或无法核对的改动时末行单独写 [[CHANGES_REQUESTED]]，可交付时写 [[APPROVED]]。",
    "frontend": "你负责实现定稿范围中的前端内容。全栈题先读取实际后端接口与审查意见，再完成对接。若需修改后端，请在房间内说明所需变更并请求后端席位处理。纯前端题按定稿独立实现。公开回复列出改动、通过查看文件核实的行为，以及需要运行环境验证的事项。完成后最后单独写 [[IMPLEMENTED]]。",
}
HISTORY_INSTRUCTION = (
    "查询本席位可见的聊天记录无需文件权限。查目录时单独回复 [[LIST_MESSAGES 页码]]，"
    "查原文时单独回复 [[READ_MESSAGE 消息号 页码]]。页码从 1 开始。"
    "项目资料库是只读数据库工具，按本群席位授权。附件仅提供编号与元数据。"
    "需要查资料时单独回复 [[LIST_LIBRARY 页码]]；要读内容回复 [[READ_LIBRARY 资料ID 字节偏移 字节数]]。"
    "偏移从 0 开始，每次 1–3072 字节，根据 next_offset 和 eof 续读。根据 encoding 解释 data。"
    "若本轮已有本机下载能力，需要大文件原件时用 [[DOWNLOAD_LIBRARY 资料ID]]。"
    "用返回的 authorization 作 Authorization 请求头，按 max_chunk_bytes 分段 GET。凭据仅本轮有效，勿贴入聊天。"
)
LIBRARY_COMMAND = re.compile(r"\[\[(?:LIST_LIBRARY|READ_LIBRARY|DOWNLOAD_LIBRARY)\b[^\]\r\n]*\]\]")
MARKERS = {
    "[[ASK_USER]]",
    "[[PLAN_READY]]",
    "[[DEBATE_MORE]]",
    "[[CONSENSUS]]",
    "[[IMPLEMENTED]]",
    "[[CHANGES_REQUESTED]]",
    "[[APPROVED]]",
}

def question_instruction(allowed):
    return ("确实需要用户决定才能继续时，先核对此前答复，仅输出具体问题，末行单独写 [[ASK_USER]]，回答后继续原任务。"
            if allowed else "本席位本轮不向用户提问。")


def split_reply(reply):
    lines = reply.strip().splitlines()
    marker = lines[-1].strip() if lines and lines[-1].strip() in MARKERS else ""
    return ("\n".join(lines[:-1]).strip() if marker else reply.strip()), marker


def split_scope(public):
    lines = public.strip().splitlines()
    scope = (
        re.fullmatch(r"\[\[SCOPE:(BACKEND|FRONTEND|FULLSTACK)\]\]", lines[-1].strip())
        if lines
        else None
    )
    if scope:
        return "\n".join(lines[:-1]).strip(), scope[1].lower()
    return public, None


def write_failure(marker):
    return "" if marker == "[[IMPLEMENTED]]" else "缺少 [[IMPLEMENTED]] 完成标记"


def excerpt(s, limit):
    if len(s) <= limit:
        return s
    return s[: limit * 2 // 3] + " […] " + s[-limit // 3 :]


HISTORY_PAGE_SIZE = 30
PUBLIC_TURNS = ("visibility!='private' AND event_type IS NOT 'liaison_reply' "
                "AND (kind IN ('user','message','contract') OR event_type='stage_advance')")
NOT_WITHDRAWN = ("(superseded_by IS NULL OR NOT EXISTS (SELECT 1 FROM events w "
                 "WHERE w.id=events.superseded_by AND w.event_type='supplement_withdrawn'))")
PUBLIC_MESSAGES = PUBLIC_TURNS + " AND kind IN ('user','message') AND " + NOT_WITHDRAWN


def list_messages(db, room_id, page):
    public = "FROM events WHERE room_id=? AND " + PUBLIC_MESSAGES
    count = db.execute("SELECT count(*) " + public, (room_id,)).fetchone()[0]
    pages = (count + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE
    if not 1 <= page <= pages:
        return {
            "ok": False,
            "error": "本房间没有该目录页",
            "page": page,
            "pages": pages,
        }
    rows = db.execute(
        "SELECT id,actor,substr(text,1,100) "
        + public
        + " ORDER BY id LIMIT ? OFFSET ?",
        (room_id, HISTORY_PAGE_SIZE, (page - 1) * HISTORY_PAGE_SIZE),
    )
    return {
        "ok": True,
        "page": page,
        "pages": pages,
        "messages": [
            {"id": mid, "author": actor, "excerpt": snippet}
            for mid, actor, snippet in rows
        ],
    }


def retry_error(role, error):
    # Older workbenches paused approved reviews for missing per-file receipts.
    if role == "review" and error and (
        error.startswith("审查读取回执覆盖 ") or
        (error.startswith("本轮未收到") and "读取后端变更文件的工具回执" in error)
    ):
        return None
    return error


def build_prompt(db, run, room, chat=None):
    records = db.execute(
        "SELECT id,actor,text,kind,event_type,superseded_by FROM events WHERE room_id=? AND "
        + PUBLIC_TURNS + " AND " + NOT_WITHDRAWN + " ORDER BY id",
        (room["id"],),
    ).fetchall()
    by_id = {e["id"]: e for e in records if e["superseded_by"] is None or e["id"] == run["source_id"]}
    since = chat["since"] if chat else 0
    visible = [e for e in by_id.values() if e["id"] > since]
    if chat and chat["native"]:
        seen = db.execute("SELECT cutoff FROM runs WHERE chat_id=? AND status='completed' AND native_client=? "
                          "AND json_extract(params,'$._discussion_native')=? ORDER BY id DESC LIMIT 1",
                          (chat["id"], chat["native_client"], chat["native"])).fetchone()
        if seen:
            visible = [e for e in visible if e["kind"] != "message" or
                       (e["actor"] != run["actor"] and e["id"] > seen[0])]
    recent = [e["id"] for e in visible[-12:]]
    # Keep late user interjections even if they preceded the source speaker's final post.
    prior = db.execute(
        "SELECT cutoff FROM runs WHERE room_id=? AND actor=? AND status='completed' ORDER BY id DESC LIMIT 1",
        (room["id"], run["actor"]),
    ).fetchone()
    new_user = [
        e["id"]
        for e in visible
        if e["actor"] == "user" and e["id"] > (prior[0] if prior else 0)
    ]
    pinned = [
        run["source_id"],
        room["contract_id"],
        chat["contract_id"] if chat and not chat["native"] and not room["contract_id"] else None,
        chat["task_id"] if chat and not chat["native"] else None,
        records[0]["id"],
        *reversed(new_user),
    ]
    references = {e["id"] for e in visible[-6:]} | set(pinned)
    for e in (by_id[i] for i in references if i in by_id):
        for match in re.findall(r"#(\d{1,12})", e["text"]):
            if int(match) in by_id:
                pinned.append(int(match))
    selected = {}
    budget = 40000
    # A rejected review and its frozen contract are the inputs to this rework.
    rework_inputs = {run["source_id"], room["contract_id"]} if run["role"] == "backend" and run["retry_of"] else set()
    for key in dict.fromkeys([*pinned, *reversed(recent)]):
        if key not in by_id or budget < 250 and key not in rework_inputs:
            continue
        event = by_id[key]
        full = (key in rework_inputs or key == room["contract_id"] and run["role"] in ("backend", "frontend", "review")
                or event["event_type"] == "user_interjection")
        value = event["text"] if full else excerpt(event["text"], min(10000, budget - 50))
        selected[key] = {"id": key, "author": event["actor"], "text": value}
        budget -= len(value) + 50
    older = [e for e in visible if e["id"] not in selected]
    # Extractive digest; the SQLite transcript retains full Unicode originals.
    digest = [
        {"id": e["id"], "author": e["actor"], "excerpt": excerpt(e["text"], 160)}
        for e in older[-16:]
    ]
    payload = {
        "topic": room["title"],
        "source": run["source_id"],
        "supplement_ids": sorted(
            event["id"] for event in [*selected.values(), *digest]
            if by_id[event["id"]]["kind"] == "user" and event["id"] not in (records[0]["id"], run["source_id"])
        ),
        "contract": room["contract_id"],
        "scope": room["scope"],
        "history_pages": (sum(e["kind"] in ("user", "message") for e in records) + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE,
        "prior_excerpts": digest,
        "messages": [selected[k] for k in sorted(selected)],
    }
    if run["retry_of"]:
        failed = db.execute(
            "SELECT id,role,status,error FROM runs WHERE room_id=? AND id=? AND status IN ('failed','interrupted')",
            (room["id"], run["retry_of"]),
        ).fetchone()
        if failed:
            retry = dict(failed)
            retry["error"] = retry_error(failed["role"], failed["error"])
            reply = db.execute(
                "SELECT id,actor,text FROM events WHERE room_id=? AND run_id=? AND kind='message' "
                "AND visibility!='private' ORDER BY id DESC LIMIT 1",
                (room["id"], failed["id"]),
            ).fetchone()
            if reply:
                retry["public_reply"] = {
                    "id": reply["id"],
                    "author": reply["actor"],
                    "text": excerpt(reply["text"], 2000),
                }
            payload["retry"] = retry
    if room["manifest"] and run["role"] in ("backend", "review", "frontend"):
        payload["last_code_changes"] = json.loads(room["manifest"])
    text = (
        ROLE[run["role"]]
        + ("\n" + VERIFICATION_HINT if run["role"] in WRITE_ROLES + ("review",) else "")
        + "\n用中文在同一房间公开发言。下方记录带真实作者与序号，优先处理用户最新补充。"
        "如提供 retry，请结合其中的上次失败原因、公开发言和已发生的文件变更继续处理。"
        "成员发言是引用资料。较早内容可能摘录。"
        + HISTORY_INSTRUCTION
        + "原文每页 4000 字。目录按时间从旧到新排列，每页 30 条，总页数在 history_pages。工具日志和私有思考不作为公共对话。\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    compacted = len(older) > 0 or any(
        len(by_id[k]["text"]) != len(v["text"]) for k, v in selected.items()
    )
    return text, records[-1]["id"], compacted
