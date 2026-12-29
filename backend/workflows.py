"""Versioned activity graphs on the room's existing durable dispatch queue."""

import copy
import json
import math
import re
import sqlite3
import time
import uuid
from pathlib import Path
from subprocess import TimeoutExpired

from backend import completion, deliveries, workflow_followup, workflow_merge, workflow_routes as routing, workflow_status
from backend.agents import workflow_guard as permissions
from backend.agents import native_modes, workflow_recovery
from backend.projects import project_sync, worktree_runs
from backend.room_context import HISTORY_INSTRUCTION, VERIFICATION_HINT, excerpt, role_updates
from backend.workbench import ApiError, fields
from backend.workflow_assets import OUTPUT_LABELS, WorkflowAssets, check_seat_override, migrate as migrate_assets
from backend.workflow_roles import IMPLEMENTATION_MODULES, default_card


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


READ = dict(read=["."], write=[], terminal=False)
WORKTREE_AREAS = ("主实现与共享接口", "独立验收用例和复测", "文档与示例")
MODULES = {
    "inspect": dict(name="调查取证", mode="single", agents=[], permissions=READ,
                    prompt="只核对事实并交接可复查的证据，不改动项目文件。条件不足时写明缺项。",
                    outputs=["completed", "needs_input"], output_labels=dict(needs_input="缺少条件"),
                    output_conditions=dict(needs_input="无法得到可靠证据，需补充输入或环境。"), pause_outputs=["needs_input"]),
    "implement": dict(name="代码实现", mode="single", agents=[],
                      prompt="依据输入方案完成实现，说明改动与验证结果。",
                      permissions=dict(read=["."], write=["."], terminal=False), outputs=["completed"]),
    "parallel_implement": dict(name="并行代码实现", mode="worktree", agents=[],
                               prompt="在自己的 Git 工作树完成本席位分工，报告改动和验证结果。",
                               permissions=permissions.PROJECT, outputs=["completed"]),
    "discussion": dict(name="讨论循环", mode="round_robin", agents=[], max_rounds=None,
                       prompt="比较各成员观点，同意用 agree，修订用 refine。",
                      permissions=READ, outputs=["consensus"]),
    "write_frontend": dict(name="写入前端", mode="single", agents=[],
                           prompt="依据输入方案实现前端，说明改动与验证结果。", permissions=dict(read=["."], write=["@frontend"], terminal=False),
                           outputs=["completed"]),
    "write_backend": dict(name="写入后端", mode="single", agents=[],
                          prompt="依据输入方案实现后端，说明改动与验证结果。", permissions=dict(read=["."], write=["@backend"], terminal=False),
                          outputs=["completed"]),
    "write_fullstack": dict(name="写入前后端", mode="single", agents=[],
                            prompt="依据输入方案完成前后端实现，说明改动与验证结果。",
                            permissions=dict(read=["."], write=["@frontend", "@backend"], terminal=False), outputs=["completed"]),
    "review": dict(name="再次审查", mode="review_panel", agents=[],
                   prompt="核对上游产物，列出具体问题、验收依据和遗留风险。",
                   permissions=READ, outputs=["approved", "changes_requested"]),
    "quick_review": dict(
        name="快速审查", mode="review_panel", agents=[], permissions=READ,
        prompt="对照需求逐项验证交付结果。只报告新增问题、复验结论和证据。非阻塞建议列入遗留项。",
        outputs=["approved", "changes_requested", "design_conflict"],
        output_labels=dict(approved="通过", changes_requested="直接返修", design_conflict="方案分歧"),
        output_conditions=dict(
            approved="全部必需项已验收，说明完成依据、证据、遗留问题和未验证范围。",
            changes_requested="有明确缺陷、漏做或缺少必要验证。交接复现条件、预期结果和回归要求。",
            design_conflict="仅当需求本身冲突或必须先确定验收标准时，优先选此出口。交接待决定的问题与备选方案。")),
    "approval": dict(name="人工确认门", mode="human", agents=[], permissions=permissions.EMPTY,
                     prompt="", outputs=["approved", "rejected"]),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_modules(id TEXT PRIMARY KEY, revision INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workflow_policies(kind TEXT NOT NULL, owner_id TEXT NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(kind,owner_id));
CREATE TABLE IF NOT EXISTS workflow_drafts(room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
 revision INTEGER NOT NULL, graph TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workflow_sessions(
 id INTEGER PRIMARY KEY, room_id TEXT NOT NULL UNIQUE REFERENCES rooms(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS workflow_runs(
 id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, request_id TEXT NOT NULL,
 revision INTEGER NOT NULL, snapshot TEXT NOT NULL, status TEXT NOT NULL, current_entry_id INTEGER,
 loop_counts TEXT NOT NULL DEFAULT '{}', error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(room_id,request_id));
CREATE UNIQUE INDEX IF NOT EXISTS workflow_active_room ON workflow_runs(room_id)
 WHERE status IN ('running','waiting_human','stopping');
CREATE INDEX IF NOT EXISTS workflow_run_history ON workflow_runs(room_id);
CREATE TABLE IF NOT EXISTS workflow_entries(
 id INTEGER PRIMARY KEY, workflow_run_id INTEGER NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
 node_id TEXT NOT NULL, status TEXT NOT NULL, task_id INTEGER, round_no INTEGER NOT NULL DEFAULT 1,
 proposal_version INTEGER NOT NULL DEFAULT 1, proposal TEXT NOT NULL DEFAULT '', members TEXT NOT NULL,
 cursor INTEGER NOT NULL DEFAULT 0, votes TEXT NOT NULL DEFAULT '[]', corrections INTEGER NOT NULL DEFAULT 0,
 inputs TEXT NOT NULL, outcome TEXT, result TEXT, event_id INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS workflow_entry_history ON workflow_entries(workflow_run_id);
CREATE INDEX IF NOT EXISTS workflow_outputs ON workflow_entries(workflow_run_id,node_id) WHERE status='completed';
CREATE TABLE IF NOT EXISTS workflow_calls(
 entry_id INTEGER NOT NULL REFERENCES workflow_entries(id) ON DELETE CASCADE,
 task_id INTEGER NOT NULL, call_id TEXT NOT NULL, receipt TEXT NOT NULL, status TEXT NOT NULL,
 PRIMARY KEY(entry_id,task_id,call_id));
CREATE TABLE IF NOT EXISTS workflow_actions(
 workflow_run_id INTEGER NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE, request_id TEXT NOT NULL,
 body TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(workflow_run_id,request_id));
CREATE TABLE IF NOT EXISTS workflow_replacements(
 entry_id INTEGER NOT NULL REFERENCES workflow_entries(id) ON DELETE CASCADE,
 seat TEXT NOT NULL, original TEXT NOT NULL, profile TEXT NOT NULL, PRIMARY KEY(entry_id,seat));
"""


def migrate(db):
    db.executescript(SCHEMA + completion.SCHEMA)
    migrate_assets(db)
    db.execute("INSERT OR IGNORE INTO workflow_sessions(id,room_id) SELECT min(id),room_id FROM workflow_runs GROUP BY room_id")
    db.execute("INSERT OR IGNORE INTO workflow_sessions(room_id) SELECT id FROM rooms ORDER BY rowid")
    if "workflow_entry_id" not in {r[1] for r in db.execute("PRAGMA table_info(runs)")}:
        db.execute("ALTER TABLE runs ADD COLUMN workflow_entry_id INTEGER")
    entry_columns = {r[1] for r in db.execute("PRAGMA table_info(workflow_entries)")}
    if "merge_deadline_ms" not in entry_columns:
        db.execute("ALTER TABLE workflow_entries ADD COLUMN merge_deadline_ms INTEGER")
    db.execute("CREATE INDEX IF NOT EXISTS workflow_merge_due ON workflow_entries(merge_deadline_ms) "
               "WHERE merge_deadline_ms IS NOT NULL")
    for column in ("base_commit", "merge_commit", "edge_id", "route_reason", "handoff", "route_state", "route_actor",
                   "review_receipts", "merge_review"):
        if column not in entry_columns:
            db.execute(f"ALTER TABLE workflow_entries ADD COLUMN {column} TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS workflow_tasks ON runs(workflow_entry_id)")


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[\w.-]{1,80}", value, re.ASCII)


def graph_shape(graph):
    if not isinstance(graph, dict) or set(graph) - {"nodes", "edges", "viewport", "name", "source_workflow_id"}:
        raise ApiError(400, "工作流需要 nodes、edges，可选 name、viewport、source_workflow_id")
    if any(not isinstance(graph.get(k), list) for k in ("nodes", "edges")):
        raise ApiError(400, "nodes 和 edges 必须是列表")
    if len(graph["nodes"]) > 200 or len(graph["edges"]) > 800:
        raise ApiError(400, "工作流内容过大")
    def title(value, key, maximum, *, empty=False):
        if (not isinstance(value, str) or len(value) > maximum or not empty and not value.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ApiError(400, f"{key} 应为{'0' if empty else '1'} 至 {maximum} 字的文本")

    def geometry(value, keys, positive=()):
        if not isinstance(value, dict) or set(value) != set(keys):
            raise ApiError(400, "几何字段需要 " + ",".join(keys))
        for key in keys:
            number = value[key]
            if (type(number) not in (int, float) or abs(number) > 1_000_000
                    or not math.isfinite(number) or key in positive and number <= 0):
                raise ApiError(400, "画布坐标必须为有限数，尺寸和缩放必须为正数，绝对值不超过 1000000")

    if "name" in graph:
        title(graph["name"], "name", 80)
    if "source_workflow_id" in graph and not identifier(graph["source_workflow_id"]):
        raise ApiError(400, "source_workflow_id 必须为有效标识")
    if "viewport" in graph:
        geometry(graph["viewport"], ("x", "y", "zoom"), ("zoom",))
    for kind in ("nodes", "edges"):
        seen = set()
        for item in graph[kind]:
            if not isinstance(item, dict) or not identifier(item.get("id")) or item["id"] in seen:
                raise ApiError(400, f"{kind} 需要唯一、有效的 id")
            seen.add(item["id"])
            if kind == "nodes":
                if "name" in item:
                    title(item["name"], "node.name", 60)
                if "position" in item:
                    geometry(item["position"], ("x", "y"))
                if "size" in item:
                    geometry(item["size"], ("w", "h"), ("w", "h"))
            else:
                if "label" in item:
                    title(item["label"], "edge.label", 40, empty=True)
                if "condition" in item and (not isinstance(item["condition"], str) or len(item["condition"]) > 500):
                    raise ApiError(400, "连线条件必须为不超过 500 字的文本")
                for handle in ("source_handle", "target_handle"):
                    if handle in item and item[handle] not in ("top", "right", "bottom", "left"):
                        raise ApiError(400, handle + " 必须为 top、right、bottom、left")
                if "waypoints" in item:
                    points = item["waypoints"]
                    if not isinstance(points, list) or len(points) > 8:
                        raise ApiError(400, "waypoints 最多 8 个折点")
                    for point in points:
                        geometry(point, ("x", "y"))
    try:
        encoded = packed(graph)
    except (TypeError, ValueError, OverflowError):
        raise ApiError(400, "工作流必须为有效 JSON，不能含非有限数值") from None
    if len(encoded) > 500_000:
        raise ApiError(400, "工作流内容过大")
    return graph


class NodeError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details


def permission_preview(agents):
    return {nid: {pid: dict(agent_id=a["source"]["agent_id"], adapter=a["adapter"], permissions=None,
                           native_permission_client=native_modes.client_id(a["source"]),
                           permission_source="native", model=a["options"].get("model"), effort=a["options"].get("effort"),
                           access_level="native", restricted_by=[]) for pid, a in group.items()}
            for nid, group in agents.items()}


def result(reply, node, entry):
    if len(re.findall(r"(?m)^\s*\[\[WORKFLOW_RESULT ", reply)) > 1:
        raise ValueError("一次只能提交一条 WORKFLOW_RESULT")
    line = reply.strip().rsplit("\n", 1)[-1]
    match = re.fullmatch(r"\[\[WORKFLOW_RESULT (\{.*\})\]\]", line)
    if not match:
        raise ValueError("缺少末行 WORKFLOW_RESULT")
    try:
        raw = match[1]
        value, end = json.JSONDecoder(object_pairs_hook=routing.unique).raw_decode(raw)
        # A stray final brace on a revision is unambiguous. Never repair an
        # exit vote, duplicate fields, trailing commands or a second object.
        if end != len(raw) and not (raw[end:] == "}" and node["mode"] == "round_robin"
                                    and value.get("outcome") == "refine"):
            raise ValueError
        packed(value)
    except ValueError:
        raise ValueError("WORKFLOW_RESULT 不是有效 JSON") from None
    if not isinstance(value, dict):
        raise ValueError("结果不属于本节点出口")
    if node["mode"] == "followup":
        if (not value.get("edge_id") or not isinstance(value.get("reason"), str) or not value["reason"].strip()
                or set(value) - {"edge_id", "outcome", "reason", "handoff"}
                or re.search(r"\[\[[A-Z_]+\b", reply.strip().rpartition("\n")[0])):
            raise ValueError("请只提交一个接续入口和明确的选择理由")
    if node.get("_collect"):
        # A report has no routing authority, even if a client retained an old tool.
        if node["mode"] == "round_robin":
            if (set(value) - {"outcome", "proposal_version", "proposal", "reason", "handoff"}
                    or value.get("outcome") not in ("agree", "refine")):
                raise ValueError("讨论席位只提交 agree 或 refine，不得选择连线")
        elif (set(value) - {"outcome", "reason", "handoff"} or value.get("outcome") != "completed"):
            raise ValueError("执行席位只提交 completed 回执，不得选择连线")
        if not reply.strip().rpartition("\n")[0].strip():
            raise ValueError("请在结果标记前说明本次执行依据")
        routing.validate_notes(value)
    else:
        route = routing.normalize_vote(node, value)
    if node["mode"] == "review_panel" and not node.get("_collect"):
        if route["terminal"]:
            value["completion"] = completion.validate(value.get("completion"))
        elif "completion" in value:
            raise ValueError("仅直接结束的审查出口需要 completion")
    if node["mode"] == "round_robin":
        # Older sessions may echo their own draft number. Only the dispatch determines the vote's version.
        value["proposal_version"] = entry["proposal_version"]
        if value["outcome"] == "refine" and not (isinstance(value.get("proposal"), str) and value["proposal"].strip()):
            raise ValueError("refine 必须给出 proposal 修订正文")
    return value


class Workflows:
    def __init__(self, service):
        self.s = service
        self.assets = WorkflowAssets(self)

    def modules(self, db):
        return self.assets.modules(db)

    def policy(self, db, kind, owner):
        row = db.execute("SELECT body FROM workflow_policies WHERE kind=? AND owner_id=?", (kind, owner)).fetchone()
        return json.loads(row[0]) if row else dict(permissions=permissions.PROJECT, aliases={})

    def draft(self, db, rid):
        row = db.execute("SELECT * FROM workflow_drafts WHERE room_id=?", (rid,)).fetchone()
        sid = db.execute("SELECT id FROM workflow_sessions WHERE room_id=?", (rid,)).fetchone()[0]
        return dict(workflow_id=sid, revision=row["revision"] if row else 0, graph=json.loads(row["graph"]) if row else dict(nodes=[], edges=[]))

    def active(self, db, rid):
        return db.execute("SELECT r.*,s.id AS workflow_id FROM workflow_runs r JOIN workflow_sessions s USING(room_id) "
                          "WHERE r.room_id=? AND r.status IN ('running','waiting_human','stopping')",
                          (rid,)).fetchone()

    @staticmethod
    def saved_revision(db, rid):
        row = db.execute("SELECT revision FROM workflow_drafts WHERE room_id=?", (rid,)).fetchone()
        return row[0] if row else 0

    def start_revision(self, db, room):
        """A saved room graph owns new group work, never an in-flight basic task or gate."""
        rid, phase = room["id"], room["phase"]
        if phase not in ("intake", "done", "paused") or not (revision := self.saved_revision(db, rid)):
            return None
        if phase == "paused":
            # Cancelling a canvas leaves the room paused. Other pauses belong to the
            # current step (including a basic task that predates the first draft).
            last = db.execute("SELECT status,json_extract(snapshot,'$.input_cutoff') AS cutoff "
                              "FROM workflow_runs WHERE room_id=? ORDER BY id DESC LIMIT 1",
                              (rid,)).fetchone()
            if not last or last["status"] != "cancelled":
                return None
            # The first block can be a gate and therefore have no task of its own.
            if db.execute("SELECT 1 FROM runs WHERE room_id=? AND source_id>? AND workflow_entry_id IS NULL "
                          "AND visibility!='private' AND role NOT IN ('direct','direct_review','alignment') LIMIT 1",
                          (rid, last["cutoff"] or 0)).fetchone():
                return None
        if phase == "done" and (prior := self.completed(db, room)) and prior["revision"] == revision:
            return None  # Continue the last reached block on an unchanged graph.
        if phase == "intake" and db.execute(
                "SELECT 1 FROM runs WHERE room_id=? AND role NOT IN ('direct','direct_review','alignment') "
                "AND status IN ('queued','running','stopping','waiting_user') LIMIT 1", (rid,)).fetchone():
            return None
        return revision

    @staticmethod
    def resumable_task(db, flow):
        """Only offer a one-click retry for an interrupted step, never a decision or a route."""
        if not flow or flow["status"] != "waiting_human":
            return None
        task = db.execute(
            "SELECT r.id FROM workflow_entries e JOIN runs r ON r.workflow_entry_id=e.id "
            "WHERE e.id=? AND e.status='waiting_human' AND e.route_state IS NULL AND e.outcome IS NULL "
            "AND coalesce(json_extract(e.merge_review,'$.state'),'')!='decision' "
            "AND (r.id=e.task_id OR (e.task_id IS NULL AND r.role='worktree')) "
            "AND r.status IN ('interrupted','failed') ORDER BY r.id DESC LIMIT 1",
            (flow["current_entry_id"],)).fetchone()
        return task[0] if task else None

    def completed(self, db, room):
        if room["phase"] != "done":
            return None
        last = db.execute("SELECT workflow_entry_id FROM runs WHERE room_id=? AND visibility!='private' "
                          "AND role NOT IN ('direct','direct_review','alignment') ORDER BY id DESC LIMIT 1",
                          (room["id"],)).fetchone()
        if last and last[0] is None:
            return None
        run = db.execute("SELECT * FROM workflow_runs WHERE room_id=? ORDER BY id DESC LIMIT 1", (room["id"],)).fetchone()
        return run if run and run["status"] == "completed" and run["current_entry_id"] else None

    def group_continuations(self, db, flow):
        """Only offer a prior implementation that was actually reached on this graph."""
        if flow["status"] not in ("completed", "waiting_human"):
            return []
        eid, wid = flow["current_entry_id"], flow["id"]
        task = self.resumable_task(db, flow)
        paused = flow["status"] == "waiting_human"
        entry, _, snap, node = self.context(db, eid)
        if (paused and not task and entry["error"] not in workflow_status.DRAFT_READY_MESSAGES
                and not self.legacy_review(entry, snap["nodes"][entry["node_id"]])):
            return []
        if node["mode"] == "human":
            return []
        def option(target, label, block):
            token = f"wf-{wid}-{flow['revision']}-{eid}-{task or 0}-{target}-{block['id']}"
            return dict(token=token, target=target, label=label, workflow_run_id=wid, node_id=block["id"])

        options = [option("resume", "继续" + (node["name"] or node["id"]), node)]
        if paused and (entry["base_commit"] or db.execute(
                "SELECT 1 FROM runs WHERE workflow_entry_id=? AND status IN ('needs_review','running','stopping','queued') "
                "UNION ALL SELECT 1 FROM workflow_calls WHERE entry_id=? AND status='started'", (eid, eid)).fetchone()):
            return options
        for record in db.execute("SELECT node_id FROM workflow_entries WHERE workflow_run_id=? AND status='completed' "
                                 "GROUP BY node_id ORDER BY max(id) DESC", (wid,)):
            block = snap["nodes"].get(record[0])
            if block and block["mode"] in ("single", "worktree") and block.get("module") != "inspect":
                if block["id"] != node["id"]:
                    options.append(option("write", "直接改代码 · " + (block["name"] or block["id"]), block))
                break
        return options

    def continue_group(self, db, room, choice, source, text):
        flow = self.get(db, room["id"], choice["workflow_run_id"])
        wid, eid = flow["id"], flow["current_entry_id"]
        if flow["status"] == "waiting_human":
            deliveries.keep_latest(db, room["id"], json.loads(flow["snapshot"])["input_cutoff"])
            if choice["target"] == "resume":
                deliveries.bind_workflow_owner(db, flow, source)
                self.action(db, room["id"], wid, dict(request_id=f"supplement-{source}", entry_id=eid, action="resume"))
                return dict(ok=True, seq=source, workflow_run_id=wid, resumed=True)
            # An explicit redirect is not a successful vote or a traversed edge.
            db.execute("UPDATE workflow_entries SET status='cancelled',route_state='cancelled',error=? WHERE id=?",
                       ("用户选择直接改代码", eid))
        destination = self.followup(db, flow, text, source=source, target="node", node_id=choice["node_id"])
        return dict(ok=True, workflow_run_id=wid, **destination)

    def followup(self, db, run, note, *, source=None, target="smart", node_id=None):
        from backend.framework import require_writer_exit, tagged
        require_writer_exit(db, run["room_id"])
        if workflow_followup.pending(db, run["room_id"]):
            raise ApiError(409, "对接人正在选择接续步骤，请等待结果或先停止选块")
        if target == "smart":
            queued = workflow_followup.queue(db, self.s.find(db, run["room_id"]), run, note, source)
            self.event(db, run["room_id"], f"已交给 @{queued['liaison']} 选择接续步骤")
            return queued
        _, _, snap, node = self.context(db, run["current_entry_id"])
        if target == "node":
            if not identifier(node_id) or node_id not in snap["nodes"] or snap["nodes"][node_id]["mode"] in ("start", "end"):
                raise ApiError(400, "请选择该次工作流锁定的业务块")
            node = snap["nodes"][node_id]
        if source is None:
            text = note or f"接续「{node['name']}」，结合已有交付和遗留问题继续本块。"
            source = tagged(db, run["room_id"], "user", "user", text, event_type="workflow_followup")
        else:
            db.execute("UPDATE events SET event_type='workflow_followup' WHERE id=?", (source,))
        self.enter(db, run["id"], node["id"], run["current_entry_id"], followup=True)
        return dict(seq=source, node_id=node["id"], node_name=node["name"])

    def message_inputs(self, db, rid, refs):
        if (not isinstance(refs, list) or len(refs) > 50 or any(type(i) is not int or i < 1 for i in refs)
                or len(refs) != len(set(refs))):
            raise ValueError("消息引用应为不重复的正整数 ID 列表，最多 50 条")
        messages = []
        for mid in refs:
            row = db.execute("SELECT id,actor,text FROM events WHERE room_id=? AND id=? AND visibility!='private' "
                             "AND kind IN ('user','message','contract','published','note','decision')", (rid, mid)).fetchone()
            if not row:
                raise ValueError(f"消息 #{mid} 不存在或不是本群公开材料")
            messages.append(dict(row))
        return messages

    def compile(self, db, room, graph):
        from backend.framework import may_ask
        graph = copy.deepcopy(graph_shape(graph))
        modules, nodes, errors, effective, warnings = self.modules(db), {}, [], {}, []
        root = self.s.workspace(room["id"])
        project = self.policy(db, "project", room["project_id"])
        members, profiles = {}, {}
        outgoing = {}
        for edge in graph["edges"]:
            if identifier(edge.get("source")):
                outgoing.setdefault(edge["source"], []).append(edge)

        def error(code, detail, **where):
            errors.append(dict(code=code, message=detail, **where))

        for raw in graph["nodes"]:
            nid = raw["id"]
            try:
                kind = raw.get("kind", "step")
                if kind in ("start", "end"):
                    nodes[nid] = dict(raw, name=raw.get("name") or ("开始" if kind == "start" else "结束"),
                                      mode=kind, outputs=["next"] if kind == "start" else [])
                    continue
                if kind != "step":
                    raise ValueError("仅支持 start、step、end 节点")
                module = raw.get("module")
                if module and (not identifier(module) or module not in modules):
                    raise NodeError("missing_module", "模块不存在，请选择其他模块或转为自由步骤", module_id=module)
                base = dict(mode="single", agents=[], outputs=["completed"], permissions=READ, prompt="")
                if module:
                    base.update(modules[module])
                node = dict(copy.deepcopy(base), **raw)
                node["name"] = raw.get("name") or base.get("name") or nid
                node.setdefault("inputs", [])
                node.setdefault("pause_outputs", [])
                node["task"] = raw.get("task", base.get("default_task", ""))
                node.setdefault("parameters", {})
                node.setdefault("message_refs", [])
                node.setdefault("output_labels", {})
                node["message_inputs"] = self.message_inputs(db, room["id"], node["message_refs"])
                if node["mode"] not in ("single", "worktree", "round_robin", "review_panel", "human"):
                    raise ValueError("执行模式无效")
                for key in ("task", "prompt"):
                    if not isinstance(node[key], str) or len(node[key]) > 32000:
                        raise ValueError(key + " 必须为不超过 32000 字符的文本")
                for key in ("agents", "inputs", "outputs", "pause_outputs"):
                    if not isinstance(node[key], list) or any(not identifier(x) for x in node[key]) or len(set(node[key])) != len(node[key]):
                        raise ValueError(key + " 必须是无重复的标识列表")
                if node["mode"] == "round_robin" and "round_limit" not in node["outputs"] and (
                    node.get("max_rounds") is not None or "round_limit" in node["pause_outputs"] or
                    isinstance(node["output_labels"], dict) and "round_limit" in node["output_labels"] or
                    any(e.get("outcome") == "round_limit" for e in outgoing.get(nid, ()))
                ):
                    node["outputs"] = [*node["outputs"], "round_limit"]
                nodes[nid] = node
                if not node["outputs"] or set(node["pause_outputs"]) - set(node["outputs"]):
                    raise ValueError("必须声明结果出口，暂停出口必须属于结果出口")
                labels = node["output_labels"]
                if "output_labels" not in raw and isinstance(labels, dict):
                    labels = {key: label for key, label in labels.items() if key in node["outputs"]}
                if (not isinstance(labels, dict) or set(labels) - set(node["outputs"])
                        or any(not isinstance(v, str) or not v.strip() or len(v) > 40 for v in labels.values())):
                    raise ValueError("output_labels 必须为已声明出口到 1 至 40 字显示名的映射")
                node["output_labels"] = {key: labels.get(key, OUTPUT_LABELS.get(key, key)) for key in node["outputs"]}
                if "output_conditions" not in raw and "output_conditions" in node:
                    node["output_conditions"] = {k: v for k, v in node["output_conditions"].items() if k in node["outputs"]}
                node.setdefault("route_policy", "manual" if node["mode"] == "human" else "reviewer")
                if "route_agent" not in raw and node["route_policy"] not in ("designated", "reviewer"):
                    node.pop("route_agent", None)
                routing.validate_policy(node)
                if node["mode"] == "round_robin":
                    limit = node.get("max_rounds")
                    if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
                        raise ValueError("讨论 max_rounds 必须为 1 到 100 的整数，或用 null 表示不限轮次")
                    node["max_rounds"] = limit
                    if "consensus" not in node["outputs"]:
                        raise ValueError("讨论需要 consensus 出口")
                if node["mode"] == "review_panel" and not {"approved", "changes_requested"}.issubset(node["outputs"]):
                    raise ValueError("审查出口须为 approved、changes_requested")
                if node["mode"] == "human" and node["agents"]:
                    raise ValueError("人工确认门不绑定 Agent")
                if node["mode"] != "human" and not node["agents"]:
                    raise NodeError("missing_agent", "该节点待指定本群执行席位")
                if (node["mode"] == "single" and module == "parallel_implement"
                        and node["prompt"] == MODULES["parallel_implement"]["prompt"]):
                    node["prompt"] = MODULES["implement"]["prompt"]
                if node["mode"] == "worktree" and (len(node["agents"]) < 2 or "completed" not in node["outputs"]):
                    raise ValueError("并行实现至少需要两个不同席位，出口为 completed")
                if node.get("merge_agent") is not None and (
                        node["mode"] != "worktree" or node["merge_agent"] not in node["agents"]):
                    if "merge_agent" in raw:
                        raise ValueError("合并负责人须为并行步骤的执行席位")
                    node.pop("merge_agent", None)
                overrides = node.get("agent_overrides", {})
                if "agent_overrides" not in raw and overrides:
                    overrides = node["agent_overrides"] = {pid: v for pid, v in overrides.items() if pid in node["agents"]}
                if not isinstance(overrides, dict) or set(overrides) - set(node["agents"]):
                    raise ValueError("agent_overrides 只能按本节点绑定的席位 ID 设置")
                nodes[nid] = node
                effective[nid] = {}
                seats = list(node["agents"])
                if node["route_policy"] == "reviewer":
                    # Count wires, not just outcome names. An unwired pause is a real option.
                    links = outgoing.get(nid, ())
                    count = sum(max(1, sum(e.get("outcome", "completed") == out for e in links))
                                for out in node["outputs"] if node["mode"] != "round_robin" or out != "round_limit")
                    if count > 1:
                        reviewer = node.get("route_agent") or seats[0]
                        if not identifier(reviewer):
                            raise NodeError("missing_agent", "请指定本群审查席位")
                        node["route_agent"] = reviewer
                        if reviewer not in seats:
                            seats.append(reviewer)
                    else:
                        node.pop("route_agent", None)
                for pid in seats:
                    try:
                        override = overrides.get(pid, {})
                        check_seat_override(override)
                        try:
                            if pid not in members:
                                members[pid] = self.s.framework.participant(db, room, pid)
                            member = members[pid]
                        except ApiError as exc:
                            raise NodeError("missing_agent", "请指定本群有效席位：" + pid, agent=pid) from exc
                        once = node["parameters"] if pid in node["agents"] else {}
                        if not isinstance(once, dict) or set(once) - {"model", "effort", "temperature", "max_tokens"}:
                            raise ValueError("步骤 parameters 仅可覆盖模型、推理强度、temperature、max_tokens")
                        key = (pid, packed(once))
                        if key not in profiles:
                            profiles[key] = self.s.framework.effective(db, room, member, once)
                        opts, source = profiles[key]
                        role = "idea" if node["mode"] == "round_robin" else "single"
                        opts = dict(opts, ask_user=may_ask(room, role, opts))
                        effective[nid][pid] = dict(member=dict(member), options=opts, source=source,
                                                   permission_source="native", adapter=permissions.client(source))
                    except (ApiError, ValueError, TypeError) as exc:
                        error(exc.code if isinstance(exc, NodeError) else "invalid_node", str(exc), node_id=nid,
                              **({"agent": pid} | (exc.details if isinstance(exc, NodeError) else {})))
            except (ApiError, ValueError, TypeError) as exc:
                error(exc.code if isinstance(exc, NodeError) else "invalid_node", str(exc), node_id=nid,
                      **(exc.details if isinstance(exc, NodeError) else {}))
        starts = [n["id"] for n in nodes.values() if n["mode"] == "start"]
        ends = {n["id"] for n in nodes.values() if n["mode"] == "end"}
        if len(starts) != 1 or not ends:
            error("endpoints", "需要恰好一个开始节点和至少一个结束节点")
        routes, adjacency = {}, {n: [] for n in nodes}
        for edge in graph["edges"]:
            src, dst, outcome = edge.get("source"), edge.get("target"), edge.get("outcome")
            if ("outcome" not in edge and identifier(src) and src in nodes and nodes[src]["mode"] in ("single", "worktree")
                    and "completed" in nodes[src]["outputs"]):
                edge["outcome"] = outcome = "completed"
            if not identifier(src) or dst is not None and not identifier(dst) or not identifier(outcome):
                error("invalid_edge", "连线端点或出口标识无效", edge_id=edge["id"])
                continue
            if src not in nodes or dst is not None and dst not in nodes:
                error("dangling_edge", "连线引用不存在的节点", edge_id=edge["id"])
                continue
            if (nodes[src]["mode"] == "review_panel" or nodes[src].get("route_policy") == "reviewer") and outcome == "stage_passed" and dst in ends:
                error("invalid_edge", "阶段通过须交接后续步骤，不能直接结束工作流", edge_id=edge["id"])
                continue
            targets = routes.get((src, outcome), set())
            if (outcome not in nodes[src]["outputs"] or dst in starts or dst in targets
                    or src in starts and (targets or dst is None)
                    or targets and (dst is None or None in targets)
                    or dst is not None and outcome in nodes[src].get("pause_outputs", [])):
                error("invalid_edge", "出口未声明、目标重复、起点非法或暂停与连线冲突", edge_id=edge["id"])
                continue
            routes.setdefault((src, outcome), set()).add(dst)
            bound = edge.get("max_loops")
            if bound is not None and (type(bound) is not int or not 1 <= bound <= 1000):
                error("invalid_loop_limit", "max_loops 必须为 1 到 1000", edge_id=edge["id"])
            if dst is not None:
                adjacency[src].append(dst)
        for nid, node in nodes.items():
            for out in node["outputs"]:
                if node["mode"] == "round_robin" and out == "round_limit":
                    continue
                if (nid, out) not in routes and out not in node.get("pause_outputs", []):
                    error("missing_exit", "出口需要连线或显式暂停：" + out, node_id=nid)
            for ref in node.get("inputs", []):
                if ref not in nodes or ref == nid:
                    error("invalid_input", "输入引用不存在或引用自身", node_id=nid)
        reachable = set()
        pending = list(starts)
        while pending:
            nid = pending.pop()
            if nid not in reachable:
                reachable.add(nid)
                pending.extend(adjacency[nid])
        if not reachable & ends:
            error("no_end", "开始节点无法到达结束节点")
        for nid in nodes.keys() - reachable:
            error("unreachable", "节点无法从开始节点到达", node_id=nid)
        snapshot = dict(graph=graph, nodes=nodes, agents=effective, project_id=room["project_id"],
                        project_path=str(root), project_policy=project,
                        skill_injections=json.loads(room["skill_injections"] or "[]"))
        snapshot["warnings"] = warnings
        return dict(valid=not errors, errors=errors, warnings=warnings, effective=permission_preview(effective),
                    node_permissions={nid: None for nid in effective}, permission_source="native"), snapshot

    def get(self, db, rid, wid):
        row = db.execute("SELECT r.*,s.id AS workflow_id FROM workflow_runs r JOIN workflow_sessions s USING(room_id) "
                         "WHERE r.id=? AND r.room_id=?", (wid, rid)).fetchone()
        if not row:
            raise ApiError(404, "工作流运行不存在")
        return row

    def state(self, db, rid, wid):
        run = dict(self.get(db, rid, wid))
        run["temporary"] = run["revision"] == 0
        snapshot = json.loads(run.pop("snapshot"))
        run["graph"] = snapshot["graph"]
        run["input"] = snapshot.get("input", {})
        run["nodes"] = snapshot["nodes"]
        run["warnings"] = [w for w in snapshot.get("warnings", []) if w.get("code") != "no_reviewer"]
        run["loop_counts"] = json.loads(run["loop_counts"])
        run["entries"] = []
        run["available_routes"] = []
        by_node, by_entry, parallel, outgoing = {}, {}, {}, {}
        can_restore = None
        for edge in snapshot["graph"]["edges"]:
            outgoing.setdefault(edge["source"], []).append(edge)
        for record in db.execute("SELECT * FROM workflow_entries WHERE workflow_run_id=? ORDER BY id", (wid,)):
            entry = dict(record)
            entry.pop("merge_deadline_ms")
            entry["merge_review"] = workflow_merge.public(entry)
            archived = snapshot.get("entry_history", {}).get(str(entry["id"]))
            node = archived or snapshot["nodes"][entry["node_id"]]
            entry["revision"] = archived["revision"] if archived else run["revision"]
            if run["current_entry_id"] == entry["id"] and self.legacy_review(entry, node):
                entry["resume_members"], _ = self.entry_members(db, wid, node)
            entry["mode"] = node["mode"]
            entry["node_name"] = node.get("name") or node["id"]
            if not archived and node["id"] not in by_node:
                by_node[node["id"]] = routing.routes(snapshot, node, outgoing.get(node["id"], ()))
            choices = archived["routes"] if archived else by_node[node["id"]]
            if entry["id"] == run["current_entry_id"] and run["status"] in ("running", "waiting_human"):
                run["available_routes"] = routing.business_routes(node, choices) if entry["review_receipts"] is not None else choices
            chosen = routing.resolve(choices, entry["outcome"], entry["edge_id"]) if entry["outcome"] else {}
            entry["edge_id"] = chosen.get("edge_id")
            entry["outcome_label"] = chosen.get("label")
            entry["target_node_id"] = chosen.get("target")
            entry["target_node_name"] = chosen.get("target_name")
            if not entry["route_state"] and entry["status"] == "completed":
                entry["route_state"] = "traversed"
            for key in ("members", "votes", "inputs"):
                entry[key] = json.loads(entry[key])
            entry["reviewer"] = node.get("route_agent") if node.get("route_policy") == "reviewer" else None
            reports = entry.pop("review_receipts")
            entry["reviewing"] = reports is not None and entry["status"] in ("running", "waiting_human")
            entry["receipts"] = json.loads(reports or "[]")
            if entry["reviewer"] and reports is None and entry["mode"] != "round_robin":
                entry["receipts"], entry["votes"] = entry["votes"], []
            entry["route_voters"] = [v["agent"] for v in routing.supporting_votes(
                node, entry["votes"], entry["outcome"], entry["edge_id"])] if chosen else []
            if node.get("route_policy") == "reviewer" and reports is None:
                entry["route_voters"] = []
            entry["calls"] = []
            by_entry[entry["id"]] = entry
            if node["mode"] == "worktree":
                if entry["base_commit"]:
                    entry["base_commit"] = entry["base_commit"].rsplit(":", 1)[-1]
                staging = worktree_runs.worktree_path(self.s.root, rid, f"merge-workflow-{entry['id']}")
                if review := entry["merge_review"]:
                    if review.get("deadline_ms"):
                        review["server_ms"] = time.time_ns() // 1_000_000
                    if review["state"] == "published":
                        if can_restore is None:
                            can_restore = workflow_merge.can_restore_run(db, run)
                        review["can_restore"] = bool(can_restore and not archived and review.get("key"))
                    if review.get("key") and review["state"] in ("reviewing", "decision", "error"):
                        staging = worktree_runs.worktree_path(self.s.root, rid, review["key"])
                entry["merge_worktree"] = str(staging) if staging.is_dir() else None
                parallel[entry["id"]] = entry["tasks"] = []
            run["entries"].append(entry)
        for eid, task_id, receipt in db.execute(
            "SELECT e.id,c.task_id,c.receipt FROM workflow_entries e JOIN workflow_calls c ON c.entry_id=e.id "
            "WHERE e.workflow_run_id=? ORDER BY e.id,c.task_id,c.call_id", (wid,)
        ):
            by_entry[eid]["calls"].append(dict(task_id=task_id, **json.loads(receipt)))
        if parallel:
            for row in db.execute(
                "SELECT workflow_entry_id,id,participant_id,status,retry_of,worktree,error,json_extract(params,'$._tip') AS tip FROM runs "
                "WHERE role='worktree' AND workflow_entry_id IN (SELECT value FROM json_each(?)) ORDER BY workflow_entry_id,id",
                (packed(list(parallel)),)
            ):
                task = dict(row)
                parallel[task.pop("workflow_entry_id")].append(task)
        for eid in parallel:
            entry = by_entry[eid]
            review = entry["merge_review"] or {}
            if origin := by_entry.get(review.get("restored_from")):
                review["source_tips"] = (origin["merge_review"] or {}).get("source_tips") or [
                    dict(participant_id=t["participant_id"], tip=t["tip"]) for t in origin["tasks"] if t["tip"]]
        run["effective"] = permission_preview(snapshot["agents"])
        run["wait_reason"] = workflow_status.wait_reason(db, run)
        if run["wait_reason"] and run["wait_reason"]["code"] == "no_reviewer":
            run["wait_reason"]["writers"] = sorted(self.previous_writers(db, wid))
        if run["status"] == "completed":
            if (selection := workflow_followup.pending(db, rid)) and selection["wid"] == wid:
                run["smart_followup"] = dict(selection)
            record = run["current_entry_id"] and db.execute(
                "SELECT id FROM completion_reports WHERE entry_id=? AND room_id=?", (run["current_entry_id"], rid)
            ).fetchone()
            run["completion"] = completion.get(db, rid, record[0]) if record else None
            run["timing"] = (run["completion"] or {}).get("timing")
        elif run["status"] in ("running", "waiting_human", "stopping"):
            run["timing"] = completion.workflow_timing(db, run)
        return run

    @staticmethod
    def event(db, rid, text, **extra):
        from backend.framework import tagged
        return tagged(db, rid, "progress", "system", text, event_type="workflow_status", **extra)

    def start(self, db, room, data, *, liaison_run_id=None):
        from backend.framework import latest, require_writer_exit
        restarting = "restart_from" in data
        fields(data, ("request_id", "restart_from", "entry_id") if restarting
               else ("request_id", "revision", "input", "refs", "graph"))
        if "graph" in data and (type(data.get("revision")) is not int or data["revision"] < 0):
            raise ApiError(400, "仅本次运行需要当前本群流程版本，尚未保存时为 0")
        if restarting and (type(data["restart_from"]) is not int or data["restart_from"] < 1 or "entry_id" not in data
                           or data["entry_id"] is not None and (type(data["entry_id"]) is not int or data["entry_id"] < 1)):
            raise ApiError(400, "重新开始需要有效的运行编号和当前步骤编号")
        key = data.get("request_id")
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise ApiError(400, "启动需要 request_id")
        old = db.execute("SELECT id,revision FROM workflow_runs WHERE room_id=? AND request_id=?", (room["id"], key)).fetchone()
        if old:
            saved_request = json.loads(self.get(db, room["id"], old["id"])["snapshot"]).get("start_request")
            started = (saved_request or {}).get("revision", old["revision"])
            if data.get("revision", started) != started:
                raise ApiError(409, "相同 request_id 不能用于不同的本群流程版本")
            if saved_request is not None and saved_request != data:
                raise ApiError(409, "同一启动 request_id 的内容不能改变")
            return self.state(db, room["id"], old["id"])
        require_writer_exit(db, room["id"])
        if restarting:
            source = self.get(db, room["id"], data["restart_from"])
            newest = db.execute("SELECT max(id) FROM workflow_runs WHERE room_id=?", (room["id"],)).fetchone()[0]
            if source["id"] != newest or source["current_entry_id"] != data["entry_id"]:
                raise ApiError(409, "工作流或当前步骤已变化，请刷新")
            if source["status"] not in ("completed", "cancelled", "waiting_human"):
                raise ApiError(409, "请先暂停，等待当前步骤停止后再重新开始")
            if source["status"] == "waiting_human":
                if db.execute("SELECT 1 FROM workflow_entries WHERE id=? AND json_extract(merge_review,'$.state')='decision'",
                              (source["current_entry_id"],)).fetchone():
                    raise ApiError(409, "请先处理合并方案，或明确取消本次工作流")
                self.action(db, room["id"], source["id"], dict(request_id=uuid.uuid4().hex, action="cancel", entry_id=data["entry_id"]))
        if self.active(db, room["id"]):
            raise ApiError(409, "本群已有工作流，可重连当前步骤")
        # The caller is still awaiting the launch receipt. All other tasks keep
        # their normal exclusion, including a second queued contact question.
        if db.execute("SELECT 1 FROM runs WHERE room_id=? AND status IN ('queued','running','stopping','waiting_user') "
                      "AND NOT (id=? AND role='direct' AND status='running' AND json_extract(params,'$._liaison') IS 1)",
                      (room["id"], liaison_run_id or -1)).fetchone():
            raise ApiError(409, "请等待当前群的活动任务结束")
        if db.execute("SELECT 1 FROM runs r JOIN rooms c ON c.id=r.room_id WHERE c.project_id=? "
                      "AND r.workflow_entry_id IS NOT NULL AND r.status='needs_review'", (room["project_id"],)).fetchone():
            raise ApiError(409, "项目仍有未核对的中断执行，不能启动新的写入")
        if restarting:
            return self.launch(db, room, source, json.loads(source["snapshot"]), data)
        draft = self.draft(db, room["id"])
        if data.get("revision", draft["revision"]) != draft["revision"]:
            raise ApiError(409, "本群默认流程已变化，请刷新")
        if "graph" in data:
            # Saved revisions start at 1. Zero belongs only to this run's snapshot,
            # so a paused or restarted run cannot be mistaken for the saved default.
            draft = dict(draft, revision=0, graph=data["graph"])
        check, snapshot = self.compile(db, room, draft["graph"])
        if not check["valid"]:
            raise ApiError(400, "工作流校验失败：" + "；".join(e["message"] for e in check["errors"][:3]))
        snapshot["input_cutoff"] = latest(db, room["id"])
        text = data.get("input", "")
        if not isinstance(text, str) or len(text) > 32000:
            raise ApiError(400, "input 必须为不超过 32000 字符的文本")
        default_ref = room["contract_id"]
        if not default_ref:
            recent = db.execute("SELECT id FROM events WHERE room_id=? AND kind='user' AND visibility='public' "
                                "AND superseded_by IS NULL AND event_type IS NOT 'workflow_resume' ORDER BY id DESC LIMIT 1",
                                (room["id"],)).fetchone()
            default_ref = recent[0] if recent else None
        snapshot["input"] = dict(text=text, messages=self.message_inputs(db, room["id"], data.get("refs", [default_ref] if default_ref else [])))
        return self.launch(db, room, draft, snapshot, data)

    def launch(self, db, room, version, snapshot, data):
        snapshot.pop("entry_history", None)
        snapshot["start_request"] = data
        wid = db.execute("INSERT INTO workflow_runs(room_id,request_id,revision,snapshot,status,created_at) "
                         "VALUES(?,?,?,?, 'running',strftime('%Y-%m-%d %H:%M:%f','now'))",
                         (room["id"], data["request_id"], version["revision"], packed(snapshot))).lastrowid
        start = next(n for n in snapshot["nodes"].values() if n["mode"] == "start")
        edge = next(e for e in snapshot["graph"]["edges"] if e["source"] == start["id"] and e["outcome"] == "next")
        action = "从头重新开始" if "restart_from" in data else "已启动"
        label = f"本群流程 v{version['revision']}" if version["revision"] else "仅本次运行"
        self.event(db, room["id"], f"工作流 #{version['workflow_id']} {action} · {label}")
        self.enter(db, wid, edge["target"], None)
        return self.state(db, room["id"], wid)

    @staticmethod
    def previous_writers(db, wid):
        # Include a failed writer whose partial work a substitute retained.
        return {r[0] for r in db.execute(
            "SELECT participant_id FROM runs WHERE workflow_entry_id=("
            "SELECT max(e.id) FROM runs r JOIN workflow_entries e ON e.id=r.workflow_entry_id "
            "WHERE e.workflow_run_id=? AND r.role IN ('single','worktree') AND r.status='succeeded') "
            "AND role IN ('single','worktree')", (wid,))}

    @staticmethod
    def legacy_review(entry, node):
        # Only untouched visits blocked by the former writer filter can recover in place.
        return (node["mode"] == "review_panel" and node.get("agents") and entry["status"] == "waiting_human"
                and (entry["error"] or "").startswith(workflow_status.LEGACY_REVIEW_EXCLUSION)
                and entry["task_id"] is None and not entry["cursor"] and entry["review_receipts"] is None
                and not json.loads(entry["members"]) and not json.loads(entry["votes"]))

    def entry_members(self, db, wid, node):
        members = list(node["agents"])
        if node["mode"] == "review_panel":
            # Ignore exclude_previous_writer in saved panels, including old run snapshots.
            reviewer = node.get("route_agent") if node.get("route_policy") == "reviewer" else None
            if reviewer in members:
                members.remove(reviewer)
                members.append(reviewer)
        elif node.get("exclude_previous_writer"):
            writers = self.previous_writers(db, wid)
            members = [pid for pid in members if pid not in writers]
        if not members and node["mode"] != "human":
            return [], "当前步骤没有可用执行席位，请检查步骤分工"
        return members, None

    @staticmethod
    def entry_inputs(db, wid, refs, previous, followup):
        # One indexed lookup per requested output, in a single SQL statement.
        # A follow-up also needs the latest completed visit of every other block.
        if followup:
            source = ("SELECT max(id) FROM workflow_entries WHERE workflow_run_id=? "
                      "AND status='completed' GROUP BY node_id")
            params = (wid,)
        elif refs:
            source = ("SELECT (SELECT max(id) FROM workflow_entries WHERE workflow_run_id=? "
                      "AND node_id=i.value AND status='completed') FROM json_each(?) i")
            params = (wid, packed(refs))
        else:
            source, params = "", ()
        if not source and not previous:
            return []
        if previous:
            source += (" UNION ALL " if source else "") + "SELECT ?"
            params += (previous,)
        records = {r["id"]: r for r in db.execute(
            "SELECT id,node_id,event_id,result,outcome,edge_id,route_actor,route_reason,handoff,proposal_version,proposal,merge_review "
            f"FROM workflow_entries WHERE id IN ({source}) ORDER BY id", params)}
        latest = {r["node_id"]: r["id"] for r in records.values()}
        if followup:
            refs = dict.fromkeys([*refs, *latest])
        selected = [latest[ref] for ref in refs if ref in latest]
        implicit = previous if previous and previous not in selected else None
        if implicit:
            selected.append(implicit)
        inputs = []
        for eid in selected:
            record = records[eid]
            item = dict(node_id=record["node_id"], entry_id=eid, text=record["result"], outcome=record["outcome"])
            if summary := workflow_merge.handoff(record):
                item["merge_summary"] = summary
            if record["proposal_version"] > 1 and record["proposal"]:
                item["proposal"] = record["proposal"]
            if eid != implicit:
                item["event_id"] = record["event_id"]
            if eid == previous:
                item.update({k: record[k] for k in ("edge_id", "route_actor", "route_reason", "handoff") if record[k]})
            elif record["route_actor"] == "user" and record["handoff"]:
                # A manual gate has no message body with the user's acceptance criteria.
                item.update(route_actor="user", handoff=record["handoff"])
            inputs.append(item)
        return inputs

    def enter(self, db, wid, nid, previous, *, followup=False, paused_inputs=None):
        run = db.execute("SELECT r.*,s.id AS workflow_id FROM workflow_runs r JOIN workflow_sessions s USING(room_id) "
                         "WHERE r.id=?", (wid,)).fetchone()
        snap = json.loads(run["snapshot"])
        if nid is None:
            db.execute("UPDATE workflow_runs SET status='waiting_human',error='出口配置为暂停' WHERE id=?", (wid,))
            return
        node = snap["nodes"][nid]
        if node["mode"] == "end":
            db.execute("UPDATE workflow_runs SET status='completed',error=NULL WHERE id=?", (wid,))
            db.execute("UPDATE rooms SET phase='done' WHERE id=?", (run["room_id"],))
            completion.workflow(db, run, snap, previous)
            return
        members, blocked = self.entry_members(db, wid, node)
        inputs = self.entry_inputs(db, wid, node["inputs"], previous, followup)
        if paused_inputs is not None:
            explicit = {item["entry_id"] for item in inputs}
            inputs.extend(item for item in paused_inputs if item["entry_id"] not in explicit)
        eid = db.execute("INSERT INTO workflow_entries(workflow_run_id,node_id,status,members,inputs,proposal) VALUES(?,?,'running',?,?,?)",
                         (wid, nid, packed(members), packed(inputs), node["task"] or node["prompt"])).lastrowid
        db.execute("UPDATE workflow_runs SET current_entry_id=?,status='running',error=NULL WHERE id=?", (eid, wid))
        db.execute("UPDATE rooms SET phase='workflow' WHERE id=?", (run["room_id"],))
        self.event(db, run["room_id"], f"进入步骤「{node.get('name') or nid}」· 执行 #{eid}")
        if blocked:
            self.wait_human(db, eid, blocked)
        elif node["mode"] == "human":
            self.wait_human(db, eid, "等待人工确认")
        elif paused_inputs is not None:
            self.wait_human(db, eid, workflow_status.DRAFT_READY)
        else:
            self.enqueue(db, eid)

    @staticmethod
    def context(db, eid):
        entry = db.execute("SELECT * FROM workflow_entries WHERE id=?", (eid,)).fetchone()
        run = db.execute("SELECT r.*,s.id AS workflow_id FROM workflow_runs r JOIN workflow_sessions s USING(room_id) "
                         "WHERE r.id=?", (entry["workflow_run_id"],)).fetchone()
        snap = json.loads(run["snapshot"])
        node = snap["nodes"][entry["node_id"]]
        # A substitute owns this visit only. Keep the locked graph intact for a
        # later re-entry or restart, and never expose its connection profile.
        members = json.loads(entry["members"])
        if set(members) - set(node["agents"]):
            for seat, original, profile in db.execute("SELECT seat,original,profile FROM workflow_replacements WHERE entry_id=?", (eid,)):
                if seat in members:
                    snap["agents"][node["id"]][seat] = dict(json.loads(profile), original=original)
        choices = routing.routes(snap, node)
        # Old snapshots have no reviewer policy and retain their original voting rules.
        reviewing = entry["review_receipts"] is not None
        delegated = node.get("route_policy") == "reviewer" and bool(node.get("route_agent"))
        if reviewing:
            choices = routing.business_routes(node, choices)
            members = [node["route_agent"]]
            node = dict(node, mode="review_panel", outputs=list(dict.fromkeys(c["outcome"] for c in choices)))
        node = dict(node, agents=members, _routes=choices, _reviewing=reviewing,
                    _collect=delegated and not reviewing, _can_finish_review=node["mode"] == "review_panel"
                    and any(c["terminal"] and c["outcome"] != "changes_requested" for c in choices))
        if node.get("route_policy") == "designated":
            for seat in members:
                if snap["agents"][node["id"]][seat].get("original") == node["route_agent"]:
                    node["route_agent"] = seat
                    break
        return entry, run, snap, node

    def begin_review(self, db, entry, node):
        expected = [pid for pid in node["agents"]
                    if node["mode"] != "review_panel" or pid != node["route_agent"]]
        if [v["agent"] for v in json.loads(entry["votes"])] != expected:
            self.wait_human(db, entry["id"], "执行回执与本次席位不一致，尚未派发审查")
            return
        # NULL = executing. Even an empty list is a durable handoff to a sole reviewer.
        if db.execute("UPDATE workflow_entries SET review_receipts=votes,votes='[]',cursor=0,task_id=NULL,"
                      "corrections=0 WHERE id=? AND review_receipts IS NULL", (entry["id"],)).rowcount:
            self.enqueue(db, entry["id"])

    def enqueue(self, db, eid, *, retry=False):
        from backend.framework import enqueue, latest
        entry, run, snap, node = self.context(db, eid)
        parallel = node["mode"] == "worktree"
        members = node["agents"]
        if (node["_collect"] and node["mode"] == "review_panel"
                and members[entry["cursor"]] == node["route_agent"]):
            self.begin_review(db, entry, node)
            return
        prior = {}
        if parallel:
            prior = self.parallel_tasks(db, eid)
            members = [pid for pid in members if pid not in prior or prior[pid]["status"] != "succeeded"]
        else:
            members = [members[entry["cursor"]]]
        present = {row[0] for row in db.execute(
            "SELECT id FROM chat_participants WHERE room_id=? AND removed=0", (run["room_id"],))}
        missing = ["@" + pid for pid in members if pid not in present]
        if missing:
            self.wait_human(db, eid, workflow_status.SEAT_REMOVED + "、".join(missing))
            return
        if parallel and not entry["base_commit"]:
            root = Path(snap["project_path"])
            try:
                baseline = worktree_runs.snapshot(self.s.root, root, run["room_id"])
            except (OSError, ValueError, TimeoutExpired) as exc:
                self.wait_human(db, eid, f"并行实现无法创建本地快照：{exc}")
                return
            db.execute("UPDATE workflow_entries SET base_commit=? WHERE id=?", (baseline, eid))
            base = baseline.rsplit(":", 1)[-1]
            workflow_merge.save(db, eid, dict(state="working", base=base, current=base,
                                              agent=node.get("merge_agent") or members[0]))
            self.event(db, run["room_id"], f"并行实现开始 · 初始快照 #{base[:10]}")
        elif parallel and members and entry["base_commit"].startswith("local:"):
            try:
                if not workflow_merge.Merge(self, db, eid).start():
                    return
            except workflow_merge.FAILURES as exc:
                self.wait_human(db, eid, f"恢复前快照核对失败：{exc}")
                return
        db.execute("UPDATE workflow_entries SET status='running',error=NULL WHERE id=?", (eid,))
        db.execute("UPDATE rooms SET phase='workflow' WHERE id=?", (run["room_id"],))
        refs = list(dict.fromkeys(m["id"] for m in snap["input"]["messages"] + node["message_inputs"]))
        for pid in members:
            role = "worktree" if parallel else "single" if node["mode"] == "single" else "review"
            stage = "审查选线" if node["_reviewing"] else f"第 {entry['round_no']} 轮"
            source = self.event(db, run["room_id"], f"步骤「{node.get('name') or node['id']}」→ @{pid} · {stage}", refs=refs)
            previous = prior[pid]["id"] if pid in prior else entry["task_id"]
            owner = snap["agents"][node["id"]][pid].get("original")
            params = {"_original_seat": owner} if owner else {}
            if node["_reviewing"]:
                params["_route_review"] = True
            task = enqueue(db, run["room_id"], pid, role, source, latest(db, run["room_id"]), retry=previous if retry else None,
                           params=params or None)
            db.execute("UPDATE runs SET workflow_entry_id=? WHERE id=?", (eid, task))
            if not parallel:
                db.execute("UPDATE workflow_entries SET task_id=? WHERE id=?", (task, eid))
        if parallel and not members:
            self.join_parallel(db, eid)

    @staticmethod
    def parallel_tasks(db, eid):
        return {r["participant_id"]: r for r in db.execute(
            "SELECT id,participant_id,role,status,error,json_extract(params,'$._tip') AS tip FROM runs "
            "WHERE id IN (SELECT max(id) FROM runs WHERE workflow_entry_id=? AND role='worktree' GROUP BY participant_id) "
            "AND participant_id IN (SELECT value FROM workflow_entries e,json_each(e.members) WHERE e.id=?)", (eid, eid))}

    @staticmethod
    def worktree_jobs(node, owners):
        overrides = node.get("agent_overrides", {})
        jobs = [overrides.get(owner, {}) for owner in owners]
        explicit = any(job.get(key, "").strip() for job in jobs for key in ("task", "role_card"))
        return jobs, explicit

    @classmethod
    def worktree_brief(cls, node, profiles, pid):
        # Use this visit's order after exclusions. A replacement keeps its predecessor's slot.
        seats = node["agents"]
        lines = [f"并行分工 · 你是第 {seats.index(pid) + 1}/{len(seats)} 席 @{pid}。"]
        if len(seats) == 1:
            return lines[0]
        jobs, explicit = cls.worktree_jobs(node, (profiles[seat].get("original", seat) for seat in seats))
        lines.append("优先遵守用户要求、步骤任务、角色卡和上游已约定的分工。未具名的 A/B 席按顺序对应。")
        if not explicit:
            lines.append("仅在没有明确分工时采用以下默认分工。")
        defaults = (WORKTREE_AREAS[0] + "，只改实现、公共配置" + ("和文档" if len(seats) == 2 else ""),
                    WORKTREE_AREAS[1] + "，只改测试文件", WORKTREE_AREAS[2] + "，只改说明文件")
        for i, (seat, job) in enumerate(zip(seats, jobs)):
            if not explicit:
                task = defaults[i] if i < len(defaults) else "只读核查风险，提交建议"
            elif text := job.get("task", "").strip():
                task = "见本席位分工" if seat == pid else excerpt(" ".join(text.split()), 240)
            else:
                task = "按本席角色卡执行" if job.get("role_card", "").strip() else "只补未分配部分，边界不清时只读核查"
            lines.append(f"{i + 1}. @{seat} · {task}")
        lines.append("工作树相互隔离，看不到其他席位的改动。不要修改同一文件，也不要代写其他席位的任务。"
                     "涉及新接口的部分留待合并后联调，列出待验证项。")
        return "\n".join(lines)

    @classmethod
    def review_brief(cls, db, entry, snap, panel, pid, inputs):
        # A delegated decision runs with a singleton agents list. Count the whole
        # visit, including an external decision maker but never counting a seat twice.
        reviewers = json.loads(entry["members"])
        if panel.get("route_policy") == "reviewer" and (decider := panel.get("route_agent")):
            if decider not in reviewers:
                reviewers.append(decider)
        if len(reviewers) < 2:
            return ""
        lines = ["本轮审查席位 " + "、".join("@" + seat for seat in reviewers) + f"。你是 @{pid}。",
                 "用户、步骤任务、角色卡或席位分工另有安排时，以明确要求为准。否则优先交叉审查，"
                 "重点核对其他席位负责的分区。共同改动、跨区接口和归属不清的部分也要核对，避免遗漏。"]
        # Show only the most recent linked implementation. Never infer past jobs
        # from an edited draft or disclose another seat's private role card.
        for item in sorted(inputs, key=lambda i: i["entry_id"], reverse=True):
            eid = item["entry_id"]
            source = snap.get("entry_history", {}).get(str(eid)) or snap["nodes"].get(item["node_id"])
            if not source or source["mode"] not in ("worktree", "single"):
                continue
            if source["mode"] != "worktree" or "agents" not in source:
                break
            seats = db.execute(
                "SELECT m.value,coalesce(r.original,m.value) FROM workflow_entries e JOIN json_each(e.members) m "
                "LEFT JOIN workflow_replacements r ON r.entry_id=e.id AND r.seat=m.value WHERE e.id=? ORDER BY m.key",
                (eid,)).fetchall()
            if len(seats) < 2:
                break
            jobs, explicit = cls.worktree_jobs(source, (owner for _, owner in seats))
            label = "上游实现分工" if explicit else "上游默认分工"
            lines.append(label + "仅供参考，以实际交接和改动为准。")
            for i, ((seat, _), job) in enumerate(zip(seats, jobs)):
                area = excerpt(" ".join(job.get("task", "").split()), 240) or "见交接回执"
                if not explicit:
                    area = WORKTREE_AREAS[i] if i < len(WORKTREE_AREAS) else "只读核查风险"
                lines.append(f"@{seat} · {area}")
            break
        return "\n".join(lines)

    def current_task(self, db, entry, node, task):
        if task["role"] == "single" and node["mode"] == "worktree":
            review = workflow_merge.read(entry)
            return (review.get("state") == "reviewing" and review.get("task_id") == task["id"]
                    and review["agent"] == task["participant_id"] and entry["task_id"] == task["id"])
        if node["_reviewing"] and task["participant_id"] != node["route_agent"]:
            return False
        if node["mode"] == "worktree":
            current = db.execute("SELECT max(id) FROM runs WHERE workflow_entry_id=? AND participant_id=?",
                                 (entry["id"], task["participant_id"])).fetchone()
            return current[0] == task["id"] and task["participant_id"] in json.loads(entry["members"])
        return entry["task_id"] == task["id"]

    @staticmethod
    def stale_discussion(db, task, entry, node):
        # All rounds reuse the same entry. Check the persisted dispatch even on recovery.
        return node["mode"] == "round_robin" and (entry["task_id"] != task["id"] or not db.execute(
            "SELECT 1 FROM runs WHERE id=? AND json_extract(effective_params,'$.workflow_proposal_version')=?",
            (task["id"], entry["proposal_version"])).fetchone())

    def session_routes(self, db, source):
        route = source["route"]
        runner = source["runner"]
        if source["kind"] not in ("cli", "local_profile") or runner not in ("gpt", "claude", "gemini"):
            return route, route
        account = source.get("account_id")
        if account not in (None, runner):
            return route, route
        default = db.execute("SELECT mode,config_dir FROM auth_accounts WHERE id=? AND runner=?", (runner, runner)).fetchone()
        if not default or default["mode"] != "default" or default["config_dir"]:
            return route, route
        alias = route.split("|")
        alias[2] = "" if account else runner
        return route, "|".join(alias)

    def claim(self, db, row):
        from backend.deliveries import workflow_inputs, workflow_pending, workflow_statement
        from backend.framework import tagged
        entry, flow, snap, node = self.context(db, row["workflow_entry_id"])
        if flow["status"] != "running" or flow["current_entry_id"] != entry["id"] or not self.current_task(db, entry, node, row):
            raise ApiError(409, "工作流派发已经失效")
        pid = row["participant_id"]
        saved = snap["agents"][node["id"]][pid]
        opts, source = copy.deepcopy(saved["options"]), copy.deepcopy(saved["source"])
        room = self.s.find(db, row["room_id"])
        opts.pop("native_permissions", None)
        if permission := native_modes.effective(db, room, pid, source):
            opts["native_permissions"] = permission
        opts["permissions"] = "native"
        opts["workflow_step"] = True
        opts.pop("tools", None)
        # The first seat using an Agent in a block continues its main chat.
        worktree = row["role"] == "worktree"
        merge = workflow_merge.read(entry) if row["role"] == "single" and node["mode"] == "worktree" else None
        workspace = snap["project_path"]
        agent = source["agent_id"]
        primary = next((member for member in json.loads(entry["members"])
                        if snap["agents"][node["id"]][member]["source"]["agent_id"] == agent), pid)
        if merge:
            folder = worktree_runs.worktree_path(self.s.root, row["room_id"], merge["key"])
            if (not folder.is_dir() or folder.resolve() != folder.absolute() or str(folder) != row["worktree"]
                    or json.loads(row["params"]).get("_merge_key") != merge["key"]):
                raise ApiError(409, "合并工作树已变化，请核对合并记录")
            workspace = str(folder)
            scope = "r.workflow_entry_id=? AND r.participant_id=? AND json_extract(r.params,'$._merge_key')=?"
            key = (entry["id"], pid, merge["key"])
        elif worktree:
            scope = "r.workflow_entry_id=? AND r.participant_id=? AND r.role='worktree'"
            key = (entry["id"], pid)
        elif pid != primary:
            scope = ("r.role!='worktree' AND r.participant_id=? AND json_extract(w.snapshot,'$.project_path')=? "
                     "AND (json_extract(r.params,'$._workflow_session')='extra' OR "
                     "(json_extract(r.params,'$._workflow_session') IS NULL AND r.workflow_entry_id=?))")
            key = (pid, snap["project_path"], entry["id"])
        else:
            scope = ("r.role!='worktree' AND json_extract(w.snapshot,'$.project_path')=? "
                     "AND coalesce(json_extract(r.params,'$._workflow_session'),'main')='main'")
            key = (snap["project_path"],)
        route, equivalent = self.session_routes(db, source)
        previous = db.execute(
            "SELECT c.id,s.native FROM runs r JOIN chats c ON c.id=r.chat_id "
            "JOIN workflow_entries e ON e.id=r.workflow_entry_id JOIN workflow_runs w ON w.id=e.workflow_run_id "
            "LEFT JOIN session_routes s ON s.binding_id=c.id AND s.route IN (?,?) "
            "WHERE r.room_id=? AND r.agent_id=? AND " + scope +
            " ORDER BY (s.native IS NOT NULL) DESC,r.id DESC,"
            "coalesce(s.route=json_extract(r.params,'$._workflow_route'),0) DESC,coalesce(s.route=?,0) DESC LIMIT 1",
            (route, equivalent, row["room_id"], agent, *key, route)).fetchone()
        native = previous["native"] if previous else None
        marker = "[workbench-turn:" + uuid.uuid4().hex + "]" if previous else None
        if previous:
            bind = previous["id"]
        else:
            title = f"工作流 #{flow['workflow_id']}"
            if merge:
                title += f" · 合并核对 {entry['id']}"
            if worktree:
                title += f" · 工作树 {entry['id']}"
            name = title
            suffix = 1
            while db.execute("SELECT 1 FROM chats WHERE room_id=? AND actor=? AND name=?", (row["room_id"], pid, name)).fetchone():
                suffix += 1
                name = f"{title} ({suffix})"
            bind = db.execute("INSERT INTO chats(room_id,actor,name,active) VALUES(?,?,?,0)",
                              (row["room_id"], pid, name)).lastrowid
        current = db.execute("SELECT role_prompt FROM agents WHERE id=?", (agent,)).fetchone()
        if current is not None:
            opts["role_prompt"] = current[0]
        owner = saved.get("original", pid)
        assignment = node.get("agent_overrides", {}).get(owner, {})
        original = snap["nodes"][node["id"]]
        if node["_reviewing"] and original["mode"] != "review_panel":
            assignment = {}
        card = assignment.get("role_card", "")
        use_default = not card.strip()
        if use_default:
            card = default_card(node)
        discussion = node["mode"] in ("round_robin", "review_panel")
        prior = None
        if native:
            prior = db.execute(
                "SELECT r.id,r.workflow_entry_id,r.cutoff,r.supplement_ids,r.effective_params "
                "FROM runs r JOIN workflow_entries w ON w.id=r.workflow_entry_id "
                "WHERE w.workflow_run_id=? AND r.chat_id=? AND r.participant_id=? AND r.status='succeeded' AND r.marker='workflow' "
                "AND json_extract(r.params,'$._discussion_native')=? "
                "AND json_extract(r.params,'$._discussion_route') IN (?,?) ORDER BY r.id DESC LIMIT 1",
                (flow["id"], bind, pid, native, route, equivalent)).fetchone()
        seen = prior if prior and discussion and not node["_reviewing"] and prior["workflow_entry_id"] == entry["id"] else None
        last_task = seen["id"] if seen else 0
        opts["stage_role_card"] = card
        opts["role_in_chat"] = saved["member"].get("role_in_chat", "")
        if node["_reviewing"] or node.get("route_policy") != "reviewer":
            opts["workflow_routes"] = node["_routes"]
        opts["workflow_route_mode"] = node["mode"]
        duty = "只负责核验回执和选线，原任务仅供核对" if node["_reviewing"] else "只履行本步骤任务"
        parts = [f"工作流 #{flow['workflow_id']}，步骤 {node['id']}，{duty}。"]
        old = json.loads(prior["effective_params"] or "{}") if prior else {}
        parts.extend(role_updates(opts, old))
        coding = not node["_reviewing"] and node.get("module") in IMPLEMENTATION_MODULES
        project_sync.append_instructions(parts, db, room["project_id"], Path(snap["project_path"]),
                                         opts, old, coding=coding)
        if not seen or card != old.get("stage_role_card"):
            if prior and old.get("stage_role_card") != card:
                parts.append("此前步骤的阶段角色卡已结束。")
            priority = "本块默认，优先于全局卡，服从用户要求、步骤任务和明确分工" if use_default else "本次优先于全局卡"
            parts.append(f"本块 @{pid} 的阶段角色卡（{priority}）\n{card}")
        if owner != pid and not seen:
            parts.append(f"本块由你接替 @{owner}。先核对上次保留的改动和调用结果，继续未完成部分，避免重复写入。")
        if not seen:
            inputs = workflow_inputs(db, entry, prior, pid, native, bind, (route, equivalent))
            parts.extend([
                 "步骤名称：" + (node.get("name") or node["id"]),
                 ("验收要求\n" if node["_reviewing"] else "模块说明\n") + node["prompt"] if node["prompt"] else "",
                 ("待核对的任务\n" if node["_reviewing"] else "步骤任务\n") + node["task"] if node["task"] and node["task"] != node["prompt"] else "",
                 "本席位分工\n" + task_text if (task_text := assignment.get("task")) else "",
                 self.worktree_brief(node, snap["agents"][node["id"]], pid) if worktree else "",
                 self.review_brief(db, entry, snap, original, pid, inputs) if original["mode"] == "review_panel" else "",
                 "本次运行输入\n" + packed(snap["input"]) if not prior else "",
                 "本节点引用的公开消息\n" + packed(node["message_inputs"]) if node["message_inputs"] else "",
                 "显式输入及本次交接\n" + packed(inputs),
                 "本轮方案\n" + entry["proposal"] if node["mode"] == "round_robin" and entry["proposal_version"] > 1 else "",
                 HISTORY_INSTRUCTION if not prior else ""])
        if node["mode"] == "single" and len(node["agents"]) > 1:
            order = " → ".join("@" + seat for seat in node["agents"])
            parts.append(f"顺序接力 {entry['cursor'] + 1}/{len(node['agents'])} · {order}。"
                         "各席共用项目目录。先核对前序成果，按本席分工接续，不要重复已完成的操作。"
                         "交接时写明修改位置、验证结果和待办事项。")
            for report in json.loads(entry["votes"]):
                parts.append(f"@{report['agent']} 回执 [#{report['event_id']}]\n" + workflow_statement(report["text"]))
        elif node["_reviewing"]:
            parts.append("对照原任务和实际产物核验各席回执。意见冲突时说明采信依据，独立选择一条去向。勿重做原任务或修改项目。")
            if original["mode"] == "round_robin" and entry["proposal_version"] > 1:
                parts.append(f"达成共识的方案 v{entry['proposal_version']}\n{entry['proposal']}")
            if entry["merge_commit"]:
                parts.append("已合并并写回本地项目，工作台合并记录 " + entry["merge_commit"])
                if summary := workflow_merge.handoff(entry):
                    parts.append(summary)
            for report in json.loads(entry["review_receipts"]):
                link = f" [#{report['event_id']}]" if report.get("event_id") else ""
                parts.append(f"@{report['agent']} 回执{link}\n" + workflow_statement(report["text"]))
        elif discussion:
            statements = db.execute(
                "SELECT e.id,r.participant_id,e.text FROM events e JOIN runs r ON r.id=e.run_id "
                "WHERE r.workflow_entry_id=? AND r.id>? AND r.participant_id!=? AND e.event_type='workflow_result' "
                "AND e.visibility='public' AND r.status='succeeded' AND r.marker='workflow' ORDER BY e.id",
                (entry["id"], last_task, pid))
            known = entry["proposal"] if not seen and entry["proposal_version"] > 1 else ""
            parts.extend(f"@{author} [#{seq}]\n{workflow_statement(body, known)}" for seq, author, body in statements)
        supplement_cursor = prior["cutoff"] if prior else snap["input_cutoff"]
        side_replies = db.execute(
            "SELECT id,actor,text FROM events WHERE room_id=? AND id>? AND id<=? AND actor!=? "
            "AND visibility!='private' AND event_type IN ('direct','published') AND kind IN ('message','published') "
            "ORDER BY id", (row["room_id"], supplement_cursor, row["cutoff"], pid))
        parts.extend(f"公开补充 @{author} [#{seq}]\n{body}" for seq, author, body in side_replies)
        if node["_can_finish_review"]:
            steps = [f"{r['node_id']} #{r['event_id']} {r['outcome']}" for r in db.execute(
                "SELECT node_id,event_id,outcome FROM workflow_entries WHERE id IN (SELECT max(id) FROM workflow_entries "
                "WHERE workflow_run_id=? AND status='completed' AND event_id IS NOT NULL GROUP BY node_id) ORDER BY id",
                (flow["id"],))]
            parts.append("各块最近结果（考虑结束全流程时须核对，可按编号回读）。\n" + "\n".join(steps))
        if not seen:
            if original["mode"] != "round_robin" and original.get("module") != "inspect":
                parts.append(VERIFICATION_HINT)
            parts.append(self.result_instruction(node))
        elif node["mode"] == "round_robin":
            parts.append(f"方案 v{entry['proposal_version']} 已按发言顺序合并上一轮修订。"
                         "无实质分歧用 agree，否则用 refine 并在 proposal 写明修订正文。沿用 WORKFLOW_RESULT 格式，无需填写版本号。")
        prompt = "\n\n".join(filter(None, parts))
        if worktree and (snapshot := workflow_merge.read(entry)):
            prompt += (f"\n本次实现初始快照 #{snapshot['base']}，开始时主目录 #{snapshot['current']}。"
                       "开始前核对本席工作树基线，结束前检查自己的差异并报告风险。工作台会复核主目录并派发合并。")
            if snapshot.get("explanation"):
                prompt += "\n恢复前核对意见：" + snapshot["explanation"]
        receipts = [json.loads(r[0]) for r in db.execute(
            "SELECT c.receipt FROM workflow_calls c JOIN runs t ON t.id=c.task_id WHERE c.entry_id=? "
            "AND (c.status!='completed' OR t.status!='succeeded' OR t.marker IS NOT 'workflow') "
            "AND c.task_id>? AND (?=0 OR coalesce(json_extract(t.params,'$._original_seat'),t.participant_id)=?) "
            "ORDER BY c.task_id,c.call_id", (entry["id"], last_task, node["mode"] == "worktree", owner))]
        if receipts:
            prompt += "\n本步骤已有工具调用。先核对未收到结束回执的调用、文件和实际结果，再继续未完成的工作；已生效的操作不要重做。\n" + packed(receipts)
        if row["retry_of"]:
            if node["mode"] == "worktree":
                prompt += "\n继续本席位原工作树中的任务。先核对已经保留的改动。"
            elif entry["result"] and not db.execute(
                    "SELECT 1 FROM events e JOIN runs r ON r.id=e.run_id WHERE e.id=? AND r.marker='workflow'",
                    (entry["event_id"],)).fetchone():
                previous = workflow_statement(entry["result"]) if node["mode"] == "round_robin" else entry["result"]
                prompt += "\n本步骤上次停点\n" + previous
        deliveries.keep_latest(db, row["room_id"], snap["input_cutoff"])
        owed = [m["id"] for m in workflow_pending(db, flow["id"]) if (pid in m["targets"] or owner in m["targets"])
                and m["node_id"] == node["id"]] if prior and not seen else []
        supplements = list(db.execute("SELECT id,text,event_type,refs FROM events WHERE room_id=? AND superseded_by IS NULL AND "
                                      "((id>? AND id NOT IN (SELECT value FROM json_each(?))) "
                                      "OR id IN (SELECT value FROM json_each(?))) AND "
                                      "((visibility='public' AND event_type IN ('user_interjection','workflow_followup','user_note','question_answer')) "
                                      "OR (event_type='workflow_seat_note' AND visibility!='private' AND ? IN (SELECT value FROM json_each(targets)))) "
                                      "ORDER BY id", (row["room_id"], supplement_cursor, prior["supplement_ids"] if prior else "[]", packed(owed), pid)))
        if supplements:
            prompt += "\n运行期间用户补充"
            for m in supplements:
                if m["event_type"] == "workflow_followup":
                    prompt += f"\n接续任务 #{m['id']}（结合已交付的结果处理）：{m['text']}"
                else:
                    prompt += f"\n[user][#{m['id']}] {m['text']}"
                for ref in json.loads(m["refs"] or "[]"):
                    quoted = db.execute("SELECT text FROM events WHERE room_id=? AND id=? AND visibility!='private'",
                                        (row["room_id"], ref)).fetchone()
                    if quoted:
                        prompt += f"\n引用 #{ref}：{quoted[0]}"
        if merge:
            from backend import coordination
            opts.pop("workflow_routes", None)
            opts["stage_role_card"] = "负责合并核对，保留双方意图。"
            reports = [f"@{v['agent']}：" + workflow_statement(v["text"])[:1200] for v in json.loads(entry["votes"])]
            prompt = workflow_merge.prompt(merge, node, snap["input"], reports,
                                           collaboration=coordination.settings(db, row["room_id"])[0])
            if receipts:
                prompt += "\n先核对未完成的工具调用：" + packed(receipts)
            marker = marker or "[workbench-turn:" + uuid.uuid4().hex + "]"
        if marker:
            prompt += "\n" + marker
            db.execute("UPDATE runs SET params=json_set(params,'$._workflow_turn',?,'$._workflow_route',?) WHERE id=?",
                       (marker, route, row["id"]))
        db.execute("UPDATE runs SET params=json_set(params,'$._workflow_session',?) WHERE id=?",
                   ("merge" if merge else "main" if pid == primary else "extra", row["id"]))
        effective = opts
        if node["mode"] == "round_robin":
            effective = dict(opts, workflow_proposal_version=entry["proposal_version"])
        db.execute("UPDATE runs SET status='running',chat_id=?,prompt=?,agent_id=?,model_requested=?,effort_requested=?,native_client=?,"
                   "effective_params=?,dispatched_ms=? WHERE id=?",
                   (bind, prompt, source["agent_id"], opts.get("model"), opts.get("effort"), saved["adapter"],
                    packed(effective), time.time_ns() // 1_000_000, row["id"]))
        db.execute("UPDATE projects SET writer_chat=? WHERE id=?", (row["room_id"], snap["project_id"]))
        tagged(db, row["room_id"], "progress", pid, ("已派发合并核对「" if merge else "已派发工作流步骤「") + (node.get("name") or node["id"]) + "」",
               event_type="member_status", run_id=row["id"])
        return dict(row, chat_id=bind, source=source, settings=opts, native_client=saved["adapter"],
                    discussion_delta=bool(prior), review_can_finish=node["_can_finish_review"],
                    workflow_skills=snap["skill_injections"], workflow_workspace=workspace, workflow_turn=marker,
                    workflow_base=entry["base_commit"] if worktree else None, workflow_seat_owner=owner,
                    supplement_ids=packed([m["id"] for m in supplements])), prompt, native

    def result_instruction(self, node):
        if node.get("route_policy") == "reviewer" and not node.get("_reviewing"):
            if node["mode"] == "round_robin":
                return ("只讨论方案，不选线。无方案先提可验收的主张，评议时引用消息编号，只补充新证据或修订。无实质分歧用 agree 并简述依据，"
                        '否则用 refine。版本号由工作台记录，无需填写。最后一行示例 [[WORKFLOW_RESULT {"outcome":"agree"}]]。'
                        '修订时将其中的 JSON 换成 {"outcome":"refine","proposal":"具体修订正文"}。')
            if node.get("_collect"):
                return (f"本次只交回执，由 @{node['route_agent']} 统一选线。正文列出实际结果、证据位置、阻塞和未验证项。"
                        '有缺陷给复现条件。completed 仅表示本次发言完成。最后一行 [[WORKFLOW_RESULT {"outcome":"completed"}]]。')
            route = node["_routes"][0]
            instruction = ("唯一去向将自动交接。说明完成依据，交接产物或改动位置、验证结果和遗留问题。最后一行 [[WORKFLOW_RESULT " +
                           packed(dict(outcome=route["outcome"])) + "]]。")
            return instruction + (completion.INSTRUCTION if node["_can_finish_review"] else "")
        example = dict(outcome="<选择一个合法出口>")
        allowed = (["agree", "refine"] + [k for k in node["outputs"] if k not in ("consensus", "round_limit")]
                   if node["mode"] == "round_robin" else node["outputs"])
        instruction = ("正文报告证据，最后一行格式为 [[WORKFLOW_RESULT " + packed(example) +
                       "]]。替换占位符，合法 outcome：" + packed(allowed) + "。不得执行别的阶段。")
        instruction += ("\n本块去向 " + packed(node["_routes"]) +
                        "\n按条件只选一条线。同一出口有多个目标时必须在结果中写 edge_id，"
                        "reason 写选择依据，handoff 写下一步要做什么、如何验收。若已用 workflow_select_route 选路则无需再写标记，"
                        "可用 workflow_list_routes 查看。选择只在本次任务正常结束后计入。")
        if node.get("route_policy") == "manual":
            instruction += "本次选择仅作建议，最终去向由用户确定。"
        elif any(r["edge_id"] is None for r in node["_routes"]):
            instruction += "未编号的暂停出口请在末行按 outcome 提交。"
        if node.get("route_policy") == "designated":
            instruction += f"本块由 @{node['route_agent']} 选线，其他成员提交建议。"
        elif node.get("route_policy") == "majority":
            instruction += "按具体连线计票，须过半。"
        elif node.get("route_policy") == "consensus":
            instruction += "全员选择同一条线才推进。"
        if node["mode"] == "round_robin":
            return instruction + "无方案先提可验收的主张，评议时引用消息编号，只补充新证据或修订。方向一致用 agree 选择 consensus 的连线。有实质分歧用 refine，proposal 写清具体修订，不重复正文，不选线。无需填写版本号。round_limit 由系统触发。"
        if node["mode"] == "review_panel":
            instruction += ("逐项说明本阶段验收依据，区分阻塞缺陷与可选建议。返修时给复现条件和预期结果。"
                            "非结束连线只交接下一步，不提交完成报告。")
            if "stage_passed" in node["outputs"]:
                instruction += ("本阶段达标且仍有后续任务时选 stage_passed，交接已完成项、下一阶段范围和验收标准。"
                                "只有本阶段存在需修复的问题才打回。")
            if node.get("route_policy", "auto") == "auto":
                instruction += "所有审查席位选完同一条线后才自动推进。"
            if node["_can_finish_review"]:
                instruction += completion.INSTRUCTION
            return instruction
        return instruction + "说明本块的完成依据、验证结果、遗留问题和未验证范围。"

    def correction(self, db, task, reply):
        entry, _, _, node = self.context(db, task["workflow_entry_id"])
        if task["role"] == "single" and node["mode"] == "worktree":
            return None
        if self.stale_discussion(db, task, entry, node):
            return None
        if reply.strip().endswith("[[ASK_USER]]") and task.get("settings", {}).get("ask_user"):
            return None
        pending = [json.loads(r[0]) for r in db.execute(
            "SELECT receipt FROM workflow_calls WHERE entry_id=? AND task_id=? AND status='started'",
            (entry["id"], task["id"]))]
        if pending and db.execute("UPDATE runs SET params=json_set(params,'$._checking_tools',1) WHERE id=? "
                                  "AND json_extract(params,'$._checking_tools') IS NULL", (task["id"],)).rowcount:
            return ("下列调用没有结束回执。请先核对工具记录或实际文件，仅补做未生效的工作，再报告结果。\n" +
                    packed(pending) + "\n" + self.result_instruction(node))
        try:
            result(reply, node, entry)
            return None
        except ValueError as exc:
            params = json.loads(db.execute("SELECT params FROM runs WHERE id=?", (task["id"],)).fetchone()[0])
            if params.get("_workflow_corrected"):
                return None
            params["_workflow_corrected"] = True
            db.execute("UPDATE runs SET params=? WHERE id=?", (packed(params), task["id"]))
            db.execute("UPDATE workflow_entries SET corrections=corrections+1 WHERE id=?", (entry["id"],))
            self.event(db, task["room_id"], "结果格式纠偏一次：" + str(exc), run_id=task["id"])
            fix = "只补充本次回执正文和结果标记" if node["_collect"] else "只补充本次结果标记"
            return str(exc) + "。" + fix + "，不重复执行工具或写文件。" + self.result_instruction(node)

    def tool(self, db, task, receipt):
        eid = task["workflow_entry_id"]
        old = db.execute("SELECT status FROM workflow_calls WHERE entry_id=? AND task_id=? AND call_id=?",
                         (eid, task["id"], receipt["call_id"])).fetchone()
        if old and old[0] in ("completed", "failed", "denied"):
            return
        db.execute("INSERT INTO workflow_calls(entry_id,task_id,call_id,receipt,status) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(entry_id,task_id,call_id) DO UPDATE SET receipt=excluded.receipt,status=excluded.status",
                   (eid, task["id"], receipt["call_id"], packed(receipt), receipt["status"]))
        from backend.framework import tagged
        tagged(db, task["room_id"], "tool", task["participant_id"],
               dict(call_id=receipt["call_id"], name=receipt["name"], status=receipt["status"], paths=receipt.get("paths", [])),
               event_type="workflow_tool", run_id=task["id"])

    def wait_human(self, db, eid, reason):
        entry, run, snap, _ = self.context(db, eid)
        deliveries.keep_latest(db, run["room_id"], snap["input_cutoff"])
        db.execute("UPDATE workflow_entries SET status='waiting_human',error=? WHERE id=?", (reason, eid))
        db.execute("UPDATE workflow_runs SET status='waiting_human',error=? WHERE id=?", (reason, run["id"]))
        db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (run["room_id"],))
        self.event(db, run["room_id"], f"步骤执行 #{eid} 等待人工：{reason}")

    def takeover(self, db, task, reason, target=None):
        from backend.framework import availability_error, blocked_writer, config, enqueue, limit_takeover, may_ask, tagged
        if json.loads(task["params"] or "{}").get("_merge_key"):
            return False
        if not reason or self.s.stop.is_set() or not task["workflow_entry_id"]:
            return False
        rid, eid, pid = task["room_id"], task["workflow_entry_id"], task["participant_id"]
        room = self.s.find(db, rid)
        cfg = config(room)
        if (not cfg["auto_takeover"] or task["status"] != "failed" or task["visibility"] != "public"
                or reason != availability_error(task["error"] or "") or task["disposition"]
                or task["id"] <= (room["pause_through"] or 0) or blocked_writer(db, rid)
                or workflow_recovery.task_alive(task) or db.execute(
                    "SELECT 1 FROM workflow_calls WHERE entry_id=? AND task_id=? AND status IN ('started','denied') LIMIT 1",
                    (eid, task["id"])).fetchone()):
            return False
        entry, flow, snap, node = self.context(db, eid)
        if (node["_reviewing"] or flow["current_entry_id"] != eid or flow["status"] not in ("running", "waiting_human")
                or flow["status"] == "waiting_human" and task["error"] not in (entry["error"] or "")
                or not self.current_task(db, entry, node, task)):
            return False
        mode = node["mode"]
        key = {"round_robin": "discussion", "review_panel": "review", "worktree": "worktree"}.get(mode)
        if not key:
            key = {"write_frontend": "frontend", "write_backend": "backend"}.get(node.get("module"), "single")
        members = json.loads(entry["members"])
        tried = {r[0] for r in db.execute("SELECT participant_id FROM runs WHERE workflow_entry_id=?", (eid,))}
        tried.update(snap["nodes"][node["id"]]["agents"])
        if node["_collect"]:
            tried.add(node["route_agent"])
        if mode != "review_panel" and node.get("exclude_previous_writer"):
            tried.update(self.previous_writers(db, flow["id"]))
        original = snap["agents"][node["id"]][pid].get("original", pid)
        for seat in cfg["fallback_seats"].get(key, []):
            if seat in tried or (target is not None and seat != target):
                continue
            try:
                member = self.s.framework.participant(db, room, seat)
                opts, source = self.s.framework.effective(db, room, member, {})
            except (ApiError, OSError, ValueError):
                continue
            opts["ask_user"] = may_ask(room, "idea" if mode == "round_robin" else "single", opts)
            limit_takeover(task["role"], opts, snap["agents"][node["id"]][pid]["options"])
            profile = dict(member=member, options=opts, source=source, permission_source="native", adapter=permissions.client(source))
            db.execute("INSERT INTO workflow_replacements(entry_id,seat,original,profile) VALUES(?,?,?,?)",
                       (eid, seat, original, packed(profile)))
            members[members.index(pid)] = seat
            job = enqueue(db, rid, seat, task["role"], task["source_id"], task["cutoff"],
                          params={"_original_seat": original}, retry=task["id"], baseline=task["baseline"])
            db.execute("UPDATE runs SET workflow_entry_id=? WHERE id=?", (eid, job))
            db.execute("UPDATE workflow_entries SET members=?,task_id=?,status='running',error=NULL WHERE id=?",
                       (packed(members), None if mode == "worktree" else job, eid))
            if flow["status"] == "waiting_human":
                db.execute("UPDATE workflow_runs SET status='running',error=NULL WHERE id=?", (flow["id"],))
                db.execute("UPDATE rooms SET phase='workflow' WHERE id=?", (rid,))
            tagged(db, rid, "handoff", "system", f"@{pid} → @{seat} · {node['name']} · {reason}，接续运行 #{task['id']}",
                   event_type="member_takeover", run_id=job, refs=[task["source_id"]])
            return True
        return False

    def failed(self, db, task, error, status):
        from backend.framework import availability_error
        updated = db.execute("UPDATE runs SET status=?,error=? WHERE id=? AND status IN ('queued','running','stopping','waiting_user')",
                             (status, error, task["id"]))
        if not updated.rowcount:
            return
        entry, run, _, node = self.context(db, task["workflow_entry_id"])
        if entry["id"] != run["current_entry_id"]:
            return
        if node["mode"] == "worktree" and task["role"] == "single":
            review = workflow_merge.read(entry)
            if review.get("task_id") == task["id"] and review.get("state") == "reviewing":
                review.update(state="error", explanation=error)
                workflow_merge.save(db, entry["id"], review)
                self.wait_human(db, entry["id"], "合并核对中断，两个分支已保留：" + error)
            return
        if status == "failed" and run["status"] == "running" and (reason := availability_error(error)):
            failed = db.execute("SELECT * FROM runs WHERE id=?", (task["id"],)).fetchone()
            if self.takeover(db, failed, reason):
                return
        if node["mode"] == "worktree":
            if run["status"] in ("running", "stopping"):
                if status == "needs_review":
                    db.execute("UPDATE runs SET status='interrupted',error='同块有中断任务待核对' "
                               "WHERE workflow_entry_id=? AND status='queued'", (entry["id"],))
                self.join_parallel(db, entry["id"])
            return
        if entry["task_id"] == task["id"] and run["status"] in ("running", "stopping", "waiting_human"):
            if run["status"] == "stopping" and status == "interrupted":
                error = "用户暂停 · " + error
            uncertain = [r[0] for r in db.execute("SELECT call_id FROM workflow_calls WHERE entry_id=? AND status='started'", (entry["id"],))]
            self.wait_human(db, entry["id"], error + ("；继续时由 Agent 核对调用：" + "、".join(uncertain) if uncertain else ""))

    def recover(self, db, task):
        params = json.loads(task["params"])
        if workflow_recovery.task_alive(task):
            self.failed(db, task, "原生进程仍存在，不能重放写入或推进", "needs_review")
            return
        pending = {r["call_id"]: r for r in db.execute("SELECT * FROM workflow_calls WHERE entry_id=? AND task_id=? AND status='started'",
                                                      (task["workflow_entry_id"], task["id"]))}
        final = None
        route = params.get("_workflow_route")
        for mirror in db.execute("SELECT * FROM native_mirrors WHERE binding_id=? AND (? IS NULL OR route=?)",
                                 (task["chat_id"], route, route)):
            try:
                settled, reply = workflow_recovery.evidence(mirror, pending.keys(), marker=params.get("_workflow_turn"))
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                continue
            for call_id, state in settled.items():
                if call_id not in pending:
                    continue
                receipt = dict(json.loads(pending[call_id]["receipt"]), status=state, reconciled=True,
                               evidence="同一原生会话的工具结束回执")
                self.tool(db, task, receipt)
                pending.pop(call_id)
            final = reply or final
        entry, flow, _, node = self.context(db, task["workflow_entry_id"])
        if not pending and final and flow["status"] == "running" and not self.stale_discussion(db, task, entry, node):
            try:
                if params.get("_merge_key"):
                    workflow_merge.receipt(final)
                else:
                    result(final, node, entry)
            except ValueError:
                pass
            else:
                self.event(db, task["room_id"], f"派发 #{task['id']} 已从同一原生会话核对完成，不重复执行工具")
                self.finish(db, task, final, None)
                return
        self.failed(db, task, "服务中断，继续时由 Agent 检查上次执行结果", "interrupted")

    def invalidate_review(self, db, entry, reason):
        _, _, snap, _ = self.context(db, entry["id"])
        preserve = entry["review_receipts"] is not None and snap["nodes"][entry["node_id"]]["mode"] != "review_panel"
        reason += ("。继续后由审查人重新核对，保留原执行回执。" if preserve else
                   "。本块旧票已失效，继续后从第一席重新核对当前文件。")
        db.execute("UPDATE runs SET status=CASE WHEN id=? THEN 'failed' ELSE status END,"
                   "marker='stale_review',error=?,params=json_remove(params,'$._discussion_native') "
                   "WHERE workflow_entry_id=? AND (id=? OR marker='workflow') "
                   "AND (?=0 OR json_extract(params,'$._route_review')=1)",
                   (entry["task_id"], reason, entry["id"], entry["task_id"], preserve))
        db.execute("UPDATE workflow_entries SET votes='[]',cursor=0,corrections=0,result=?,event_id=NULL,"
                   "outcome=NULL,edge_id=NULL,route_reason=NULL,handoff=NULL,route_state=NULL,route_actor=NULL,"
                   "review_receipts=? WHERE id=?",
                   (reason, entry["review_receipts"] if preserve else None, entry["id"]))
        self.wait_human(db, entry["id"], reason)

    def finish(self, db, task, reply, changes):
        from backend.framework import tagged
        if not db.execute("SELECT 1 FROM runs WHERE id=? AND status IN ('running','stopping')", (task["id"],)).fetchone():
            return
        entry, run, snap, node = self.context(db, task["workflow_entry_id"])
        parallel = node["mode"] == "worktree"
        if run["status"] != "running" or run["current_entry_id"] != entry["id"] or not self.current_task(db, entry, node, task):
            if run["status"] == "stopping" and run["current_entry_id"] == entry["id"] and self.current_task(db, entry, node, task):
                self.failed(db, task, "工作流已暂停", "interrupted")
                return
            db.execute("UPDATE runs SET status='interrupted',error='旧步骤结果未用于推进' "
                       "WHERE id=? AND status IN ('running','stopping')", (task["id"],))
            return
        if self.stale_discussion(db, task, entry, node):
            self.failed(db, task, "讨论方案已更新，旧回执未计入，请重试当前席位", "interrupted")
            return
        if parallel and task["role"] == "single":
            workflow_merge.Merge(self, db, entry["id"]).finish(task, reply)
            return
        seq = tagged(db, task["room_id"], "message", task["participant_id"], reply, event_type="workflow_result", run_id=task["id"])
        db.execute("UPDATE workflow_entries SET result=?,event_id=? WHERE id=?", (reply, seq, entry["id"]))
        if changes == []:
            self.event(db, task["room_id"], "本步骤未检测到文件变更，请结合正文验收。", run_id=task["id"])
        try:
            if reply.strip().endswith("[[ASK_USER]]") and snap["agents"][node["id"]][task["participant_id"]]["options"].get("ask_user"):
                raise NodeError("question", "成员提出问题，可通过对接人答复并继续当前步骤")
            value = result(reply, node, entry)
        except ValueError as exc:
            reason = str(exc) if isinstance(exc, NodeError) else str(exc) + "，已纠偏一次"
            if parallel:
                self.failed(db, task, reason, "failed")
            else:
                marker = "workflow_question" if isinstance(exc, NodeError) and exc.code == "question" else "invalid_result"
                db.execute("UPDATE runs SET status='succeeded',marker=?,"
                           "params=json_remove(params,'$._discussion_native') WHERE id=?", (marker, task["id"]))
                suffix = "，请重试当前席位" if node["_collect"] or node["_reviewing"] else "，请选择出口"
                self.wait_human(db, entry["id"], reason if isinstance(exc, NodeError) else reason + suffix)
            return
        if node["_collect"] and node["_can_finish_review"]:
            value["workspace_digest"] = (task["review_digest"] if "review_digest" in task.keys()
                                         and not task["review_changes"] else None)
        elif (not node["_collect"] and node["mode"] == "review_panel"
              and routing.resolve(node["_routes"], value["outcome"], value["edge_id"])["terminal"]):
            digest = task["review_digest"] if "review_digest" in task.keys() else None
            drift = task["review_changes"] if "review_changes" in task.keys() else []
            evidence = [v for v in json.loads(entry["votes"])
                        if routing.resolve(node["_routes"], v["outcome"], v.get("edge_id"))["terminal"]]
            if node["_reviewing"] and snap["nodes"][node["id"]]["mode"] == "review_panel":
                # Old non-terminal opinions had no digest and are advisory only.
                evidence.extend(v for v in json.loads(entry["review_receipts"]) if "workspace_digest" in v)
            if not digest or drift or any(v.get("workspace_digest") != digest for v in evidence):
                reason = ("终审时文件版本已变化" if digest else "中断后无法核对终审文件版本")
                if drift:
                    reason += "：" + "、".join(drift[:5])
                self.invalidate_review(db, entry, reason)
                return
            value["workspace_digest"] = digest
        if parallel and task["role"] == "worktree":
            folder = db.execute("SELECT worktree FROM runs WHERE id=?", (task["id"],)).fetchone()[0]
            try:
                if not folder:
                    raise ValueError("没有可核对的席位工作树")
                tip = worktree_runs.commit(Path(folder))
            except (OSError, ValueError, TimeoutExpired) as exc:
                self.failed(db, task, f"保存席位工作树失败：{exc}", "failed")
                return
            db.execute("UPDATE runs SET params=json_set(params,'$._tip',?) WHERE id=?", (tip, task["id"]))
        db.execute("UPDATE runs SET status='succeeded',marker='workflow' WHERE id=?", (task["id"],))
        if node["_collect"] or task["role"] in ("single", "worktree"):
            value["event_id"] = seq
        votes = json.loads(entry["votes"]) + [dict(value, agent=task["participant_id"], text=reply)]
        if parallel:
            seats = json.loads(entry["members"])
            votes.sort(key=lambda vote: seats.index(vote["agent"]))
        db.execute("UPDATE workflow_entries SET votes=? WHERE id=?", (packed(votes), entry["id"]))
        if parallel:
            self.join_parallel(db, entry["id"])
        elif entry["cursor"] + 1 < len(node["agents"]):
            db.execute("UPDATE workflow_entries SET cursor=cursor+1 WHERE id=?", (entry["id"],))
            self.enqueue(db, entry["id"])
        else:
            self.decide(db, entry["id"])

    def decide(self, db, eid):
        entry, _, _, node = self.context(db, eid)
        votes = json.loads(entry["votes"])
        if node["_collect"]:
            choice = next((v for v in votes if v["outcome"] == "refine"), None)
            if not choice:
                self.begin_review(db, entry, node)
                return
        else:
            choice, reason = routing.decide(node, node["agents"], votes)
        if node["mode"] == "round_robin" and choice and choice["outcome"] == "refine":
            if node.get("max_rounds") is None or entry["round_no"] < node["max_rounds"]:
                self.next_discussion_round(db, eid, votes)
                return
            if sum(r["outcome"] == "round_limit" for r in node["_routes"]) == 1:
                self.advance(db, eid, "round_limit")
                return
            reason = "达到轮次上限，请选择一条去向"
            choice = None
        if not choice:
            db.execute("UPDATE workflow_entries SET route_state='awaiting_choice' WHERE id=?", (eid,))
            self.wait_human(db, eid, reason)
            return
        if node.get("route_policy") == "reviewer" and not node["_reviewing"]:
            choice = dict(choice, agent=None)  # The scheduler followed the only business wire.
        self.advance(db, eid, routing.vote_outcome(node, choice), vote=choice)

    def next_discussion_round(self, db, eid, votes):
        proposal = "\n\n".join(dict.fromkeys(v["proposal"].strip() for v in votes if v["outcome"] == "refine"))
        db.execute("UPDATE workflow_entries SET round_no=round_no+1,proposal_version=proposal_version+1,proposal=?,cursor=0,votes='[]',"
                   "outcome=NULL,edge_id=NULL,route_reason=NULL,handoff=NULL,route_state=NULL,route_actor=NULL WHERE id=?",
                   (proposal, eid))
        self.enqueue(db, eid)

    def _integrate_seats(self, db, root, entry, flow, snap, node, tasks, *, merge_only=False):
        seats = node["agents"]
        tips = [tasks[pid]["tip"] for pid in seats]
        if not tips or not all(tips):
            raise ValueError("缺少已完成席位的 Git 提交编号")
        eid = entry["id"]
        if entry["base_commit"].startswith("local:"):
            handler = workflow_merge.Merge(self, db, eid, allow_dispatch=not merge_only)
            return handler.integrate(list(zip(seats, tips)))
        tip = worktree_runs.integrate(root, Path(snap["project_path"]), flow["room_id"], f"workflow-{eid}",
                                      entry["base_commit"], tips, resume=True, seats=seats)
        db.execute("UPDATE workflow_entries SET merge_commit=? WHERE id=?", (tip, eid))
        self.event(db, flow["room_id"], f"步骤「{node['name']}」并行工作树已合并并写回本地：{tip}")
        return tip

    def merge_paused(self, db, root, rid, wid, eid):
        """Complete only the merge, inside the caller's write transaction. Never dispatch a turn."""
        from backend.framework import require_writer_exit
        require_writer_exit(db, rid)
        row = db.execute("SELECT 1 FROM workflow_runs w JOIN workflow_entries e ON e.id=w.current_entry_id "
                         "JOIN rooms r ON r.id=w.room_id JOIN projects p ON p.id=r.project_id "
                         "WHERE w.id=? AND w.room_id=? AND e.id=? AND e.workflow_run_id=w.id "
                         "AND w.status='waiting_human' AND e.status='waiting_human' "
                         "AND json_extract(w.snapshot,'$.project_path')=p.path", (wid,rid,eid)).fetchone()
        if not row:
            raise ApiError(409, "当前项目或暂停步骤已变化，请刷新后重试")
        entry, flow, snap, node = self.context(db, eid)
        if entry["merge_commit"]:
            raise ApiError(409, "本步骤已合并，请继续当前步骤")
        tasks = self.parallel_tasks(db, eid)
        if (node["mode"] != "worktree" or not entry["base_commit"] or set(tasks) != set(node["agents"])
                or not tasks or any(t["status"] != "succeeded" for t in tasks.values())):
            raise ApiError(409, "仅能合并所有席位都已成功的并行步骤")
        try:
            tip = self._integrate_seats(db, root, entry, flow, snap, node, tasks, merge_only=True)
        except (OSError, ValueError, TimeoutExpired) as exc:
            raise ApiError(409, f"并行结果尚未合并：{exc}") from exc
        reason = f"本地合并已完成（{tip[:8]}），仍停留在当前步骤。"
        db.execute("UPDATE workflow_entries SET error=? WHERE id=?", (reason, eid))
        db.execute("UPDATE workflow_runs SET error=? WHERE id=?", (reason, wid))
        return tip

    def join_parallel(self, db, eid):
        entry, flow, snap, node = self.context(db, eid)
        tasks = self.parallel_tasks(db, eid)
        if any(task["status"] in ("queued", "running", "stopping") for task in tasks.values()):
            return
        if flow["status"] == "stopping":
            self.wait_human(db, eid, "所有并行席位已停止；独立工作树已保留")
            return
        failures = [f"@{pid}：{task['error'] or task['status']}" for pid, task in tasks.items() if task["status"] != "succeeded"]
        if failures:
            self.wait_human(db, eid, "并行实现待处理：" + "、".join(failures))
            return
        if len(tasks) != len(node["agents"]):
            return
        if not entry["merge_commit"]:
            try:
                if not self._integrate_seats(db, self.s.root, entry, flow, snap, node, tasks):
                    return
            except (OSError, ValueError, TimeoutExpired) as exc:
                self.wait_human(db, eid, f"并行结果尚未合并：{exc}")
                return
        self.decide(db, eid)

    def advance(self, db, eid, outcome, *, vote=None, allow_extra_loop=False):
        entry, run, snap, node = self.context(db, eid)
        if (run["current_entry_id"] != eid or run["status"] not in ("running", "waiting_human")
                or entry["status"] not in ("running", "waiting_human")):
            raise ApiError(409, "当前步骤已变化，不能重复选路")
        vote = vote or {}
        try:
            route = routing.resolve(node["_routes"], outcome, vote.get("edge_id"))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        edge_id, outcome = route["edge_id"], route["outcome"]
        if allow_extra_loop and node["mode"] == "review_panel" and route["terminal"] and vote.get("agent") != "user":
            # A capped transition can be resumed long after the last reviewer finished.
            try:
                digest = completion.workspace_digest(self.s.file_state(Path(snap["project_path"])))
            except OSError:
                self.invalidate_review(db, entry, "无法重新核对终审文件版本")
                return
            ballots = json.loads(entry["votes"])
            if not ballots or any(v.get("workspace_digest") != digest for v in ballots):
                self.invalidate_review(db, entry, "终审暂停期间文件版本已变化")
                return
        db.execute("UPDATE workflow_entries SET outcome=?,edge_id=?,route_reason=?,handoff=?,route_actor=? WHERE id=?",
                   (outcome, edge_id, vote.get("reason"), vote.get("handoff"), vote.get("agent"), eid))
        if route["target"] is None:
            db.execute("UPDATE workflow_entries SET route_state='paused' WHERE id=?", (eid,))
            reason = ("已达到讨论轮次上限" if outcome == "round_limit" else
                      "出口「" + route["label"] + "」配置为暂停")
            if outcome == "needs_human":
                reason = vote.get("reason") or vote.get("handoff") or "需要补充信息或人工决策"
            self.wait_human(db, eid, reason)
            return
        edge = next(e for e in snap["graph"]["edges"] if e["id"] == edge_id)
        counts = json.loads(run["loop_counts"])
        bound = edge.get("max_loops")
        if edge.get("loop") or bound is not None:
            if bound is not None and counts.get(edge["id"], 0) >= bound and not allow_extra_loop:
                db.execute("UPDATE workflow_entries SET route_state='limited' WHERE id=?", (eid,))
                limit_name = "阶段推进" if outcome == "stage_passed" else "返工"
                self.wait_human(db, eid, f"已达到{limit_name}上限（{bound} 次）")
                return
            counts[edge["id"]] = counts.get(edge["id"], 0) + 1
        db.execute("UPDATE workflow_runs SET loop_counts=?,status='running',error=NULL WHERE id=?", (packed(counts), run["id"]))
        votes = json.loads(entry["review_receipts"] or "[]") + json.loads(entry["votes"])
        report = "\n\n".join(v["text"] for v in votes) or entry["result"] or "人工选择 " + outcome
        db.execute("UPDATE workflow_entries SET status='completed',route_state='traversed',result=?,error=NULL WHERE id=?", (report, eid))
        target = snap["nodes"][edge["target"]]
        self.event(db, run["room_id"], f"步骤「{node.get('name') or node['id']}」/ {route['label']}"
                   f" →「{target.get('name') or target['id']}」[{edge_id}]")
        self.enter(db, run["id"], edge["target"], eid)

    def adopt_at_pause(self, db, rid, eid):
        """Only an explicit pause, after the last worker exits, can switch snapshots."""
        run = self.active(db, rid)
        if not run or run["current_entry_id"] != eid or run["status"] != "waiting_human":
            return
        revision = self.saved_revision(db, rid)
        if not run["revision"] or revision <= run["revision"]:
            return
        # A broken edit must never undo the stop or an interrupted worker's receipt.
        db.execute("SAVEPOINT pause_draft")
        try:
            self.apply_draft(db, run, dict(entry_id=eid, revision=revision, run_revision=run["revision"]))
        except (ApiError, ValueError, OSError) as exc:
            db.execute("ROLLBACK TO pause_draft")
            self.wait_human(db, eid, f"默认流程未应用，已暂停在 v{run['revision']}。本群默认 v{revision}：{exc}")
        finally:
            db.execute("RELEASE pause_draft")

    @staticmethod
    def can_drop_departed_workers(db, run, entry, before, after):
        """Keep a paused parallel visit only for departures with no output or local changes."""
        old, routes = before
        new, choices = after
        if (old["mode"] != "worktree" or new["mode"] != "worktree" or routes != choices
                or entry["merge_commit"] or entry["review_receipts"] is not None or entry["outcome"]
                or json.loads(entry["members"]) != old["agents"]):
            return False
        removed = set(old["agents"]) - set(new["agents"])
        if not removed or [p for p in old["agents"] if p not in removed] != new["agents"]:
            return False
        # Do not reinterpret other workers' receipts against changed instructions.
        expected = dict(old, agents=new["agents"])
        overrides = {p: v for p, v in expected.pop("agent_overrides", {}).items() if p not in removed}
        if overrides or "agent_overrides" in new:
            expected["agent_overrides"] = overrides
        if expected != new or any(v["agent"] in removed for v in json.loads(entry["votes"])):
            return False
        folders = set()
        for pid in removed:
            if not db.execute("SELECT 1 FROM chat_participants WHERE room_id=? AND id=? AND removed=1",
                              (run["room_id"], pid)).fetchone():
                return False
            for status, output, folder, called in db.execute(
                    "SELECT status,first_output_ms,worktree,EXISTS(SELECT 1 FROM workflow_calls c "
                    "WHERE c.entry_id=r.workflow_entry_id AND c.task_id=r.id) FROM runs r "
                    "WHERE workflow_entry_id=? AND participant_id=?", (entry["id"], pid)):
                if status not in ("failed", "interrupted") or output is not None or called:
                    return False
                if folder:
                    folders.add(Path(folder))
        try:
            for folder in folders:
                if worktree_runs.head(folder) != entry["base_commit"].rsplit(":", 1)[-1]:
                    return False
                worktree_runs.clean(folder)
        except (OSError, ValueError, TimeoutExpired) as exc:
            raise ApiError(409, f"离群席位的工作树尚未核对，已保留：{exc}") from exc
        return True

    def apply_draft(self, db, run, data):
        """Adopt a saved graph at a pause. No task may be dispatched by this action."""
        from backend.framework import require_writer_exit
        rid, wid, eid = run["room_id"], run["id"], run["current_entry_id"]
        if any(type(data.get(k)) is not int or data[k] < minimum
               for k, minimum in (("revision", 1), ("run_revision", 0))):
            raise ApiError(400, "需要本群默认流程版本和当前运行版本")
        if run["status"] != "waiting_human" or type(data.get("entry_id")) is not int or data["entry_id"] != eid:
            raise ApiError(409, "请暂停并等待当前步骤停止，刷新后再应用本群默认流程")
        draft = self.draft(db, rid)
        if run["revision"] != data["run_revision"] or draft["revision"] != data["revision"]:
            raise ApiError(409, "本群默认流程或运行版本已变化，请刷新后核对")
        if draft["revision"] == run["revision"]:
            raise ApiError(409, "本次运行已使用该默认流程版本")
        require_writer_exit(db, rid)
        tasks = db.execute("SELECT r.id,r.status FROM runs r JOIN workflow_entries e ON e.id=r.workflow_entry_id "
                           "WHERE e.workflow_run_id=?", (wid,))
        if any(t["id"] in self.s.active or t["status"] in ("running", "queued", "stopping", "waiting_user") for t in tasks):
            raise ApiError(409, "当前运行仍有未退出的任务，请等待")
        entry = db.execute("SELECT * FROM workflow_entries WHERE id=? AND workflow_run_id=?", (eid, wid)).fetchone()
        if not entry or entry["status"] != "waiting_human":
            raise ApiError(409, "当前步骤已变化，请刷新后再应用")
        if workflow_merge.read(entry).get("state") in ("decision", "error", "reviewing"):
            raise ApiError(409, "当前合并尚未处理，请先核对已保留的分支")
        old = json.loads(run["snapshot"])
        room = self.s.find(db, rid)
        check, snap = self.compile(db, room, draft["graph"])
        if not check["valid"]:
            raise ApiError(400, "工作流校验失败：" + "；".join(e["message"] for e in check["errors"][:3]))
        if snap["project_id"] != old["project_id"] or Path(snap["project_path"]) != Path(old["project_path"]):
            raise ApiError(409, "运行项目或工作目录已变化，不能沿用原任务")
        nid = entry["node_id"]
        node = snap["nodes"].get(nid)
        if not node or node["mode"] in ("start", "end"):
            raise ApiError(409, "新流程需要保留当前步骤「" + old["nodes"][nid]["name"] + "」才能接续")
        # Keep the launch context, including the original supplement boundary.
        for field in ("input", "input_cutoff", "start_request", "skill_injections"):
            if field in old:
                snap[field] = old[field]

        def definition(version, *, ignore_reviewer=False):
            block = version["nodes"][nid]
            ignored = {"position", "size", "updated_at", "revision"}
            if block["mode"] == "review_panel":
                ignored.add("exclude_previous_writer")
            if ignore_reviewer:
                ignored.update(("route_policy", "route_agent"))
                # A stock module's routing instructions changed with the protocol.
                raw = next(n for n in version["graph"]["nodes"] if n["id"] == nid)
                if block.get("module") == "review" and not block.get("customized") and "prompt" not in raw:
                    ignored.add("prompt")
            settings = {k: v for k, v in block.items() if k not in ignored}
            choices = [{k: v for k, v in c.items() if k != "target_name"} for c in routing.routes(version, block)]
            return settings, choices

        # A draft can also repair an empty panel left by an earlier release.
        missing_panel = node["mode"] == "review_panel" and not json.loads(entry["members"])
        before_block, after_block = definition(old), definition(snap)
        changed = missing_panel or before_block != after_block
        reports = None
        keep_parallel = False
        if changed:
            if db.execute(
                    "SELECT 1 FROM runs WHERE workflow_entry_id=? AND status='needs_review' "
                    "UNION ALL SELECT 1 FROM workflow_calls WHERE entry_id=? AND status='started'", (eid, eid)).fetchone():
                raise ApiError(409, "当前块有未交接的工作树或工具调用，请先继续原块核对结果")
            if entry["base_commit"]:
                if node["mode"] == "single":
                    raise ApiError(409, "当前块已创建并行工作树，无法在本次执行中改为接力。请保留原工作树，在新运行中使用接力。")
                keep_parallel = self.can_drop_departed_workers(db, run, entry, before_block, after_block)
                if not keep_parallel:
                    raise ApiError(409, "当前块有未交接的工作树。仅可移除无产出的离群席位，请保留其余席位顺序和原分工。")
                changed = False
            _, blocked = self.entry_members(db, wid, node)
            if blocked:
                raise ApiError(409, blocked)
            if (node["mode"] == "review_panel" and node["route_policy"] == "reviewer"
                    and old["nodes"][nid].get("route_policy") != "manual"
                    and (entry["route_state"] == "awaiting_choice" or entry["review_receipts"] is not None)
                    and definition(old, ignore_reviewer=True) == definition(snap, ignore_reviewer=True)):
                # Never count a former vote as a decision under a new reviewer.
                reports = json.loads(entry["review_receipts"] or entry["votes"])
                if entry["review_receipts"] is None:
                    for report in reports:
                        report.pop("event_id", None)
        # Never reinterpret past results against renamed, rerouted or removed nodes.
        history = snap["entry_history"] = old.get("entry_history", {})
        for record in db.execute("SELECT id,node_id FROM workflow_entries WHERE workflow_run_id=?", (wid,)):
            key = str(record["id"])
            if key in history or record["id"] == eid and not changed:
                continue
            prior = old["nodes"][record["node_id"]]
            history[key] = dict(id=prior["id"], name=prior["name"], mode=prior["mode"], module=prior.get("module"),
                                route_policy=prior.get("route_policy"), route_agent=prior.get("route_agent"),
                                revision=run["revision"], routes=routing.routes(old, prior))
        def edges(version):
            return {e["id"]: (e["source"], e["outcome"], e.get("target")) for e in version["graph"]["edges"]}
        before, after = edges(old), edges(snap)
        counts = {key: n for key, n in json.loads(run["loop_counts"]).items()
                  if key in after and before.get(key) == after[key]}
        db.execute("UPDATE workflow_runs SET revision=?,snapshot=?,loop_counts=? WHERE id=?",
                   (draft["revision"], packed(snap), packed(counts), wid))
        if keep_parallel:
            db.execute("UPDATE workflow_entries SET members=? WHERE id=?", (packed(node["agents"]), eid))
            self.wait_human(db, eid, workflow_status.DRAFT_READY)
        elif changed:
            # A fresh visit invalidates stale buttons and ballots. Keep previous
            # execution records and the actual upstream handoff, never old votes.
            db.execute("UPDATE workflow_entries SET status='cancelled',error='已按本群默认流程重新配置' WHERE id=?", (eid,))
            previous = db.execute("SELECT max(id) FROM workflow_entries WHERE workflow_run_id=? AND status='completed'",
                                  (wid,)).fetchone()[0]
            inputs = [i for i in json.loads(entry["inputs"])
                      if i.get("node_id") not in old["nodes"][nid].get("inputs", [])]
            self.enter(db, wid, nid, previous, paused_inputs=inputs)
            if reports is not None:
                current = self.get(db, rid, wid)["current_entry_id"]
                seats = db.execute("SELECT members FROM workflow_entries WHERE id=?", (current,)).fetchone()[0]
                needed = set(json.loads(seats)) - {node["route_agent"]}
                if needed <= {r["agent"] for r in reports}:
                    db.execute("UPDATE workflow_entries SET review_receipts=? WHERE id=?", (packed(reports), current))
        elif (run["error"] or "").startswith(workflow_status.DRAFT_CONFLICT_PREFIXES):
            self.wait_human(db, eid, workflow_status.DRAFT_READY)
        self.event(db, rid, f"已应用本群默认流程 v{draft['revision']}，当前步骤「{node['name']}」保持暂停")
        current = self.get(db, rid, wid)
        return dict(id=wid, workflow_id=run["workflow_id"], current_entry_id=current["current_entry_id"],
                    revision=current["revision"], status=current["status"], action="apply_draft", accepted=True)

    def expire_merge(self, db, eid, now_ms):
        """Only a still-current decision can be advanced by the service clock."""
        record = db.execute(
            "SELECT e.* FROM workflow_entries e JOIN workflow_runs w ON e.workflow_run_id=w.id "
            "JOIN rooms r ON r.id=w.room_id WHERE e.id=? AND w.current_entry_id=e.id "
            "AND e.status='waiting_human' AND w.status='waiting_human' AND NOT r.library_deleting "
            "AND e.merge_deadline_ms<=?", (eid, now_ms)).fetchone()
        if record is None:
            return
        data = workflow_merge.read(record)
        if (data.get("state") != "decision" or data.get("deadline_ms") != record["merge_deadline_ms"]
                or data.get("auto_choice") != "right" or data.get("kind") != "external"):
            data.pop("deadline_ms", None)
            workflow_merge.save(db, eid, data)
            return
        handler = workflow_merge.Merge(self, db, eid)
        db.execute("SAVEPOINT expire_merge")
        try:
            workflow_merge.require_idle(db, handler.rid)
            handler.action(dict(action="resolve_merge", key=data["key"], choice=data["auto_choice"]), automatic=True)
        except (*workflow_merge.FAILURES, ApiError) as exc:
            db.execute("ROLLBACK TO expire_merge")
            handler.data = data
            handler.hold(f"未自动采用工作台版本。{exc}")
        finally:
            db.execute("RELEASE expire_merge")

    def action(self, db, rid, wid, data):
        following = data.get("action") == "followup"
        applying = data.get("action") == "apply_draft"
        if applying:
            fields(data, ("request_id", "entry_id", "action", "revision", "run_revision"))
        elif data.get("action") == "restore_merge":
            fields(data, ("request_id", "entry_id", "current_entry_id", "action", "key", "choice"))
        elif data.get("action") in ("resolve_merge", "recheck_merge", "hold_merge"):
            fields(data, ("request_id", "entry_id", "action", "key", "choice"))
        elif following:
            fields(data, ("request_id", "entry_id", "action", "target", "node_id", "note"))
        else:
            fields(data, ("request_id", "entry_id", "action", "outcome", "edge_id", "note", "calls"))
        if data.get("action") != "select" and ("edge_id" in data or "outcome" in data):
            raise ApiError(400, "只有选择出口时可以提交连线或出口")
        key = data.get("request_id")
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise ApiError(400, "操作需要 request_id")
        run = self.get(db, rid, wid)
        prior = db.execute("SELECT * FROM workflow_actions WHERE workflow_run_id=? AND request_id=?", (wid, key)).fetchone()
        if prior:
            if prior["body"] != packed(data):
                raise ApiError(409, "同一 request_id 的内容不能改变")
            return json.loads(prior["response"])
        if applying or data.get("action") == "restore_merge":
            if applying:
                response = self.apply_draft(db, run, data)
            else:
                try:
                    workflow_merge.restore(self, db, run, data)
                except workflow_merge.FAILURES as exc:
                    raise ApiError(409, f"无法回退代码树：{exc}") from exc
                current = self.get(db, rid, wid)
                response = dict(id=wid, workflow_id=run["workflow_id"], current_entry_id=current["current_entry_id"],
                                status=current["status"], action="restore_merge", accepted=True)
            db.execute("INSERT INTO workflow_actions(workflow_run_id,request_id,body,response) VALUES(?,?,?,?)",
                       (wid, key, packed(data), packed(response)))
            return response
        if following:
            latest = self.completed(db, self.s.find(db, rid))
            if not latest or latest["id"] != wid or type(data.get("entry_id")) is not int or data["entry_id"] != run["current_entry_id"]:
                raise ApiError(409, "本次工作流已变化，请刷新后接续")
            target, note = data.get("target"), data.get("note", "")
            if target not in ("current", "smart", "node") or (target != "node" and "node_id" in data):
                raise ApiError(400, "请选择接续方式")
            if not isinstance(note, str) or len(note) > 12000 or (target == "smart" and not note.strip()):
                raise ApiError(400, "请填写不超过 12000 字的接续要求")
            destination = self.followup(db, run, note.strip(), target=target, node_id=data.get("node_id"))
            response = dict(id=wid, workflow_id=run["workflow_id"], current_entry_id=self.get(db, rid, wid)["current_entry_id"],
                            action="followup", accepted=True, **destination)
            db.execute("INSERT INTO workflow_actions(workflow_run_id,request_id,body,response) VALUES(?,?,?,?)",
                       (wid, key, packed(data), packed(response)))
            return response
        if (run["status"] not in ("running", "waiting_human", "stopping")
                or type(data.get("entry_id")) is not int or data["entry_id"] != run["current_entry_id"]):
            raise ApiError(409, "步骤已推进，请刷新运行状态")
        eid = run["current_entry_id"]
        entry, _, snapshot, node = self.context(db, eid)
        action = data.get("action")
        merge = workflow_merge.read(entry)
        if merge.get("state") == "decision" and action not in ("resolve_merge", "recheck_merge", "hold_merge", "cancel", "pause"):
            raise ApiError(409, "请先查看合并说明并选择分支，或回到初始快照重新设计")
        if merge.get("state") == "decision" and action == "pause":
            action = "hold_merge"
        if merge.get("state") in ("reviewing", "error") and action == "merge_only":
            raise ApiError(409, "请先继续合并核对")
        active = list(db.execute("SELECT * FROM runs WHERE workflow_entry_id=? AND status IN ('queued','running','stopping')", (eid,)))
        limited = entry["route_state"] == "limited" or (
            not entry["route_state"] and entry["outcome"] and any(
                e["source"] == node["id"] and e["outcome"] == entry["outcome"]
                and e.get("target") and e.get("max_loops") is not None for e in snapshot["graph"]["edges"]))
        if action == "resume" and (run["status"] == "running" or node["mode"] == "human" and not limited):
            action = "reconnect"
        if action == "reconnect" and run["status"] == "waiting_human" and node["mode"] != "human":
            tasks = (self.parallel_tasks(db, eid).values() if node["mode"] == "worktree" else
                     db.execute("SELECT status FROM runs WHERE id=?", (entry["task_id"],)))
            if (self.legacy_review(entry, snapshot["nodes"][entry["node_id"]])
                    or any(t["status"] in ("failed", "interrupted", "needs_review") for t in tasks)):
                action = "retry"
        if action == "reconnect" or action == "pause" and run["status"] != "running":
            pass  # Attach to the current execution or human gate without dispatching another turn.
        elif action == "pause":
            for task in active:
                if task["id"] in self.s.active:
                    self.s.active[task["id"]].set()
                    db.execute("UPDATE runs SET status='stopping' WHERE id=?", (task["id"],))
                else:
                    db.execute("UPDATE runs SET status='interrupted',error='用户暂停' WHERE id=?", (task["id"],))
            if any(t["id"] in self.s.active for t in active):
                db.execute("UPDATE workflow_runs SET status='stopping',error='正在等待原生任务退出' WHERE id=?", (wid,))
            else:
                self.wait_human(db, eid, "用户暂停")
                self.adopt_at_pause(db, rid, eid)
        else:
            if action in ("select", "retry", "resume", "acknowledge", "resolve_merge", "recheck_merge"):
                from backend.framework import require_writer_exit
                require_writer_exit(db, rid)
            if active or any(r[0] in self.s.active for r in db.execute("SELECT id FROM runs WHERE workflow_entry_id=?", (eid,))):
                raise ApiError(409, "原生任务尚未确认退出，请等待")
            if run["status"] != "waiting_human":
                raise ApiError(409, "当前不在人工等待状态")
            if action == "merge_only":
                self.merge_paused(db, self.s.root, rid, wid, eid)
            elif action == "acknowledge":
                if not isinstance(data.get("note"), str) or not data["note"].strip():
                    raise ApiError(400, "需要填写对中断调用与文件的核对说明")
                for task in db.execute("SELECT params,native_tree FROM runs WHERE workflow_entry_id=? AND status='needs_review'", (eid,)):
                    if workflow_recovery.task_alive(task):
                        raise ApiError(409, "原生进程仍存在，未确认退出前不能交接")
                db.execute("UPDATE runs SET status='interrupted' WHERE workflow_entry_id=? AND status='needs_review'", (eid,))
                self.event(db, rid, "用户核对中断执行：" + data["note"])
            elif action == "reconcile":
                calls = data.get("calls")
                if not isinstance(calls, list) or not calls or not isinstance(data.get("note"), str) or not data["note"].strip():
                    raise ApiError(400, "核对调用需要 calls 与证据说明 note")
                for call in calls:
                    record = db.execute("SELECT * FROM workflow_calls WHERE entry_id=? AND task_id=? AND call_id=?",
                                        (eid, call.get("task_id"), call.get("call_id"))).fetchone()
                    if not record or record["status"] != "started" or call.get("status") not in ("completed", "failed"):
                        raise ApiError(400, "只能核对本次进入节点下的未完成调用")
                    receipt = dict(json.loads(record["receipt"]), status=call["status"], evidence=data["note"], reconciled=True)
                    db.execute("UPDATE workflow_calls SET status=?,receipt=? WHERE entry_id=? AND task_id=? AND call_id=?",
                               (call["status"], packed(receipt), eid, call["task_id"], call["call_id"]))
                self.event(db, rid, "人工核对原生工具回执：" + data["note"])
            else:
                uncertain = db.execute("SELECT params,native_tree FROM runs WHERE workflow_entry_id=? AND status='needs_review'", (eid,)).fetchall()
                if any(workflow_recovery.task_alive(t) for t in uncertain):
                    raise ApiError(409, "正在等待上一次原生进程退出，请稍后继续")
                if uncertain:
                    db.execute("UPDATE runs SET status='interrupted' WHERE workflow_entry_id=? AND status='needs_review'", (eid,))
                if action in ("resolve_merge", "recheck_merge", "hold_merge") or (
                        action in ("retry", "resume") and merge.get("state") in ("error", "reviewing")):
                    if node["mode"] != "worktree" or not merge.get("key") or entry["merge_commit"]:
                        raise ApiError(409, "当前没有待处理的合并方案")
                    handler = workflow_merge.Merge(self, db, eid)
                    try:
                        if action in ("retry", "resume"):
                            handler.check_project()
                            handler.dispatch()
                        else:
                            handler.action(data)
                    except workflow_merge.FAILURES as exc:
                        raise ApiError(409, f"合并核对无法继续：{exc}") from exc
                elif action == "select":
                    if node["mode"] == "worktree" and not entry["merge_commit"]:
                        raise ApiError(409, "并行产物尚未合并，请重试或取消")
                    note = data.get("note", "")
                    if not isinstance(note, str) or len(note) > 12000:
                        raise ApiError(400, "人工说明须为不超过 12000 字的文本")
                    try:
                        choice = routing.resolve(node["_routes"], data.get("outcome"), data.get("edge_id"))
                    except ValueError as exc:
                        raise ApiError(400, str(exc)) from None
                    # A receipt or agreement about a proposal cannot endorse a human-selected wire.
                    support = [] if node["_collect"] else routing.supporting_votes(
                        node, json.loads(entry["votes"]), choice["outcome"], choice["edge_id"])
                    handoff = note or (routing.joint_choice(support).get("handoff") if support else None)
                    self.event(db, rid, f"人工选择「{choice['label']}」→「{choice['target_name']}」 " + note)
                    self.advance(db, eid, choice["outcome"],
                                 vote=dict(edge_id=choice["edge_id"], agent="user", reason=note, handoff=handoff))
                elif action in ("retry", "resume") and (node["mode"] != "human" or limited):
                    if entry["route_state"] == "awaiting_choice":
                        raise ApiError(409, "本步骤已执行，请直接选择下一条连线")
                    original = snapshot["nodes"][entry["node_id"]]
                    if self.legacy_review(entry, original):
                        members, _ = self.entry_members(db, wid, original)
                        db.execute("UPDATE workflow_entries SET members=? WHERE id=?", (packed(members), eid))
                        node["agents"] = members
                    if not limited and entry["cursor"] >= len(node["agents"]):
                        raise ApiError(409, "当前步骤没有可重试的席位，请调整席位并应用到本次运行，或人工选择出口")
                    db.execute("UPDATE workflow_runs SET status='running',error=NULL WHERE id=?", (wid,))
                    if limited:
                        self.advance(db, eid, entry["outcome"], allow_extra_loop=True,
                                     vote=dict(edge_id=entry["edge_id"], agent=entry["route_actor"],
                                               reason=entry["route_reason"], handoff=entry["handoff"]))
                    elif entry["outcome"] == "round_limit" and node["mode"] == "round_robin":
                        self.next_discussion_round(db, eid, json.loads(entry["votes"]))
                    else:
                        if entry["outcome"]:
                            if node["mode"] == "worktree":
                                raise ApiError(409, "工作树已合并，请选择后续连线")
                            db.execute("UPDATE workflow_entries SET cursor=0,votes='[]',outcome=NULL,edge_id=NULL,"
                                       "route_reason=NULL,handoff=NULL,route_state=NULL,route_actor=NULL WHERE id=?", (eid,))
                        self.enqueue(db, eid, retry=True)
                elif action == "cancel":
                    if merge.get("deadline_ms"):
                        merge.pop("deadline_ms")
                        workflow_merge.save(db, eid, merge)
                    db.execute("UPDATE workflow_runs SET status='cancelled',error=NULL WHERE id=?", (wid,))
                    db.execute("UPDATE workflow_entries SET status='cancelled',route_state='cancelled' WHERE id=?", (eid,))
                    db.execute("UPDATE rooms SET phase='paused' WHERE id=?", (rid,))
                    self.event(db, rid, f"工作流 #{run['workflow_id']} 已结束，已有文件改动保留")
                else:
                    raise ApiError(400, "不支持此工作流操作")
        current = self.get(db, rid, wid)
        response = dict(id=wid, workflow_id=run["workflow_id"], current_entry_id=current["current_entry_id"],
                        status=current["status"], action=data["action"], accepted=True)
        if action == "select":
            choice = db.execute("SELECT outcome,edge_id,route_state FROM workflow_entries WHERE id=?", (eid,)).fetchone()
            response.update(entry_id=eid, **dict(choice))
        db.execute("INSERT INTO workflow_actions(workflow_run_id,request_id,body,response) VALUES(?,?,?,?)",
                   (wid, key, packed(data), packed(response)))
        return response

    def route(self, method, parts, data, *, query=None):
        asset = self.assets.route(method, parts, data, query=query)
        if asset is not None:
            return asset
        if len(parts) == 4 and parts[0] == "api" and parts[1] in ("projects", "agents") and parts[3] == "workflow-policy":
            with self.s.tx() as db:
                table, owner = parts[1], parts[2]
                if not db.execute(f"SELECT 1 FROM {table} WHERE id=?", (owner,)).fetchone():
                    raise ApiError(404, "项目或 Agent 不存在")
                kind = "project" if table == "projects" else "agent"
                if method == "GET":
                    return 200, self.policy(db, kind, owner)
                if method != "PUT":
                    raise ApiError(405, "权限接口支持 GET/PUT")
                fields(data, ("permissions", "aliases"))
                # Agent ceilings remain relative; project canonicalization happens at validation/start.
                root = self.s.workbench._project(owner)["path"] if kind == "project" else str(self.s.root)
                from pathlib import Path
                value = dict(permissions=permissions.policy(data.get("permissions"), Path(root)), aliases=data.get("aliases", {}))
                if not isinstance(value["aliases"], dict) or kind == "agent" and value["aliases"]:
                    raise ApiError(400, "目录别名仅属于项目")
                for key, path in value["aliases"].items():
                    if not key.startswith("@") or not identifier(key[1:]):
                        raise ApiError(400, "别名应为 @frontend 等标识")
                    value["aliases"][key] = permissions.local_path(Path(root), path).relative_to(Path(root).resolve()).as_posix()
                db.execute("INSERT INTO workflow_policies VALUES(?,?,?) ON CONFLICT(kind,owner_id) DO UPDATE SET body=excluded.body",
                           (kind, owner, packed(value)))
                return 200, value
        if len(parts) < 4 or parts[:2] != ["api", "chats"] or parts[3] != "workflow":
            return None
        rid, tail = parts[2], parts[4:]
        with self.s.tx() as db:
            room = self.s.find(db, rid)
            if tail == ["apply"] and method == "POST":
                return 200, self.assets.apply(db, room, data)
            if not tail and method == "GET":
                return 200, self.draft(db, rid)
            if not tail and method == "PUT":
                fields(data, ("graph", "revision"))
                prior = self.draft(db, rid)
                if data.get("revision") != prior["revision"]:
                    raise ApiError(409, "本群默认流程已被修改，请刷新后再设置")
                graph = graph_shape(data.get("graph"))
                rev = prior["revision"] + 1
                db.execute("INSERT INTO workflow_drafts VALUES(?,?,?) ON CONFLICT(room_id) DO UPDATE SET revision=excluded.revision,graph=excluded.graph",
                           (rid, rev, packed(graph)))
                return 200, dict(workflow_id=prior["workflow_id"], revision=rev, graph=graph)
            if tail == ["validate"] and method == "POST":
                check, _ = self.compile(db, room, data.get("graph", self.draft(db, rid)["graph"]))
                return 200, check
            if tail == ["runs"]:
                if method == "POST":
                    return 201, self.start(db, room, data)
                if method == "GET":
                    return 200, dict(runs=[dict(r, temporary=r["revision"] == 0,
                                                wait_reason=workflow_status.wait_reason(db, r)) for r in db.execute(
                        "SELECT r.id,s.id AS workflow_id,r.revision,r.status,r.current_entry_id,r.error,r.created_at "
                        "FROM workflow_runs r JOIN workflow_sessions s USING(room_id) WHERE r.room_id=? ORDER BY r.id DESC", (rid,))])
            if len(tail) >= 2 and tail[0] == "runs" and tail[1].isdigit():
                wid = int(tail[1])
                run = self.get(db, rid, wid)
                if tail[2:] == ["routes"] and method == "GET":
                    choices = []
                    if run["current_entry_id"] and run["status"] in ("running", "waiting_human"):
                        choices = self.context(db, run["current_entry_id"])[-1]["_routes"]
                    return 200, dict(id=wid, entry_id=run["current_entry_id"], status=run["status"], routes=choices)
                if tail[2:] == ["role-card"] and method == "PUT":
                    fields(data, ("node_id", "seat_id", "role_card"))
                    nid, pid, card = data.get("node_id"), data.get("seat_id"), data.get("role_card")
                    if not identifier(nid) or not identifier(pid):
                        raise ApiError(400, "需要有效的步骤和席位 ID")
                    check_seat_override({"role_card": card})
                    if run["status"] not in ("running", "waiting_human", "stopping"):
                        raise ApiError(409, "本次运行已结束")
                    snapshot = json.loads(run["snapshot"])
                    node = snapshot["nodes"].get(nid, {})
                    if pid not in node.get("agents", []):
                        raise ApiError(400, "该步骤未绑定指定席位")
                    node.setdefault("agent_overrides", {}).setdefault(pid, {})["role_card"] = card
                    db.execute("UPDATE workflow_runs SET snapshot=? WHERE id=?", (packed(snapshot), wid))
                    return 200, dict(node_id=nid, seat_id=pid, role_card=card)
                if len(tail) == 2 and method == "GET":
                    return 200, self.state(db, rid, wid)
                if len(tail) == 3 and tail[2] == "actions" and method == "POST":
                    return 200, self.action(db, rid, wid, data)
            raise ApiError(405, "工作流接口不支持该操作")
