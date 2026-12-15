"""Per-dispatch MCP route selection. Only the workflow runner can advance the graph."""

import json
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__":
    # Isolated Python (-I) excludes both the project cwd and the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import workflow_routes


SERVER = "workbenchworkflow"
LIST, SELECT = "workflow_list_routes", "workflow_select_route"
FIELDS = {
    "edge_id": {"type": "string", "minLength": 1},
    "reason": {"type": "string", "minLength": 1, "maxLength": 1000},
    "handoff": {"type": "string", "maxLength": 4000},
    "proposal_version": {"type": "integer", "description": "Required for discussion votes."},
    "completion": {"type": "object", "description": "Required for a terminal review.",
                   "required": ["reason", "evidence", "remaining", "unverified"],
                   "properties": {"reason": {"type": "string"}, **{
                       key: {"type": "array", "items": {"type": "string"}}
                       for key in ("evidence", "remaining", "unverified")}}},
}
TOOLS = [
    dict(name=LIST, description="List only this dispatch's selectable outgoing edges and discussion version.",
         inputSchema=dict(type="object", properties={}, additionalProperties=False),
         annotations=dict(readOnlyHint=True, openWorldHint=False)),
    dict(name=SELECT, description="Select exactly one edge as the final action. Then give a public reply without a "
         "WORKFLOW_RESULT marker. The workflow checks the result after this turn succeeds.",
         inputSchema=dict(type="object", properties=FIELDS, required=["edge_id", "reason"], additionalProperties=False),
         annotations=dict(readOnlyHint=False, destructiveHint=False, openWorldHint=False)),
]


def choice(context, args):
    if not isinstance(args, dict) or args.keys() - FIELDS.keys():
        raise ValueError("请只提交一条连线及其说明")
    if not isinstance(args.get("edge_id"), str) or not args["edge_id"].strip():
        raise ValueError("请选择一条连线并提交非空的 edge_id")
    mode = context["mode"]
    result = dict(args)
    route = workflow_routes.normalize_vote(dict(mode=mode, _routes=context["routes"]), result)
    if not result.get("reason", "").strip():
        raise ValueError("请填写选线理由")
    if mode == "round_robin":
        version = args.get("proposal_version")
        if type(version) is not int or version != context["proposal_version"]:
            raise ValueError("讨论结果必须引用当前方案版本")
    elif "proposal_version" in args:
        raise ValueError("只有讨论投票需要 proposal_version")
    if mode == "review_panel" and route.get("terminal"):
        from backend import completion
        result["completion"] = completion.validate(args.get("completion"))
    elif "completion" in args:
        raise ValueError("仅直接结束的审查出口需要 completion")
    return result


def merge(reply, selected):
    """Collapse a matching text echo. Never let a later marker replace a tool selection."""
    text = reply.strip()
    if "[[WORKFLOW_RESULT" in text:
        body, _, marker = text.rpartition("\n")
        match = re.fullmatch(r"\[\[WORKFLOW_RESULT (\{.*\})\]\]", marker)
        echo = json.loads(match[1], object_pairs_hook=workflow_routes.unique) if match else None
        if (not isinstance(echo, dict) or "[[WORKFLOW_RESULT" in body or echo.get("edge_id") != selected["edge_id"]
                or any(k not in selected or v != selected[k] for k, v in echo.items())):
            raise ValueError("选线工具与正文结果重复或冲突，请仅提交一条连线")
        text = body.rstrip()
    if not text or re.fullmatch(r"\[\[[A-Z_]+(?: .*)?\]\]", text.rsplit("\n", 1)[-1]):
        raise ValueError("选线后请提交本次公开回复，不能同时请求其他操作")
    return text + "\n[[WORKFLOW_RESULT " + json.dumps(selected, ensure_ascii=False) + "]]"


@contextmanager
def grant(opts, settings):
    mode = opts.get("workflow_route_mode")
    routes = [r for r in opts.get("workflow_routes", ()) if r.get("edge_id")
              and not (mode == "round_robin" and r["outcome"] == "round_limit")
              and not (mode == "review_panel" and r.get("terminal") and r["outcome"] == "changes_requested")]
    if settings is None or not opts.get("workflow_step") or not routes:
        yield None
        return
    context = dict(routes=routes, mode=mode, proposal_version=opts.get("workflow_proposal_version"))
    with tempfile.TemporaryDirectory(prefix="room-route-") as directory:
        lease = Path(directory) / "routes.json"
        selected = lease.with_name("selected.json")
        lease.write_text(json.dumps(context), encoding="utf8")
        settings["workflow_server"] = dict(command=sys.executable,
            args=["-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), str(lease)])

        def finish(reply):
            if not selected.exists():
                return None
            # Revalidate against the original dispatch snapshot, not the subprocess's copy.
            selection = json.loads(selected.read_text("utf8"), object_pairs_hook=workflow_routes.unique)
            return merge(reply, choice(context, selection))

        try:
            yield finish
        finally:
            settings.pop("workflow_server", None)


if __name__ == "__main__":
    from backend.agents.skill_reader import serve

    lease = Path(sys.argv[1])

    def call(name, args):
        try:
            context = json.loads(lease.read_text("utf8"))
        except FileNotFoundError:
            raise ValueError("本次派发已结束，旧连线不可再用") from None
        if name == LIST:
            if args != {}:
                raise ValueError("列出可选连线无需参数")
            return context
        result = choice(context, args)
        try:
            with lease.with_name("selected.json").open("x", encoding="utf8") as stream:
                json.dump(args, stream)
        except FileExistsError:
            raise ValueError("本次派发已经选线，不能重复提交或改选") from None
        return dict(selected=result["edge_id"], status="pending_turn_completion")

    serve(SERVER, TOOLS, call, object_pairs_hook=workflow_routes.unique)
