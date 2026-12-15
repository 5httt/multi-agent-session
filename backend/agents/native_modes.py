"""Native client modes selected per project agent or per chat seat."""

import json

from backend.agents import antigravity
from backend.workbench import ApiError, fields


MODES = {
    "codex": {"read-only": "只读", "workspace-write": "工作区可写", "danger-full-access": "完全访问"},
    "claude": {"default": "常规确认", "acceptEdits": "自动接受编辑", "plan": "计划",
               "auto": "自动（依客户端和账号支持）", "dontAsk": "自动拒绝需要确认的操作", "bypassPermissions": "跳过权限确认"},
    "gemini": {"default": "常规确认", "auto_edit": "自动接受编辑", "plan": "计划", "yolo": "自动批准全部操作"},
    "antigravity": {**{key: label for key, (label, _) in antigravity.PERMISSION_PRESETS.items()},
                    **antigravity.EXECUTION_MODES},
}
APPROVALS = {"untrusted": "仅信任已知命令", "on-request": "按需询问", "never": "不申请提升权限"}
REVIEWERS = {"user": "由我审批", "auto_review": "由 Codex 自动审查"}
LABELS = {"codex": "Codex", "claude": "Claude Code", "gemini": "Gemini CLI", "antigravity": "Antigravity"}


def client_id(src):
    if src["kind"] == "acp":
        return "acp:" + src["agent_id"]
    if src["kind"] not in ("cli", "local_profile") and not src.get("borrow_runner"):
        return None
    if src.get("connection") == "account" and src["runner"] == "gemini":
        return "antigravity"
    return "codex" if src["runner"] == "gpt" else src["runner"]


def layers(db, room, pid, src, client):
    project = db.execute("SELECT options FROM project_native_permissions WHERE project_id=? AND agent_id=? AND client=?",
                         (room["project_id"], src["agent_id"], client)).fetchone()
    seat = db.execute("SELECT options FROM seat_native_permissions WHERE room_id=? AND seat_id=? AND client=?",
                      (room["id"], pid, client)).fetchone()
    return [json.loads(row[0]) if row else {} for row in (project, seat)]


def effective(db, room, pid, src):
    client = client_id(src)
    if not client:
        return {}
    project, seat = layers(db, room, pid, src, client)
    return {**project, **seat}


def settings(db, room, pid, src, patch=None):
    client, aid = client_id(src), src["agent_id"]
    modes = MODES.get(client, {})
    if src["kind"] == "acp":
        row = db.execute("SELECT modes FROM acp_mode_catalog WHERE agent_id=?", (aid,)).fetchone()
        modes = json.loads(row[0]) if row else {}
    approvals = APPROVALS if client == "codex" else {}
    reviewers = REVIEWERS if client == "codex" else {}
    project, seat = layers(db, room, pid, src, client)
    if patch is not None:
        fields(patch, ("client", "agent_id", "scope", "mode", "approval", "reviewer"))
        if not client or client != patch.get("client") or patch.get("agent_id", aid) != aid:
            raise ApiError(409, "原生客户端已变化或不支持调节权限，请刷新席位")
        scope = patch.get("scope")
        if scope not in ("project", "seat") or not (patch.keys() & {"mode", "approval", "reviewer"}):
            raise ApiError(400, "请选择修改范围和原生权限选项")
        override = project if scope == "project" else seat
        for key, choices in (("mode", modes), ("approval", approvals), ("reviewer", reviewers)):
            if key not in patch:
                continue
            value = patch[key]
            if (key != "mode" and not choices) or (value is not None and (not isinstance(value, str) or value not in choices)):
                raise ApiError(400, "该客户端没有提供所选权限模式")
            if value is None:
                override.pop(key, None)
            else:
                override[key] = value
        if scope == "project":
            db.execute("INSERT OR REPLACE INTO project_native_permissions VALUES(?,?,?,?)",
                       (room["project_id"], aid, client, json.dumps(override)))
        else:
            db.execute("INSERT OR REPLACE INTO seat_native_permissions VALUES(?,?,?,?)",
                       (room["id"], pid, client, json.dumps(override)))
    return dict(client=client, agent_id=aid, label=LABELS.get(client, aid), modes=modes, approvals=approvals, reviewers=reviewers,
                project=project, seat=seat, effective={**project, **seat})
