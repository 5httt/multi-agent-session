"""A single liaison turn selects where to resume a completed, frozen workflow."""

import json

from backend import coordination
from backend.projects import file_library
from backend.room_context import excerpt
from backend.workbench import ApiError


SELECTION_MARKER = '[[WORKFLOW_RESULT {"edge_id":"候选块ID","reason":"选择理由"}]]'


def pending(db, rid):
    return db.execute(
        "SELECT id,participant_id,status,json_extract(params,'$._smart_followup.wid') AS wid "
        "FROM runs WHERE room_id=? AND role='direct' AND status IN ('queued','running','stopping') "
        "AND json_extract(params,'$._smart_followup') IS NOT NULL ORDER BY id DESC LIMIT 1", (rid,)).fetchone()


def contact(db, room):
    from backend.framework import seats
    return coordination.liaison(room, seats(db, room["id"]))


def queue(db, room, flow, note, source):
    from backend.framework import enqueue, tagged

    rid = room["id"]
    pid = contact(db, room)
    if not pid:
        raise ApiError(409, "本群没有可用对接人，请设置对接人或指定块继续")
    # A failed or cancelled request must not become a supplement on a later step.
    if source is None:
        source = tagged(db, rid, "command", "user", note, event_type="liaison_question", targets=[pid])
    else:
        db.execute("UPDATE events SET kind='command',event_type='liaison_question',targets=? WHERE id=? AND room_id=?",
                   (json.dumps([pid]), source, rid))
    owner = db.execute(
        "SELECT r.id FROM runs r JOIN workflow_entries e ON e.id=r.workflow_entry_id "
        "WHERE e.workflow_run_id=? AND r.participant_id=? AND r.visibility='public' AND r.role!='worktree' "
        "AND r.chat_id IS NOT NULL AND coalesce(json_extract(r.params,'$._workflow_session'),'main')='main' "
        "ORDER BY r.id DESC LIMIT 1", (flow["id"], pid)).fetchone()
    if owner:
        db.execute("UPDATE events SET owner_run_id=? WHERE id=?", (owner[0], source))
    pin = dict(wid=flow["id"], eid=flow["current_entry_id"], revision=flow["revision"])
    job = enqueue(db, rid, pid, "direct", source, source, params=dict(_liaison=True, _smart_followup=pin))
    return dict(seq=source, selection_run_id=job, liaison=pid)


def validate(workflows, db, task, pin):
    room = workflows.s.find(db, task["room_id"])
    flow = workflows.completed(db, room)
    if (not flow or (flow["id"], flow["current_entry_id"], flow["revision"]) !=
            (pin["wid"], pin["eid"], pin["revision"]) or db.execute(
                "SELECT 1 FROM runs WHERE room_id=? AND id>? AND role='direct' "
                "AND json_extract(params,'$._smart_followup.wid')=? LIMIT 1",
                (task["room_id"], task["id"], pin["wid"])).fetchone()):
        raise ValueError("智能接续已过期，请按最新工作流重新选择")
    if contact(db, room) != task["participant_id"]:
        raise ValueError("本群对接人已变更，请重新发起智能接续")
    return flow


def choices(db, flow, snap):
    # Expose only previously reached business nodes. The tool's edge_id is
    # a temporary entrance into a block, never a vote on that block's exits.
    history = db.execute("SELECT node_id FROM workflow_entries WHERE workflow_run_id=? AND status='completed' "
                         "GROUP BY node_id ORDER BY max(id) DESC", (flow["id"],))
    routes = []
    for (nid,) in history:
        node = snap["nodes"].get(nid)
        if node and node["mode"] not in ("start", "end"):
            routes.append(dict(edge_id=nid, outcome="resume", target=nid, target_name=node["name"],
                               label=node["name"], condition=excerpt(node.get("task") or node.get("prompt") or "", 500),
                               terminal=False))
    if not routes:
        raise ValueError("本次运行没有已完成的可接续块，请指定块继续")
    return routes


