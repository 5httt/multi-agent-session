"""Reusable workflow graphs and validated step defaults, separate from run snapshots."""

import copy
import json
import math
import re
import uuid
from pathlib import PurePosixPath, PureWindowsPath

from backend.workbench import ApiError, fields


SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_templates(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
 scope TEXT NOT NULL DEFAULT 'global', project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
 builtin INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1, graph TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 CHECK((scope='global' AND project_id IS NULL) OR (scope='project' AND project_id IS NOT NULL)));
"""
OUTPUT_LABELS = dict(next="下一步", completed="完成后", consensus="达成共识", round_limit="达到讨论轮数",
                     approved="通过", rejected="否决", changes_requested="打回修改")


def migrate(db):
    db.executescript(SCHEMA)
    if "updated_at" not in {row[1] for row in db.execute("PRAGMA table_info(workflow_modules)")}:
        db.execute("ALTER TABLE workflow_modules ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE workflow_modules SET updated_at=CURRENT_TIMESTAMP WHERE updated_at=''")


def text(value, name, maximum, *, required=False):
    if (not isinstance(value, str) or len(value) > maximum or "\x00" in value
            or required and (not value.strip() or re.search(r"[\x00-\x1f\x7f]", value))):
        raise ApiError(400, f"{name}必须为{'非空' if required else ''}文本，最多 {maximum} 字符")
    return value.strip() if required else value


def revision(value):
    if type(value) is not int or value < 0:
        raise ApiError(400, "revision 必须是非负整数")
    return value


def check_policy_fields(policy):
    from backend.workflows import identifier
    if not isinstance(policy, dict) or set(policy) - {"read", "write", "terminal"}:
        raise ApiError(400, "权限仅接受 read、write、terminal")
    for key in ("read", "write"):
        paths = policy.get(key, [])
        if not isinstance(paths, list) or len(paths) > 100:
            raise ApiError(400, "权限目录必须为列表，最多 100 项")
        for path in paths:
            if not isinstance(path, str) or not path or any(c in path for c in ("\x00", "*", "?")):
                raise ApiError(400, "权限目录必须为明确的项目相对路径或别名")
            if path.startswith("@"):
                if not identifier(path[1:]):
                    raise ApiError(400, "目录别名无效")
                continue
            win, posix = PureWindowsPath(path), PurePosixPath(path)
            if win.drive or win.root or posix.is_absolute() or ".." in win.parts or ".." in posix.parts:
                raise ApiError(400, "权限目录必须位于项目内")
            if any(":" in part or part.endswith((" ", ".")) for part in win.parts if part != "."):
                raise ApiError(400, "权限目录不能使用路径别名或数据流")
    if type(policy.get("terminal", False)) is not bool:
        raise ApiError(400, "terminal 必须是布尔值")


def check_seat_override(override):
    if not isinstance(override, dict) or set(override) - {"task", "permissions", "role_card"}:
        raise ApiError(400, "席位覆盖仅接受 task、permissions 和 role_card")
    if "role_card" in override:
        text(override["role_card"], "阶段角色卡", 16000)
    if "task" in override:
        text(override["task"], "席位任务", 32000)
    if "permissions" in override:
        check_policy_fields(override["permissions"])


def module_body(raw):
    from backend.workflows import identifier, packed
    from backend.workflow_routes import validate_policy
    if not isinstance(raw, dict):
        raise ApiError(400, "module 必须是对象")
    body = copy.deepcopy(raw)
    # Catalog presentation metadata may be echoed by an older editor, never persisted as authority.
    for key in ("builtin", "customized", "updated_at"):
        body.pop(key, None)
    fields(body, ("name", "mode", "agents", "prompt", "task", "default_task", "outputs", "output_labels",
                  "output_conditions", "route_policy", "route_agent",
                  "pause_outputs", "max_rounds", "permissions", "parameters", "exclude_previous_writer", "agent_overrides"))
    body["name"] = text(body.get("name"), "步骤名称", 60, required=True)
    mode = body.setdefault("mode", "single")
    if mode not in ("single", "worktree", "round_robin", "review_panel", "human"):
        raise ApiError(400, "执行模式无效")
    defaults = dict(single=["completed"], worktree=["completed"], round_robin=["consensus"],
                    review_panel=["approved", "changes_requested"], human=["approved", "rejected"])
    for key, default in (("agents", []), ("outputs", defaults[mode]), ("pause_outputs", [])):
        values = body.setdefault(key, default)
        if (not isinstance(values, list) or len(values) > 200
                or any(not identifier(item) for item in values) or len(values) != len(set(values))):
            raise ApiError(400, key + "必须是不重复的有效标识列表")
    if mode == "round_robin" and "round_limit" not in body["outputs"] and (
            body.get("max_rounds") is not None or "round_limit" in body["pause_outputs"]):
        body["outputs"].append("round_limit")
    if not body["outputs"] or set(body["pause_outputs"]) - set(body["outputs"]):
        raise ApiError(400, "必须声明结果出口，暂停出口必须属于结果出口")
    if mode in ("round_robin", "review_panel", "worktree") and not set(defaults[mode]).issubset(body["outputs"]):
        raise ApiError(400, "结果出口与执行模式不匹配")
    try:
        validate_policy(body)
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None
    if mode == "human" and body["agents"] or mode == "single" and len(body["agents"]) > 1:
        raise ApiError(400, "人工节点不能绑定 Agent，single 节点最多一位主执行者")
    limit = body.get("max_rounds")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
        raise ApiError(400, "max_rounds 必须为 1 到 100 的整数，或用 null 表示不限轮次")
    if mode == "round_robin":
        body["max_rounds"] = limit
    if "task" in body:
        text(body["task"], "task", 32000)
    task = body.pop("task", None)
    if task is not None and "default_task" in body and task != body["default_task"]:
        raise ApiError(400, "task 与 default_task 不一致")
    body["default_task"] = text(body.get("default_task", task if task is not None else ""), "default_task", 32000)
    body["prompt"] = text(body.get("prompt", ""), "prompt", 32000)
    labels = body.setdefault("output_labels", {})
    if not isinstance(labels, dict) or set(labels) - set(body["outputs"]):
        raise ApiError(400, "output_labels 只能为已声明的出口命名")
    for key, value in labels.items():
        text(value, "出口名称", 40, required=True)
    body["output_labels"] = {out: labels.get(out, OUTPUT_LABELS.get(out, out)) for out in body["outputs"]}
    policy = body.setdefault("permissions", dict(read=[] if mode == "human" else ["."], write=[], terminal=False))
    check_policy_fields(policy)
    body["permissions"] = {"read": [], "write": [], "terminal": False} | policy
    overrides = body.get("agent_overrides", {})
    if not isinstance(overrides, dict) or set(overrides) - set(body["agents"]):
        raise ApiError(400, "agent_overrides 只能按已绑定的席位设置")
    for override in overrides.values():
        check_seat_override(override)
    if "exclude_previous_writer" in body and type(body["exclude_previous_writer"]) is not bool:
        raise ApiError(400, "exclude_previous_writer 必须是布尔值")
    params = body.setdefault("parameters", {})
    if not isinstance(params, dict) or set(params) - {"model", "effort", "temperature", "max_tokens"}:
        raise ApiError(400, "parameters 包含无效参数")
    for key in ("model", "effort"):
        if key in params:
            text(params[key], key, 200, required=True)
    if "temperature" in params and (type(params["temperature"]) not in (int, float)
            or not 0 <= params["temperature"] <= 2 or not math.isfinite(params["temperature"])):
        raise ApiError(400, "temperature 必须为 0 到 2 的有限数值")
    if "max_tokens" in params and (type(params["max_tokens"]) is not int or params["max_tokens"] < 1):
        raise ApiError(400, "max_tokens 必须为正整数")
    if len(packed(body)) > 50000:
        raise ApiError(400, "模块定义过大")
    return body


def builtin_templates():
    base = dict(nodes=[dict(id="start", kind="start", name="开始"),
                      dict(id="implement", module="implement", agents=[], name="代码实现"),
                      dict(id="review", module="review", agents=[], name="代码审查", inputs=["implement"]),
                      dict(id="end", kind="end", name="结束")],
                edges=[dict(id="start-build", source="start", outcome="next", target="implement"),
                       dict(id="build-review", source="implement", outcome="completed", target="review"),
                       dict(id="pass", source="review", outcome="approved", target="end"),
                       dict(id="rework", source="review", outcome="changes_requested", target="implement", loop=True)])
    discussion = copy.deepcopy(base)
    discussion["nodes"].insert(1, dict(id="discussion", module="discussion", agents=[], name="讨论方案"))
    discussion["edges"][0]["target"] = "discussion"
    discussion["edges"].append(dict(id="consensus", source="discussion", outcome="consensus", target="implement"))
    quick = copy.deepcopy(discussion)
    steps = {node["id"]: node for node in quick["nodes"]}
    steps["discussion"]["task"] = "明确目标、范围和验收条件。只补充新证据或实质分歧，方向一致就确认。"
    steps["implement"]["task"] = "按确定的方案和最新交接实现。返修时逐项复现、修复、回归并交接验证结果。"
    steps["review"].update(module="quick_review", name="快速审查")
    quick["nodes"].append(dict(
        id="discussion_2", module="discussion", name="返工决策", agents=[], max_rounds=1,
        outputs=["consensus", "round_limit"], pause_outputs=["round_limit"],
        task="只处理审查提出的取舍。能决定就用 agree 交接选择、依据和验收条件。需要用户决定时用 refine 列明问题。"))
    quick["edges"].extend([
        dict(id="clarify", source="review", outcome="design_conflict", target="discussion_2"),
        dict(id="decided", source="discussion_2", outcome="consensus", target="implement", loop=True)])
    return {key: dict(id=key, name=name, description=description, scope="global", project_id=None,
                      builtin=True, revision=1, graph=graph, created_at=None, updated_at=None)
            for key, name, description, graph in (
                ("implement_review", "实现与审查", "指定执行和审查席位后开始实现，审查打回可修订。", base),
                ("discussion_implement", "讨论、实现与审查", "达成共识后实现，审查打回时继续修订。", discussion),
                ("quick_rework", "快速返修", "讨论后由主实现席位开发并自审。明确缺陷直接修，方案分歧只讨论一轮。", quick))}


class WorkflowAssets:
    def __init__(self, workflows):
        self.w = workflows
        self.s = workflows.s

    def modules(self, db):
        from backend.workflows import MODULES
        merged = {key: dict(copy.deepcopy(value), id=key, revision=1, builtin=True, customized=False, updated_at=None)
                  for key, value in MODULES.items()}
        for row in db.execute("SELECT * FROM workflow_modules"):
            body = json.loads(row["body"])
            if body is None:
                if row["id"] in merged:
                    merged[row["id"]].update(revision=row["revision"], updated_at=row["updated_at"])
                continue
            merged[row["id"]] = dict(body, id=row["id"], revision=row["revision"], builtin=row["id"] in MODULES,
                                     customized=row["id"] in MODULES, updated_at=row["updated_at"])
        for body in merged.values():
            body.setdefault("default_task", body.get("task", ""))
            labels = body.get("output_labels")
            labels = labels if isinstance(labels, dict) else {}
            outputs = body.get("outputs", [])
            outputs = outputs if isinstance(outputs, list) else []
            body["output_labels"] = {out: labels.get(out, OUTPUT_LABELS.get(out, out)) for out in outputs if isinstance(out, str)}
        return merged

    def template(self, db, wid):
        if wid in builtin_templates():
            return builtin_templates()[wid]
        row = db.execute("SELECT * FROM workflow_templates WHERE id=?", (wid,)).fetchone()
        if not row:
            raise ApiError(404, "已保存工作流不存在")
        value = dict(row)
        value.update(graph=json.loads(value["graph"]), builtin=bool(value["builtin"]))
        return value

    def template_body(self, db, data, old=None):
        from backend.workflows import graph_shape
        fields(data, ("name", "description", "scope", "project_id", "graph", "revision"))
        old = old or {}
        body = dict(name=text(data.get("name", old.get("name")), "工作流名称", 80, required=True),
                    description=text(data.get("description", old.get("description", "")), "简介", 500),
                    scope=data.get("scope", old.get("scope", "global")),
                    project_id=data.get("project_id", old.get("project_id")),
                    graph=copy.deepcopy(graph_shape(data.get("graph", old.get("graph")))))
        if body["scope"] not in ("global", "project"):
            raise ApiError(400, "scope 必须是 global 或 project")
        if body["scope"] == "global" and body["project_id"] is not None:
            raise ApiError(400, "全局工作流不指定 project_id")
        if body["scope"] == "project":
            if not isinstance(body["project_id"], str) or not body["project_id"]:
                raise ApiError(400, "项目工作流需要 project_id")
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (body["project_id"],)).fetchone():
                raise ApiError(404, "项目不存在")
        return body

    def apply(self, db, room, data):
        from backend.workflows import packed
        fields(data, ("workflow_id", "revision", "workflow_revision"))
        if not isinstance(data.get("workflow_id"), str):
            raise ApiError(400, "需要 workflow_id")
        value = self.template(db, data["workflow_id"])
        if value["scope"] == "project" and value["project_id"] != room["project_id"]:
            raise ApiError(403, "该工作流只供所属项目使用；请先另存为全局工作流")
        if "workflow_revision" in data and revision(data["workflow_revision"]) != value["revision"]:
            raise ApiError(409, "已保存工作流版本已经变化")
        prior = self.w.draft(db, room["id"])
        if revision(data.get("revision")) != prior["revision"]:
            raise ApiError(409, "草稿已被修改，请刷新后载入")
        graph = copy.deepcopy(value["graph"])
        graph["source_workflow_id"] = value["id"]
        valid = [row[0] for row in db.execute(
            "SELECT id FROM chat_participants WHERE room_id=? AND removed=0 ORDER BY rowid", (room["id"],))]
        if value["builtin"] and valid:
            from backend.framework import config

            cfg = config(room)
            speakers = [sid for sid in cfg["order"] if sid in valid] or valid
            roles = cfg["assignments"]
            writer = roles["backend"] if roles["backend"] in valid else speakers[0]
            reviewer = roles["review"] if roles["review"] in valid else next((sid for sid in valid if sid != writer), writer)
            for node in graph["nodes"]:
                if node["id"] == "discussion":
                    node["agents"] = speakers
                elif node["id"] in ("implement", "discussion_2") or node.get("module") == "quick_review":
                    node["agents"] = [writer]
                elif node["id"] == "review":
                    node.update(agents=[reviewer], exclude_previous_writer=reviewer != writer)
        modules = self.modules(db)
        unbound, cleared = [], []
        for node in graph["nodes"]:
            if node.get("kind", "step") == "step":
                module_id = node.get("module")
                module = modules.get(module_id, {}) if isinstance(module_id, str) else {}
                agents = node.get("agents", module.get("agents", []))
                if not isinstance(agents, list) or any(not isinstance(pid, str) for pid in agents):
                    raise ApiError(400, "节点 agents 必须是席位 ID 列表")
                node["agents"] = [pid for pid in agents if pid in valid]
                if "agent_overrides" in node or "agent_overrides" in module:
                    overrides = node.get("agent_overrides", module.get("agent_overrides", {}))
                    if not isinstance(overrides, dict):
                        raise ApiError(400, "agent_overrides 须为对象")
                    node["agent_overrides"] = {pid: value for pid, value in overrides.items() if pid in node["agents"]}
                if agents != node["agents"] or not agents and node.get("mode", module.get("mode", "single")) != "human":
                    unbound.append(node["id"])
            if node.get("message_refs"):
                node["message_refs"] = []
                cleared.append(node["id"])
        rev = prior["revision"] + 1
        db.execute("INSERT INTO workflow_drafts VALUES(?,?,?) ON CONFLICT(room_id) DO UPDATE SET revision=excluded.revision,graph=excluded.graph",
                   (room["id"], rev, packed(graph)))
        return dict(revision=rev, graph=graph, source_workflow_id=value["id"], unbound_nodes=unbound, cleared_message_refs=cleared)

    def route(self, method, parts, data, query=None):
        from backend.workflows import MODULES, identifier, packed
        if len(parts) < 2 or parts[:2] not in (["api", "workflow-modules"], ["api", "workflows"]):
            return None
        if not isinstance(data, dict):
            raise ApiError(400, "请求正文必须是对象")
        if len(parts) > 3 or len(parts) == 3 and not identifier(parts[2]):
            raise ApiError(404, "工作流资产不存在")
        wid = parts[2] if len(parts) == 3 else None
        with self.s.tx() as db:
            if parts[1] == "workflow-modules":
                modules = self.modules(db)
                if method == "GET" and wid is None:
                    return 200, dict(modules=list(modules.values()))
                if method == "POST" and wid is None:
                    fields(data, ("name", "module"))
                    raw = data.get("module")
                    if not isinstance(raw, dict):
                        raise ApiError(400, "module 必须是对象")
                    body = module_body(dict(raw, name=data.get("name")))
                    wid = "mod_" + uuid.uuid4().hex[:16]
                    db.execute("INSERT INTO workflow_modules(id,revision,body,updated_at) VALUES(?,1,?,CURRENT_TIMESTAMP)", (wid, packed(body)))
                    return 201, self.modules(db)[wid]
                if method == "PUT" and wid:
                    fields(data, ("revision", "module"))
                    old = modules.get(wid, dict(revision=0))
                    if revision(data.get("revision")) != old["revision"]:
                        raise ApiError(409, "模块版本已经变化")
                    body = module_body(data.get("module"))
                    db.execute("INSERT INTO workflow_modules(id,revision,body,updated_at) VALUES(?,?,?,CURRENT_TIMESTAMP) "
                               "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,body=excluded.body,updated_at=excluded.updated_at",
                               (wid, old["revision"] + 1, packed(body)))
                    return 200, self.modules(db)[wid]
                if method == "DELETE" and wid:
                    old = modules.get(wid)
                    if old is None:
                        raise ApiError(404, "步骤模块不存在")
                    if wid in MODULES:
                        if not old["customized"]:
                            raise ApiError(400, "系统内置模块不能删除；修改后可恢复默认")
                        db.execute("UPDATE workflow_modules SET body='null',revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?", (wid,))
                        return 200, dict(restored=True, module=self.modules(db)[wid])
                    db.execute("DELETE FROM workflow_modules WHERE id=?", (wid,))
                    return 200, dict(deleted=True, id=wid)
                raise ApiError(405, "步骤模块接口不支持该操作")

            if method == "GET" and wid is None:
                query = query or {}
                fields(query, ("scope", "project_id"))
                scope, project_id = query.get("scope"), query.get("project_id")
                if scope is not None and scope not in ("global", "project"):
                    raise ApiError(400, "scope 必须是 global 或 project")
                values = list(builtin_templates().values())
                values.extend(self.template(db, row[0]) for row in db.execute("SELECT id FROM workflow_templates ORDER BY updated_at DESC,id"))
                summaries = []
                for value in values:
                    if scope and value["scope"] != scope:
                        continue
                    if project_id and value["scope"] == "project" and value["project_id"] != project_id:
                        continue
                    summaries.append(dict((k, v) for k, v in dict(value, node_count=len(value["graph"]["nodes"])).items() if k != "graph"))
                return 200, dict(workflows=summaries)
            if method == "POST" and wid is None:
                if "revision" in data:
                    raise ApiError(400, "新建工作流不传 revision")
                body = self.template_body(db, data)
                wid = "wf_" + uuid.uuid4().hex[:16]
                db.execute("INSERT INTO workflow_templates(id,name,description,scope,project_id,graph) VALUES(?,?,?,?,?,?)",
                           (wid, body["name"], body["description"], body["scope"], body["project_id"], packed(body["graph"])))
                return 201, self.template(db, wid)
            if wid:
                old = self.template(db, wid)
                if method == "GET":
                    return 200, old
                if old["builtin"] and method in ("PUT", "DELETE"):
                    raise ApiError(403, "系统推荐工作流不能覆盖或删除，请另存为")
                if method == "PUT":
                    if revision(data.get("revision")) != old["revision"]:
                        raise ApiError(409, "已保存工作流版本已经变化")
                    body = self.template_body(db, data, old)
                    db.execute("UPDATE workflow_templates SET name=?,description=?,scope=?,project_id=?,graph=?,revision=revision+1,"
                               "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                               (body["name"], body["description"], body["scope"], body["project_id"], packed(body["graph"]), wid))
                    return 200, self.template(db, wid)
                if method == "DELETE":
                    db.execute("DELETE FROM workflow_templates WHERE id=?", (wid,))
                    return 200, dict(deleted=True, id=wid)
            raise ApiError(405, "已保存工作流接口不支持该操作")
