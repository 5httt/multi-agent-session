"""Native client modes selected per project agent or per chat seat."""

import json

from backend.agents import antigravity, opencode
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
LABELS = {"codex": "Codex", "claude": "Claude Code", "gemini": "Gemini CLI", "antigravity": "Antigravity",
          "pi": "Pi", "opencode": "OpenCode", "aider": "Aider", "qwen": "Qwen Code"}
TERMINALS = ("pi", "opencode", "qwen", "aider")
TOGGLE = {"off": "关闭", "default": "按客户端设置"}
PI_TOOLS = {
    "no-tools": ("纯对话 · 关闭工具", ""),
    "read-only": ("只读 · 读取和搜索", "read,grep,find,ls"),
    "edit": ("可编辑 · 关闭终端", "read,grep,find,ls,edit,write"),
    "edit-shell": ("可编辑并执行终端命令", "read,grep,find,ls,edit,write,bash,powershell"),
}
MODES.update({
    "pi": {key: value[0] for key, value in PI_TOOLS.items()},
    "opencode": opencode.MODES,
    "qwen": {"plan": "计划 · 仅分析", "default": "常规确认", "auto-edit": "自动接受编辑",
             "auto": "由客户端评估操作风险"},
    "aider": {"ask": "问答 · 不编辑", "code": "编码 · 写入步骤或已授权的对接人可编辑"},
})


def terminal_options(client):
    if client in ("codex", "claude"):
        hint = ("Fast 可能消耗更多额度或产生额外费用，实际速度取决于账号和模型支持。"
                "未确认模型支持时按标准速度运行。推理档位不变。" if client == "codex" else
                "开启 Fast 可能切换模型并产生额外费用，实际是否生效取决于 Claude Code 版本、账号和模型支持。")
        return dict(controls=[dict(key="service_tier", label="Fast 模式",
                                   choices={"fast": "Fast · 快速", "standard": "标准 · 关闭 Fast"}, hint=hint)])
    if client == "pi":
        return dict(mode_label="工具权限", mode_hint="指定工具范围时关闭自动加载的扩展和 MCP。只读仍可读取项目外文件。",
                    controls=[
                        dict(key="trust", label="项目文件信任", choices={"ignore": "忽略项目配置", "trust": "信任项目配置"},
                             hint="对应 --no-approve / --approve。只影响本次 Pi 进程，信任前请核对项目来源。"),
                        dict(key="skills", label="Pi 技能发现", choices=TOGGLE, hint="关闭后传入 --no-skills。"),
                        dict(key="context_files", label="Pi 自动读取项目公约", choices=TOGGLE,
                             hint="--no-context-files 只影响 Pi 自行加载的文件，工作台附带的公约仍按原设置发送。"),
                    ])
    if client == "opencode":
        return dict(mode_label="工具权限", mode_hint="仅调节原生编辑与终端工具。扩展与 MCP 遵循各自配置。单独指定权限时默认使用 Build。",
                    controls=[dict(key="agent", label="运行角色", choices=opencode.AGENTS,
                                   hint="对应 --agent。Plan 禁用编辑工具，需要修改文件时使用 Build。")])
    if client == "qwen":
        return dict(mode_label="工具审批模式", mode_hint="对应 --approval-mode。非交互执行时，需要确认的操作可能被客户端拒绝。", controls=[])
    if client == "aider":
        return dict(mode_label="对话模式", mode_hint="对应 --chat-mode。讨论和审查使用问答模式，始终关闭自动提交。",
                    controls=[dict(key="lint", label="自动代码检查", choices=TOGGLE, hint="关闭后传入 --no-auto-lint。"),
                              dict(key="shell_suggestions", label="终端命令建议", choices=TOGGLE,
                                   hint="关闭后传入 --no-suggest-shell-commands。")])
    return {}


def client_id(src):
    if src["kind"] == "custom_cli" and src.get("adapter") in TERMINALS:
        return src["adapter"]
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
    values = {**project, **seat}
    if src.get("borrow_runner"):
        values.pop("service_tier", None)
    return values


def settings(db, room, pid, src, patch=None):
    client, aid = client_id(src), src["agent_id"]
    modes = MODES.get(client, {})
    if src["kind"] == "acp":
        row = db.execute("SELECT modes FROM acp_mode_catalog WHERE agent_id=?", (aid,)).fetchone()
        modes = json.loads(row[0]) if row else {}
    approvals = APPROVALS if client == "codex" else {}
    reviewers = REVIEWERS if client == "codex" else {}
    terminal = terminal_options(client) if not src.get("borrow_runner") else {}
    options = dict(mode=modes, approval=approvals, reviewer=reviewers)
    options.update({control["key"]: control["choices"] for control in terminal.get("controls", ())})
    project, seat = layers(db, room, pid, src, client)
    if patch is not None:
        fields(patch, ("client", "agent_id", "scope", *options))
        if not client or client != patch.get("client") or patch.get("agent_id", aid) != aid:
            raise ApiError(409, "原生客户端已变化或不支持调节权限，请刷新席位")
        scope = patch.get("scope")
        if scope not in ("project", "seat") or not (patch.keys() & options.keys()):
            raise ApiError(400, "请选择修改范围和原生权限选项")
        override = project if scope == "project" else seat
        for key, choices in options.items():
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
    if src.get("borrow_runner"):
        for layer in (project, seat):
            layer.pop("service_tier", None)
    return dict(client=client, agent_id=aid, label=LABELS.get(client, aid), modes=modes, approvals=approvals, reviewers=reviewers,
                project=project, seat=seat, effective={**project, **seat}, **terminal)
