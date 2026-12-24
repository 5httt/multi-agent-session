"""Built-in graphs are copied before room-specific seats are assigned."""

import copy


def step(key, module, name, task, **options):
    return dict(id=key, module=module, name=name, agents=[], task=task, **options)


def sequence(*steps, returns=()):
    """Wire the main path in order. Decisions and rework edges stay explicit."""
    nodes = [dict(id="start", kind="start", name="开始"), *steps, dict(id="end", kind="end", name="结束")]
    # Fold the longest templates into two rows so four full cards fit beside the palette.
    if len(steps) == 4:
        positions = [(40, 120), (190, 100), (570, 100), (570, 330), (190, 330), (40, 350)]
    else:
        positions = [(30, 170), *((140 + 330 * i, 150) for i in range(len(steps))), (140 + 330 * len(steps), 170)]
    for node, (x, y) in zip(nodes, positions):
        node["position"] = dict(x=x, y=y)
    outcomes = {"discussion": "consensus", "approval": "approved", "review": "approved"}
    edges = []
    for source, target in zip(nodes, nodes[1:]):
        outcome = "next" if source["id"] == "start" else outcomes.get(source["module"], "completed")
        edges.append(dict(id=source["id"] + "-" + target["id"], source=source["id"],
                          outcome=outcome, target=target["id"]))
    return dict(nodes=nodes, edges=edges + list(returns))


def rework(target, **options):
    return dict(id="revise-" + target, source="review", outcome="changes_requested", target=target, loop=True, **options)


def staged_review():
    """A stage can advance without reopening a defect or ending the entire run."""
    labels = dict(stage_passed="阶段通过", approved="全部通过", changes_requested="直接返修",
                  design_conflict="方案分歧", needs_human="等待人工")
    settings = dict(outputs=list(labels), output_labels=labels, pause_outputs=[], output_conditions=dict(
        stage_passed="本阶段验收通过，仍有后续阶段。交接已验收范围、下一阶段目标和验收条件。",
        approved="整份方案的必需项全部验收通过，说明证据、遗留问题和未验证范围。",
        changes_requested="当前阶段有明确缺陷或缺少必要验证，交接复现步骤、预期和回归要求。",
        design_conflict="方案或验收标准存在分歧，交接需要讨论的具体问题和备选方案。",
        needs_human="需要用户决策或补充外部条件，说明阻塞原因和具体问题。"))
    edges = [
        dict(id="pass", source="review", outcome="approved", target="end"),
        dict(id="rework", source="review", outcome="changes_requested", target="implement",
             loop=True, source_handle="bottom", target_handle="bottom"),
        dict(id="clarify", source="review", outcome="design_conflict", target="discussion_2",
             loop=True, source_handle="bottom", target_handle="bottom"),
        dict(id="next_implement", source="review", outcome="stage_passed", target="implement",
             label="阶段通过·实现", condition="下一阶段方案已明确，直接实现。", loop=True, source_handle="top", target_handle="top"),
        dict(id="next_stage", source="review", outcome="stage_passed", target="discussion_2",
             label="阶段通过·讨论", condition="下一阶段仍需讨论细节。", loop=True, source_handle="right", target_handle="left"),
        dict(id="needs_human", source="review", outcome="needs_human", target=None, source_handle="top")]
    return settings, edges