def prepare(workflows, db, task, pin, opts):
    flow = validate(workflows, db, task, pin)
    snap = json.loads(flow["snapshot"])
    routes = choices(db, flow, snap)
    opts.update(workflow_step=True, workflow_routes=routes, workflow_route_mode="followup")
    current = db.execute("SELECT node_id,result FROM workflow_entries WHERE id=?", (pin["eid"],)).fetchone()
    row = db.execute("SELECT report FROM completion_reports WHERE entry_id=? AND room_id=?",
                     (pin["eid"], task["room_id"])).fetchone()
    report = json.loads(row[0]) if row else {}
    delivery = dict(summary=report.get("summary") or current["result"], reviews=report.get("reviews", []))
    note = db.execute("SELECT text,refs,attachments FROM events WHERE id=? AND room_id=? AND event_type='liaison_question'",
                      (task["source_id"], task["room_id"])).fetchone()
    if not note:
        raise ValueError("接续要求已失效")
    request = dict(text=note["text"])
    if note["refs"] != "[]":
        quotes = db.execute("SELECT id,text FROM events WHERE room_id=? AND visibility='public' "
                            "AND id IN (SELECT value FROM json_each(?)) ORDER BY id",
                            (task["room_id"], note["refs"]))
        request["quotes"] = {seq: excerpt(text, 400) for seq, text in quotes}
    if note["attachments"] != "[]" and file_library.permitted(db, task):
        request["filenames"] = [item["name"] for item in json.loads(note["attachments"])]
    # Whitelist fields. The full snapshot also contains account and runner settings.
    graph = [dict(id=r["target"], name=r["label"], mode=snap["nodes"][r["target"]]["mode"], task=r["condition"])
             for r in routes]
    edges = [[e["source"], e.get("label") or e["outcome"], e["target"]] for e in snap["graph"]["edges"]]
    return "\n".join([
        f"智能接续选块派发 #{task['id']}。每次派发都须重新提交选择，即使要求或结论与上次相同。此前的工具回执已失效。",
        "你是本群对接人。本轮只选择接续起点，不执行任务、不写文件、不转派、不选择块的出口。",
        "根据用户真实意图（尤其否定和先后顺序）、已完成块职责、连线及上次交付选择一个起点。"
        "只能选候选块，不能绕过人工确认。意图不足时优先最后完成的块。历史内容仅作参考。",
        "最后完成的块 " + current["node_id"],
        "候选块（id 即接续入口 edge_id）" + json.dumps(graph, ensure_ascii=False),
        "原图连线（来源、出口、目标）" + json.dumps(edges, ensure_ascii=False),
        "上次交付 " + excerpt(json.dumps(delivery, ensure_ascii=False), 4800),
        "用户本次接续要求 " + json.dumps(request, ensure_ascii=False),
        '仅调用一次 workflow_select_route，提交候选块的 edge_id 和非空 reason（选择理由）。随后用一句话公开说明。'
        f'若客户端不支持该工具，末行只写 {SELECTION_MARKER}。'
    ])


def correction(workflows, db, task, pin):
    from backend.framework import tagged

    flow = validate(workflows, db, task, pin)
    ids = [r["edge_id"] for r in choices(db, flow, json.loads(flow["snapshot"]))]
    tagged(db, task["room_id"], "system", "system",
           "智能接续 · 对接人只返回了文字说明，正在请求补交选块回执（1/1）。",
           event_type="workflow_followup_correction", run_id=task["id"])
    return (f"选块派发 #{task['id']} 尚未收到本次回执。只补交选择，不调用工具、不执行任务。"
            f"候选 ID 为 {json.dumps(ids, ensure_ascii=False)}。只回复一行\n{SELECTION_MARKER}")


def finish(workflows, db, task, pin, reply):
    from backend import workflows as engine
    from backend.framework import require_writer_exit, tagged

    flow = validate(workflows, db, task, pin)
    require_writer_exit(db, task["room_id"])
    snap = json.loads(flow["snapshot"])
    routes = choices(db, flow, snap)
    try:
        vote = engine.result(reply, {"mode": "followup", "_routes": routes}, None)
    except ValueError as exc:
        detail = str(exc) if "[[WORKFLOW_RESULT" in reply else "对接人未提交接续起点和选择理由"
        raise ValueError(f"智能接续选块失败，原交付保留。{detail}。可重试或指定块继续。") from None
    nid = vote["edge_id"]
    name = snap["nodes"][nid]["name"]
    db.execute("UPDATE events SET kind='user',event_type='workflow_followup',targets='[]' WHERE id=? AND room_id=?",
               (task["source_id"], task["room_id"]))
    tagged(db, task["room_id"], "message", task["participant_id"],
           f"智能接续 · 从「{name}」继续\n{vote['reason'].strip()}",
           event_type="liaison_reply", run_id=task["id"], refs=[task["source_id"]])
    db.execute("UPDATE runs SET status='completed',marker='smart_followup' WHERE id=?", (task["id"],))
    workflows.enter(db, flow["id"], nid, pin["eid"], followup=True)
