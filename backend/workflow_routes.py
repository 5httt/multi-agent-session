"""Resolve one outgoing edge of the locked graph. No dispatch or database writes here."""

from collections import Counter


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复的字段")
    return obj


def validate_policy(node):
    mode = node["mode"]
    policy = node.get("route_policy", "manual" if mode == "human" else "reviewer")
    allowed = {"manual"} if mode == "human" else {"reviewer", "auto", "manual"}
    if mode in ("round_robin", "review_panel", "worktree", "single"):
        allowed.update(("designated", "consensus", "majority"))
    if not isinstance(policy, str) or policy not in allowed:
        raise ValueError("选路策略与步骤执行模式不匹配")
    owner = node.get("route_agent")
    if policy == "designated":
        if not isinstance(owner, str) or owner not in node["agents"]:
            raise ValueError("指定选路席位必须属于当前步骤")
    elif policy == "reviewer":
        if owner is not None and (not isinstance(owner, str) or not owner.strip() or len(owner) > 80):
            raise ValueError("请指定有效的审查席位，或将 route_agent 设为 null 使用本块第一位执行席位")
    elif owner not in ("", None):
        raise ValueError("仅审查选线或指定席位策略可以设置 route_agent")
    conditions = node.get("output_conditions", {})
    if (not isinstance(conditions, dict) or set(conditions) - set(node["outputs"])
            or any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in conditions.values())):
        raise ValueError("output_conditions 必须是已声明出口到 1 至 500 字条件的映射")
    if mode == "round_robin" and {"agree", "refine"} & set(node["outputs"]):
        raise ValueError("agree、refine 保留给讨论投票，请更换出口标识")


def routes(snapshot, node, outgoing=None):
    from backend.workflow_assets import OUTPUT_LABELS
    groups = {}
    for edge in snapshot["graph"]["edges"] if outgoing is None else outgoing:
        if edge["source"] == node["id"]:
            groups.setdefault(edge["outcome"], []).append(edge)
    choices = []
    for outcome in node["outputs"]:
        label = node.get("output_labels", {}).get(outcome) or OUTPUT_LABELS.get(outcome, outcome)
        common = node.get("output_conditions", {}).get(outcome)
        for edge in groups.get(outcome, [{}]):  # A declared pause may have no wire.
            target = edge.get("target")
            dest = snapshot["nodes"].get(target, {})
            choices.append(dict(edge_id=edge.get("id"), outcome=outcome, label=edge.get("label") or label,
                                target=target, target_name=dest.get("name") or target or "暂停",
                                condition="；".join(filter(None, (common, edge.get("condition")))),
                                terminal=dest.get("mode") == "end"))
    return choices


def business_routes(node, choices):
    # A discussion limit is a scheduler decision, never an option for a reviewer.
    return [r for r in choices if node["mode"] != "round_robin" or r["outcome"] != "round_limit"]


def resolve(choices, outcome, edge_id):
    if edge_id is not None and (not isinstance(edge_id, str) or not edge_id):
        raise ValueError("每次只能选择一条连线，请提交单个 edge_id")
    if outcome is None and edge_id is None:
        raise ValueError("缺少本节点出口或连线编号")
    matches = [row for row in choices if (outcome is None or row["outcome"] == outcome)
               and (edge_id is None or row["edge_id"] == edge_id)]
    if not matches:
        raise ValueError("连线不属于本节点或与出口不匹配")
    if len(matches) != 1:
        raise ValueError("该出口有多条连线，请指定唯一的 edge_id")
    return matches[0]


def vote_outcome(node, value):
    if node["mode"] == "round_robin" and value.get("outcome") == "agree":
        return "consensus"
    return value.get("outcome")


def supporting_votes(node, votes, outcome, edge_id):
    # Votes recorded before edge IDs were introduced belong to an unambiguous old graph.
    return [v for v in votes if vote_outcome(node, v) == outcome and v.get("edge_id", edge_id) == edge_id]