def builtin_templates():
    base = dict(nodes=[dict(id="start", kind="start", name="开始"),
                      dict(id="implement", module="implement", agents=[], name="代码实现"),
                      dict(id="review", module="review", agents=[], name="代码审查", inputs=["implement"]),
                      dict(id="end", kind="end", name="结束")],
                edges=[dict(id="start-build", source="start", outcome="next", target="implement"),
                       dict(id="build-review", source="implement", outcome="completed", target="review"),
                       dict(id="pass", source="review", outcome="approved", target="end"),
                       dict(id="rework", source="review", outcome="changes_requested", target="implement", loop=True)])
    settings, routes = staged_review()
    discussion = dict(nodes=[
        dict(id="start", kind="start", name="开始", position=dict(x=30, y=170)),
        step("discussion", "discussion", "讨论方案", "明确目标、范围和各阶段验收条件。只补充新证据或实质分歧，方向一致就确认。",
             position=dict(x=150, y=150)),
        step("implement", "implement", "代码实现", "按方案和最新交接实现当前阶段。返修时逐项复现、修复、回归并交接验证结果。",
             position=dict(x=500, y=150)),
        dict(id="review", module="review", agents=[], name="代码审查", inputs=["discussion", "implement"],
             position=dict(x=850, y=150), **settings),
        dict(id="end", kind="end", name="结束", position=dict(x=1280, y=85)),
        step("discussion_2", "discussion", "阶段讨论", "阶段通过后只讨论下一阶段的方案和验收条件。遇到分歧时只解决审查提出的取舍。交接具体实现要求。",
             position=dict(x=1200, y=355))],
        edges=[dict(id="start-build", source="start", outcome="next", target="discussion"),
               dict(id="consensus", source="discussion", outcome="consensus", target="implement"),
               dict(id="build-review", source="implement", outcome="completed", target="review"),
               *routes, dict(id="decided", source="discussion_2", outcome="consensus", target="implement",
                             source_handle="left", target_handle="bottom")])
    quick = copy.deepcopy(discussion)
    steps = {node["id"]: node for node in quick["nodes"]}
    steps["review"].update(module="quick_review", name="快速审查")
    steps["discussion_2"].update(name="快速决策", max_rounds=1, outputs=["consensus", "round_limit"],
                                 pause_outputs=["round_limit"])

    plan = step("discussion", "discussion", "明确需求", "对照原始需求给出可选方案、取舍、边界和逐项验收条件。只讨论，不改文件。")
    gate = step("approval", "approval", "人工拍板", "确认范围和验收条件，或写明缺口退回讨论。")
    rethink = dict(id="rethink", source="approval", outcome="rejected", target="discussion", loop=True,
                   label="退回讨论", source_handle="top", target_handle="top")
    decision = copy.deepcopy(sequence(plan, gate, returns=[rethink]))
    approved = sequence(plan, gate,
        step("implement", "implement", "按定稿实现", "按已确认的方案和拍板附言完成改动，附测试结果。", inputs=["discussion", "approval"]),
        step("review", "review", "逐项验收", "以拍板范围为准，核对实现、测试与未完成项。", inputs=["discussion", "approval", "implement"]),
        returns=[rethink, rework("implement")])

    bugfix = sequence(
        step("reproduce", "inspect", "复现缺陷", "先用最小输入复现，记录环境、操作、预期、实际结果和失败证据。无法复现时列出缺失条件并暂停。"),
        step("implement", "implement", "修复与补测", "先让回归用例复现原问题，再做最小修复。交接修复前后的输出和相邻用例结果。", inputs=["reproduce"]),
        step("review", "review", "复测原问题", "按原步骤独立复测，检查边界条件。原问题仍存在时打回修复，复现条件有误时重新取证。",
             inputs=["reproduce", "implement"], outputs=["approved", "changes_requested", "invalid_case"],
             output_labels=dict(invalid_case="重新取证"), output_conditions=dict(invalid_case="复现用例与用户描述不一致。")),
        returns=[rework("implement"), dict(id="reproduce-again", source="review", outcome="invalid_case",
                                           target="reproduce", loop=True)])

    performance = sequence(
        step("baseline", "inspect", "记录基线", "固定数据量、命令、环境和目标指标。预热后重复测量并报告中位数、波动及正确性结果。缺少可比数据时暂停。"),
        step("implement", "implement", "优化瓶颈", "根据基线定位主要开销，一次只验证一个假设。保留接口和行为，记录改动、收益和代价。", inputs=["baseline"]),
        step("review", "review", "同条件复测", "用相同环境和数据量复测，与原始基线逐项对照。未达目标或正确性回退则返工，数据不可比时暂停。",
             inputs=["baseline", "implement"], outputs=["approved", "changes_requested", "incomparable"],
             output_labels=dict(incomparable="数据不可比"), pause_outputs=["incomparable"]),
        returns=[rework("implement")])

    fullstack = sequence(
        step("discussion", "discussion", "约定接口", "对齐请求、响应、错误码与示例数据，列出接口和页面各自的验收条件。"),
        step("backend", "write_backend", "实现接口", "实现约定接口，验证参数校验和错误响应，给出可运行的联调示例。", inputs=["discussion"]),
        step("frontend", "write_frontend", "接入页面", "按实际响应接入界面，覆盖加载中、空数据和错误提示。", inputs=["discussion", "backend"]),
        step("review", "review", "端到端联调", "验证完整用户路径和失败分支。按根因选择返工连线，两端都需修改时先修接口。",
             inputs=["discussion", "backend", "frontend"]),
        returns=[rework("backend", label="修接口", condition="接口、数据结构或两端契约不符。",
                        source_handle="top", target_handle="bottom"),
                 rework("frontend", label="修页面", condition="接口符合约定，仅页面、交互或显示有误。")])

    parallel = sequence(
        step("discussion", "discussion", "拆分实现与测试", "约定外部行为、测试命令和两份互不重叠的文件清单。先明确实现和测试之间的接口。"),
        step("parallel", "parallel_implement", "并行实现与补测", "只修改本人负责的文件，遵守约定接口。分别交接变更与验证记录。", inputs=["discussion"]),
        step("review", "review", "合并后验证", "在合并后的主项目中验证功能和测试，确认两个工作树的成果都已保留。", inputs=["discussion", "parallel"]),
        returns=[rework("parallel")])

    docs = sequence(
        step("implement", "implement", "编写上手文档", "从入口、依赖和实际命令核对产品能力。仅改文档，写出下载、安装、最小示例、预期输出和常见问题。"),
        step("review", "review", "按文档走一遍", "模拟首次使用，在临时目录逐条验证命令和相对链接，记录结果。不可运行的示例退回修改。", inputs=["implement"]),
        returns=[rework("implement")])
    release = sequence(
        step("inventory", "inspect", "梳理发布范围", "只读核对本次版本、变更清单、兼容性、迁移与回滚步骤，记录证据和风险。不要改文件、打标签或发布。"),
        step("review", "review", "发布前检查", "核验构建、测试、版本说明和回滚依据。发现阻塞项时暂停并列出清单。本流程不执行发布。",
             inputs=["inventory"], pause_outputs=["changes_requested"]))

    return {key: dict(id=key, name=name, description=description, category=category, scope="global", project_id=None,
                      builtin=True, revision=2 if key in ("discussion_implement", "quick_rework") else 1,
                      graph=graph, created_at=None, updated_at=None)
            for key, name, category, description, graph in (
                ("implement_review", "实现与审查", "开发", "指定执行和审查席位后开始实现，审查打回可修订。", base),
                ("discussion_implement", "讨论、实现与审查", "开发", "阶段通过后直接实现或讨论下一阶段，全部验收后结束。", discussion),
                ("quick_rework", "快速返修", "修复", "本群审查人决定去向。阶段通过可直接推进，缺陷直接修，分歧只讨论一轮。", quick),
                ("plan_decision", "方案评议与拍板", "决策", "只讨论方案。人工确认后结束，退回时带着附言继续讨论。", decision),
                ("approved_delivery", "拍板后开发", "决策", "人工确认方案后才实现。审查按已确认范围核对，缺项退回实现。", approved),
                ("bug_regression", "缺陷复现与回归", "修复", "先复现再修复。复测失败退回修复，用例不符则重新取证。", bugfix),
                ("performance_check", "性能基线与优化", "优化", "固定基线后优化并复测。结果不可比时暂停，保留原始基线。", performance),
                ("fullstack_delivery", "前后端联调", "开发", "接口先行，页面随后接入。联调后按根因退回接口或页面。", fullstack),
                ("parallel_delivery", "并行实现与测试", "开发", "两席分工作树写实现和测试，合并后统一验证。单席群改为串行执行。", parallel),
                ("docs_walkthrough", "文档上手验收", "交付", "根据真实入口写文档，再按新用户路径复跑命令、核对链接。", docs),
                ("release_check", "发布前核对", "交付", "核对版本、构建与回滚证据，发现阻塞项就暂停。不会自动发布。", release))}