def joint_choice(votes):
    """Keep the individual ballots immutable. Combine notes only for a common destination."""
    if len(votes) == 1:
        return votes[0]
    selected = dict(votes[0])
    for field in ("reason", "handoff"):
        notes = [f"@{v['agent']} {v[field]}" for v in votes if v.get(field)]
        if notes:
            selected[field] = "\n".join(notes)
    return selected


def validate_notes(value):
    for key, limit in (("reason", 1000), ("handoff", 4000)):
        field = value.get(key, "")
        if not isinstance(field, str) or len(field) > limit:
            raise ValueError(f"{key} 必须为不超过 {limit} 字的文本")


def normalize_vote(node, value):
    if any(k in value for k in ("edge_ids", "outcomes", "target", "target_id", "target_node_id", "routes")):
        raise ValueError("只能选择一个合法出口及单个 edge_id，不能直接指定目标")
    validate_notes(value)
    if "outcome" in value and not isinstance(value["outcome"], str):
        raise ValueError("结果不属于本节点出口")
    if node["mode"] == "round_robin" and value.get("outcome") == "refine":
        if "edge_id" in value:
            raise ValueError("修订方案时不能同时选择离开本块的连线")
        return None
    route = resolve(node["_routes"], vote_outcome(node, value), value.get("edge_id"))
    outcome = route["outcome"]
    if node["mode"] == "round_robin":
        if outcome == "round_limit":
            raise ValueError("只有调度器可以触发讨论轮次上限")
        if outcome == "consensus":
            outcome = "agree"
    if node["mode"] == "review_panel" and route["terminal"] and outcome == "changes_requested":
        raise ValueError("审查打回不能自动完成工作流，请选择返工连线")
    value.update(outcome=outcome, edge_id=route["edge_id"])
    return route


def decide(node, members, votes):
    """Called only after the last vote (and the merge for isolated writers)."""
    policy = node.get("route_policy", "auto")
    if policy == "manual":
        return None, "本步骤已执行，等待人工选择去向"
    if policy == "reviewer" and node.get("route_agent") and members != [node["route_agent"]]:
        return None, "本步骤只能由指定的审查人选线"
    if len(votes) != len(members) or {v["agent"] for v in votes} != set(members):
        return None, "席位投票不完整，请核对后选择去向"
    # Pre-upgrade votes may carry only an outcome. Old snapshots have a unique wire.
    keys = []
    for vote in votes:
        outcome = vote_outcome(node, vote)
        if node["mode"] == "round_robin" and outcome == "refine":
            keys.append(("refine", None))
        else:
            edge = resolve(node["_routes"], outcome, vote.get("edge_id"))
            keys.append((outcome, edge["edge_id"]))
    delegated = policy == "designated" or policy == "auto" and node["mode"] in ("worktree", "single")
    if delegated:
        owner = node.get("route_agent") if policy == "designated" else members[0]
        if owner not in members:
            return None, "指定选路席位未参与本次执行，请人工选择去向"
        index = next(i for i, v in enumerate(votes) if v["agent"] == owner)
    elif policy == "majority":
        key, count = Counter(keys).most_common(1)[0]
        if count * 2 <= len(members):
            return None, "没有一条连线获得过半票数，请人工选择去向"
        index = keys.index(key)
    else:
        if node["mode"] == "round_robin" and ("refine", None) in keys:
            return votes[keys.index(("refine", None))], None
        if len(set(keys)) != 1:
            return None, "成员选择的去向不一致，请人工选择一条连线"
        index = 0
    outcome, edge_id = keys[index]
    if node["mode"] == "review_panel" and len(set(keys)) != 1:
        if resolve(node["_routes"], outcome, edge_id)["terminal"]:
            return None, "终审未全员同意同一条结束连线，请核对后选择去向"
    if delegated:
        return votes[index], None
    return joint_choice([v for v, key in zip(votes, keys) if key == keys[index]]), None