def bind_seats(graph, valid, cfg):
    """Bind only copies of built-ins. Preserve room assignments, including deliberate self-review."""
    available = set(valid)
    speakers = [sid for sid in cfg["order"] if sid in available] or valid
    roles = cfg["assignments"]
    writer = roles["backend"] if roles["backend"] in available else speakers[0]
    other = next((sid for sid in valid if sid != writer), writer)
    reviewer = roles["review"] if roles["review"] in available else other
    frontend = roles["frontend"] if roles["frontend"] in available else other
    steps = {node["id"]: node for node in graph["nodes"]} if len(valid) == 1 else {}
    if "parallel" in steps:
        steps["discussion"].update(name="规划实现与测试", task="约定外部行为、实施顺序、回归范围和测试命令。")
        steps["parallel"].update(module="implement", name="单席实现与补测",
                                 task="按约定先实现功能，再补齐回归测试，分别交接验证记录。")
        steps["review"].update(name="回归验收", task="对照约定独立复跑测试，核对功能和异常路径。")
    quick = any(n.get("module") == "quick_review" for n in graph["nodes"])
    previous = []
    for node in graph["nodes"]:
        module = node.get("module")
        if module == "discussion":
            node["agents"] = [writer] if quick and node["id"] == "discussion_2" else speakers
        elif module in ("review", "quick_review"):
            node.update(agents=[reviewer], exclude_previous_writer=reviewer not in previous)
        elif module == "parallel_implement":
            candidates = [*cfg["writers"], writer, frontend, *valid]
            previous = node["agents"] = list(dict.fromkeys(s for s in candidates if s in available))[:2]
            node["agent_overrides"] = {
                previous[0]: dict(task="负责实现和必要的接口定义，不修改测试文件。"),
                previous[1]: dict(task="负责测试与测试夹具，不修改业务实现。"),
            }
        elif module in ("implement", "inspect", "write_backend", "write_frontend"):
            previous = node["agents"] = [frontend if module == "write_frontend" else writer]
