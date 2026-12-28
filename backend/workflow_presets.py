"""Built-in graphs are copied before room-specific seats are assigned."""

import copy


REVISED_PRESETS = {
    "discussion_implement", "quick_rework", "approved_delivery", "fullstack_delivery", "parallel_delivery",
    "release_check", "debate_verdict", "paper_revision", "source_check", "data_analysis", "meeting_minutes",
}


def step(key, module, name, task, **options):
    return dict(id=key, module=module, name=name, agents=[], task=task, **options)


def read_step(key, name, task, *inputs):
    # One author can hand off or ask for material without a separate routing turn.
    return step(key, "inspect", name, task, inputs=list(inputs), route_policy="auto",
                prompt="只读材料，在群里交付本步结果及出处，不改文件。标明推断和未知项。"
                       "收到退回意见时只修正涉及的内容，说明改了哪里，交付可复核的新结果。"
                       "仅在缺少必要材料、无法继续时选 needs_input，列出最少补充项。")


def read_workflow(*steps, name, task, fix, basis=None):
    """Correct the latest deliverable, or revisit its premise and redo dependent work."""
    labels = dict(approved="核对完成", changes_requested=fix[0], needs_human="等待人工")
    conditions = dict(approved="必要结论有依据，已说明局限。可选改进不阻塞交付。",
                      changes_requested=fix[1],
                      needs_human="缺少不可自行取得的材料或用户决定。说明卡在哪里、需要补什么，避免原样空转。")
    returns = [rework(steps[-1]["id"], source_handle="bottom", target_handle="bottom")]
    if basis:
        # After revisiting the premise, the next author also needs the judge's original objections.
        steps[-1]["inputs"].append("review")
        labels["revisit_basis"], conditions["revisit_basis"] = basis
        returns.append(rework(steps[0]["id"], outcome="revisit_basis", source_handle="top", target_handle="top"))
    returns.append(dict(id="needs_human", source="review", outcome="needs_human", target=None, source_handle="top"))
    review = step("review", "inspect", name, task, inputs=[s["id"] for s in steps], mode="review_panel",
                  route_policy="reviewer", outputs=list(labels), pause_outputs=[], output_labels=labels,
                  output_conditions=conditions,
                  prompt="只读核对原始材料和最新交付，不改文件。能补正就退回对应步骤，在正文和 handoff 中指出具体位置、"
                         "证据差异、修订要求和复核标准。复审先核对上次问题及受影响结论，不重复已解决的争议。"
                         "通过时在群里交付最终结论、依据和局限。")
    return sequence(*steps, review, returns=returns)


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
        if source.get("mode") == "review_panel":
            outcome = "approved"
        edges.append(dict(id=source["id"] + "-" + target["id"], source=source["id"],
                          outcome=outcome, target=target["id"]))
    return dict(nodes=nodes, edges=edges + list(returns))


def rework(target, outcome="changes_requested", **options):
    return dict(id="revise-" + target, source="review", outcome=outcome, target=target, loop=True, **options)


def replan(label, condition, target_handle="top"):
    return rework("discussion", outcome="design_conflict", label=label, condition=condition,
                  source_handle="top", target_handle=target_handle)


def staged_review():
    """A stage can advance without reopening a defect or ending the entire run."""
    labels = dict(stage_passed="阶段通过", approved="全部通过", changes_requested="直接返修",
                  design_conflict="方案分歧", needs_human="等待人工")
    settings = dict(outputs=list(labels), output_labels=labels, pause_outputs=[], output_conditions=dict(
        stage_passed="本阶段已达标，仍有计划内任务。交接已验收项、下阶段目标与验收条件。",
        approved="整份方案的必需项均有验收证据。列明完成依据、遗留问题和未验证范围。",
        changes_requested="本阶段存在缺陷、漏项或缺少必要验证。交接复现条件、预期和回归要求。",
        design_conflict="当前方案或验收标准有实质分歧。只交接待解决的冲突和可选做法。",
        needs_human="必须由用户决定或提供外部条件。说明影响，提出能解除阻塞的具体问题。"))
    edges = [
        dict(id="pass", source="review", outcome="approved", target="end"),
        dict(id="rework", source="review", outcome="changes_requested", target="implement",
             loop=True, source_handle="bottom", target_handle="bottom"),
        dict(id="clarify", source="review", outcome="design_conflict", target="discussion_2",
             loop=True, source_handle="bottom", target_handle="bottom"),
        dict(id="next_implement", source="review", outcome="stage_passed", target="implement",
             label="阶段通过·实现", condition="下一阶段方案已明确，直接实现。", loop=True, source_handle="top", target_handle="top"),
        dict(id="next_stage", source="review", outcome="stage_passed", target="discussion_2",
             label="阶段通过·讨论", condition="下一阶段有影响实现的取舍尚未确定。", loop=True, source_handle="right", target_handle="left"),
        dict(id="needs_human", source="review", outcome="needs_human", target=None, source_handle="top")]
    return settings, edges


def builtin_templates():
    base = dict(nodes=[dict(id="start", kind="start", name="开始"),
                      step("implement", "implement", "代码实现", "按需求做最小改动，验证正常与失败路径。交接改动位置、验证命令、实际结果和未验证项。返修只处理未达标项及其影响。"),
                      step("review", "review", "代码审查", "按需求核对改动和验证证据，复核高风险路径。必需项达标即可通过，非阻塞建议单列。退回时给出复现步骤、实际与预期差异。", inputs=["implement"]),
                      dict(id="end", kind="end", name="结束")],
                edges=[dict(id="start-build", source="start", outcome="next", target="implement"),
                       dict(id="build-review", source="implement", outcome="completed", target="review"),
                       dict(id="pass", source="review", outcome="approved", target="end"),
                       dict(id="rework", source="review", outcome="changes_requested", target="implement", loop=True)])
    settings, routes = staged_review()
    discussion = dict(nodes=[
        dict(id="start", kind="start", name="开始", position=dict(x=30, y=170)),
        step("discussion", "discussion", "讨论方案", "列明交付范围、阶段顺序和每阶段可验证的验收条件，明确首步。已有定稿就沿用，只补影响实施的缺口，方向一致即确认。",
             position=dict(x=150, y=150)),
        step("implement", "implement", "代码实现", "按方案和最新交接完成当前阶段。返修先复现再修正。按验收项列出改动位置、实测结果和未完成项，标明所属阶段。",
             position=dict(x=500, y=150)),
        step("review", "review", "代码审查", "按定稿和最新交接核对本阶段证据。本阶段达标且仍有后续阶段，选阶段通过，方案明确就直接实现。整份方案达标才选全部通过。非阻塞建议单列。",
             inputs=["discussion", "implement"],
             position=dict(x=850, y=150), **settings),
        dict(id="end", kind="end", name="结束", position=dict(x=1280, y=85)),
        step("discussion_2", "discussion", "阶段讨论", "只解决交接中影响实施的取舍，不重议已验收部分。给出选定做法、涉及范围和验收例，能执行即确认。",
             position=dict(x=1200, y=355))],
        edges=[dict(id="start-build", source="start", outcome="next", target="discussion"),
               dict(id="consensus", source="discussion", outcome="consensus", target="implement"),
               dict(id="build-review", source="implement", outcome="completed", target="review"),
               *routes, dict(id="decided", source="discussion_2", outcome="consensus", target="implement",
                             source_handle="left", target_handle="bottom")])
    quick = copy.deepcopy(discussion)
    steps = {node["id"]: node for node in quick["nodes"]}
    steps["discussion"]["task"] = "依据最新反馈确认故障、预期和最小回归用例。已有明确要求就直接确认，不重开方案讨论。"
    steps["implement"]["task"] = "按交接复现并做最小修复，只补相关回归。报告根因、修改位置和修复前后结果，说明未验证项。"
    steps["review"].update(module="quick_review", name="快速审查",
                           task="只复核返修项和受影响路径。仍有缺陷直接返修。当前阶段达标且有下一阶段选阶段通过，全部必需项达标才选全部通过。")
    steps["discussion_2"].update(name="快速决策", task="一轮内只处理交接中的分歧，给出选择、理由和验收例。仍有冲突时写明待定项，不假定已达成共识。",
                                 max_rounds=1, outputs=["consensus", "round_limit"],
                                 pause_outputs=["round_limit"])

    plan = step("discussion", "discussion", "明确需求", "只讨论，不改文件。交付推荐方案、关键取舍、范围和验收条件。退回后只修订附言涉及的部分，方向一致即确认。")
    gate = step("approval", "approval", "人工拍板", "核对范围和验收条件。确认后结束本次评议，退回时请在附言标明要修订的条款。")
    rethink = dict(id="rethink", source="approval", outcome="rejected", target="discussion", loop=True,
                   label="退回讨论", source_handle="top", target_handle="top")
    decision = copy.deepcopy(sequence(plan, gate, returns=[rethink]))
    delivery_gate = dict(gate, task="核对范围和验收条件。确认后进入实现，退回时请在附言标明要修订的条款。")
    approved = sequence(plan, delivery_gate,
        step("implement", "implement", "按定稿实现", "以拍板方案及附言为准，逐项实现。列出每项对应的改动和实测结果，标明未完成项，不扩展范围。", inputs=["discussion", "approval"]),
        step("review", "review", "逐项验收", "逐条核对拍板要求、附言与实测证据。原范围内的缺陷退回实现，列清差异及复测方法。"
             "必须改变授权范围才能交付时，交接冲突条款与影响，交由用户重新拍板。范围外建议另列。",
             inputs=["discussion", "approval", "implement"], outputs=["approved", "changes_requested", "design_conflict"]),
        returns=[rethink, rework("implement", label="按原方案修复", source_handle="bottom", target_handle="bottom"),
                 replan("重议并拍板", "已确认的要求彼此冲突或必须变更范围，需修订方案并重新确认。", "bottom")])

    bugfix = sequence(
        step("reproduce", "inspect", "复现缺陷", "按用户路径缩减为可重复的最小案例。记录环境、输入、操作、预期与实际差异及证据。无法复现时列出缺失条件并暂停。"),
        step("implement", "implement", "修复与补测", "先用回归用例复现失败，定位根因再做最小修复。交接修复位置、同一用例前后输出及相关边界结果。", inputs=["reproduce"]),
        step("review", "review", "复测原问题", "按用户原路径复测并核对相邻场景。只在复现条件不符时重新取证。缺陷仍在或引入回归时，带失败证据退回修复。",
             inputs=["reproduce", "implement"], outputs=["approved", "changes_requested", "invalid_case"],
             output_labels=dict(invalid_case="重新取证"), output_conditions=dict(invalid_case="复现用例与用户描述不一致。")),
        returns=[rework("implement"), dict(id="reproduce-again", source="review", outcome="invalid_case",
                                           target="reproduce", loop=True)])

    performance = sequence(
        step("baseline", "inspect", "记录基线", "固定输入、环境、命令、目标指标和单位。预热后重复测量，记录次数、中位数、波动及正确性结果。缺少可比基线时暂停。"),
        step("implement", "implement", "优化瓶颈", "根据基线定位主要开销，一次验证一个假设。保持接口和行为，按原口径列出改动前后数据、代价和正确性结果。", inputs=["baseline"]),
        step("review", "review", "同条件复测", "按原命令和输入复算收益，检查波动与正确性。条件不可比就暂停并指出差异，可比但未达目标或行为回退才返工。",
             inputs=["baseline", "implement"], outputs=["approved", "changes_requested", "incomparable"],
             output_labels=dict(incomparable="数据不可比"), pause_outputs=["incomparable"]),
        returns=[rework("implement")])

    fullstack = sequence(
        step("discussion", "discussion", "约定接口", "沿用已定接口，只补影响联调的分歧。交接请求、成功和错误响应示例、字段约束及双方验收路径。"),
        step("backend", "write_backend", "实现接口", "只实现约定接口。验证正常、非法参数和错误响应，交接可复跑的请求、实际状态码与响应样例。", inputs=["discussion"]),
        step("frontend", "write_frontend", "接入页面", "按约定和实际响应接入页面，检查加载、成功、空数据和报错状态。交接操作路径及结果，标明模拟验证与真实联调的区别。", inputs=["discussion", "backend"]),
        step("review", "review", "端到端联调", "从页面操作核对真实请求、响应和显示，附失败路径。接口不符或两端均有问题先修接口，仅展示或交互问题退回页面。"
             "只有接口约定本身无法满足需求才重议，写明冲突字段及验收示例。",
             inputs=["discussion", "backend", "frontend"], outputs=["approved", "changes_requested", "design_conflict"]),
        returns=[rework("backend", label="修接口", condition="接口、数据结构或两端契约不符。",
                        source_handle="top", target_handle="bottom"),
                 rework("frontend", label="修页面", condition="接口符合约定，仅页面、交互或显示有误。",
                        source_handle="bottom", target_handle="bottom"),
                 replan("重议接口", "原约定缺少必要字段、语义矛盾或无法支持用户路径。", "bottom")])

    parallel = sequence(
        step("discussion", "discussion", "拆分实现与测试", "明确接口样例、验收命令和两份互不重叠的文件清单。共享接口只归实现席位。分工可执行即确认。"),
        step("parallel", "parallel_implement", "并行实现与补测", "只改分配给自己的文件。报告改动和本地验证结果，标出依赖另一工作树、需合并后核对的项目。", inputs=["discussion"]),
        step("review", "review", "合并后验证", "在合并后的主项目核对双方变更是否保留，按约定命令检验正常与异常路径。退回时标明失败场景、归属文件和责任分工。",
             inputs=["discussion", "parallel"], outputs=["approved", "changes_requested", "design_conflict"]),
        returns=[rework("parallel", label="按分工返修", source_handle="bottom", target_handle="bottom"),
                 replan("重订计划", "原先的接口、文件分工或验收约定冲突，按原计划返修无法解决。")])

    docs = sequence(
        step("implement", "implement", "编写上手文档", "只改文档。核对实际入口与依赖，按首次使用顺序写出获取、安装、启动、最小示例、预期输出和常见报错处理，注明适用平台。"),
        step("review", "review", "按文档走一遍", "在临时目录从头按文档验证命令、结果与相对链接。退回时标明首个失败步骤、原文位置与报错，列出未验证平台。", inputs=["implement"]),
        returns=[rework("implement")])
    release = sequence(
        step("inventory", "inspect", "梳理发布范围", "只读核对版本、变更范围、兼容性、迁移和回滚步骤。交接证据位置与已知风险，标出缺项。不改文件、不打标签、不发布。"),
        step("review", "review", "发布前检查", "核对同一版本的构建、测试、发布说明和回滚依据。漏查时交接缺项、位置和核对方法。"
             "复查仍缺必要产物或授权时说明影响和解除条件。通过仅表示检查完成，不发布。",
             inputs=["inventory"], outputs=["approved", "changes_requested", "needs_human"],
             output_labels=dict(changes_requested="补查证据", needs_human="发布阻塞"),
             output_conditions=dict(changes_requested="已有资料漏查或版本对应有误，能只读补查。",
                                    needs_human="构建失败、必要产物缺失或需外部授权，无法只读解决。")),
        returns=[rework("inventory", source_handle="bottom", target_handle="bottom"),
                 dict(id="needs_human", source="review", outcome="needs_human", target=None, source_handle="top")])

    debate = read_workflow(
        read_step("affirmative", "正方立论", "界定辩题和共同判断标准。给出正方最强主张、可核对证据、关键假设和足以推翻结论的条件。"),
        read_step("negative", "反方质询", "用一句话概括正方最强主张。围绕同一标准给出反方证据、反例或替代解释，指出哪项假设因此改变。不编造反例。", "affirmative"),
        name="中立裁决", task="按共同标准比较双方最强证据，指出决定判断的事实与尚存分歧。给出结论、成立条件和下一步验证办法。允许有依据的平局，不为分胜负而追加辩论。",
        fix=("反方补证", "正方立论清楚，但质询偏离论点或反例有误，反方可据材料修正。"),
        basis=("正方回应", "共同前提不清或关键反例尚未回应。正方补正后，反方就新论据质询。"))
    edit = sequence(
        step("implement", "implement", "修改并验证", "按需求直接做最小修改并定向验证。列出修改位置、实际命令、结果和风险。无需改动时给出核验依据。"
             "缺必要条件时说明阻塞并暂停。不自行提交或推送。",
             route_policy="auto", outputs=["completed", "needs_input"], pause_outputs=["needs_input"],
             output_labels=dict(needs_input="待补充条件"),
             output_conditions=dict(completed="已满足本次要求且有可核查的验证依据。", needs_input="缺少必要条件，无法继续修改或验证。")))
    paper = read_workflow(
        read_step("diagnose", "定位论文问题", "按指定章节和修订要求，列出原段编号、逻辑或术语问题、证据缺口及修改目标。保留引用关系，缺原文时暂停。"),
        read_step("revise", "逐段修订", "按原段编号交付可直接替换的正文和简短修改理由，不覆盖原稿。保留作者立场、数据、公式和引用编号。"
                  "证据不足处标明待核实，不得编造实验、结果、引文或文献。", "diagnose"),
        name="校对原文与修订稿", task="对照原文核查含义、限定条件、数字、公式、图表和引文。按段号指出可直接采用的修订及需作者确认的具体问题。",
        fix=("修订段落", "修订目标正确，但措辞、数字、公式或引文与原文不符。"),
        basis=("重新定位", "问题定位遗漏关键段落、误判作者立场或弄错修订范围。"))
    research = read_workflow(
        read_step("sources", "检索原始资料", "明确问题、时间范围和筛选标准，优先一手资料。逐项配对主张、作者或机构、日期、链接或页码与原文依据。"
                  "搜索摘要只作线索，不得编造来源、引语或访问记录。无可靠材料时暂停。"),
        name="交叉查证", task="回看关键出处的原文、时间和适用范围，合并同源转载。逐项给出带出处的结论、冲突证据及未核实项，未打开的链接不作证据。",
        fix=("补查来源", "关键引文不符、来源过期或同源转载冒充独立证据，仍有可核查的线索。"))
    coverage = sequence(
        step("baseline", "inspect", "盘点测试缺口", "运行相关测试，记录命令、原有失败及高风险未覆盖分支。列出每个缺口的输入和预期。无测量数据时不报覆盖率。", route_policy="auto"),
        step("tests", "implement", "补齐测试", "只改测试和必要夹具，不改业务代码。按缺口补边界、异常和回归用例，记录命令及结果变化。"
             "发现产品缺陷保留最小失败证据，不放宽断言。", inputs=["baseline"]),
        step("review", "review", "独立复测", "对照基线复测新增用例，检查断言能否捕获目标故障。用例问题退回补测，真实业务缺陷附复现步骤后暂停，不自行修产品。",
             inputs=["baseline", "tests"], outputs=["approved", "changes_requested", "product_bug"],
             output_labels=dict(product_bug="发现产品缺陷"), pause_outputs=["product_bug"],
             output_conditions=dict(changes_requested="用例或夹具需要修订，或仍有可补的覆盖缺口。", product_bug="可信用例复现业务缺陷，需要单独修复。")),
        returns=[rework("tests")])
    analysis = read_workflow(
        read_step("profile", "检查数据口径", "核对数据来源、字段、单位和时间范围。列明缺失与重复处理规则及过滤前后样本量。不得上传原始数据或公开个人明细。"),
        read_step("analyze", "计算与解释", "按约定口径列出公式、分母、样本量、汇总结果和复算步骤。说明缺失对结果的影响，不编造数据或把相关性当因果。", "profile"),
        name="复算关键指标", task="从原始数据复算关键指标，逐项核对单位、分母及异常值影响。说明差异、结论与适用范围，只交付汇总，不披露个人明细。",
        fix=("修正计算", "口径正确，但公式、计算、取整或结论解释有误。"),
        basis=("重核口径", "时间范围、单位、去重或过滤条件有误，须先校正样本再重算。"))
    minutes = read_workflow(
        read_step("minutes", "整理会议记录", "按原话区分决议、未决问题和行动项，标注段落或时间戳。行动项写明交付物、负责人和期限，未明确处写待确认。"),
        name="核对决议与行动项", task="逐条核对决议、责任人和期限是否有原话支持，避免把建议写成承诺。交付纪要、去重后的行动清单和待确认项，不代为派发或发消息。",
        fix=("修正纪要", "漏记决议、归属有误或承诺无原话支持。保留原文未明确的内容为待确认。"))

    return {key: dict(id=key, name=name, description=description, category=category, scope="global", project_id=None,
                      builtin=True, revision=3 if key in REVISED_PRESETS else 2,
                      graph=graph, created_at=None, updated_at=None)
            for key, name, category, description, graph in (
                ("implement_review", "实现与审查", "开发", "指定执行和审查席位后开始实现，审查打回可修订。", base),
                ("discussion_implement", "讨论、实现与审查", "开发", "阶段通过后直接实现或讨论下一阶段，全部验收后结束。", discussion),
                ("quick_rework", "快速返修", "修复", "默认由审查块的第一位成员选线。阶段通过可直接推进，缺陷直接修，分歧只讨论一轮。", quick),
                ("plan_decision", "方案评议与拍板", "决策", "只讨论方案。人工确认后结束，退回时带着附言继续讨论。", decision),
                ("approved_delivery", "拍板后开发", "决策", "确认方案后实现。缺陷退回实现，必须变更范围时重新讨论并拍板。", approved),
                ("bug_regression", "缺陷复现与回归", "修复", "先复现再修复。复测失败退回修复，用例不符则重新取证。", bugfix),
                ("performance_check", "性能基线与优化", "优化", "固定基线后优化并复测。结果不可比时暂停，保留原始基线。", performance),
                ("fullstack_delivery", "前后端联调", "开发", "联调后按根因修接口或页面。约定本身有误时重议接口。", fullstack),
                ("parallel_delivery", "并行实现与测试", "开发", "两席分工作树实现和补测，合并验证。按分工返修，分工冲突时重订计划。单席串行。", parallel),
                ("docs_walkthrough", "文档上手验收", "交付", "根据真实入口写文档，再按新用户路径复跑命令、核对链接。", docs),
                ("release_check", "发布前核对", "交付", "漏查的版本、构建和回滚证据退回补查，缺必要产物或授权才暂停。不发布。", release),
                ("debate_verdict", "正反辩论与裁决", "决策", "正反双方举证，裁决席可要求正方回应或反方补证。允许平局，单席依次推演。", debate),
                ("direct_edit", "直接改代码", "开发", "一个席位直接修改并定向验证，不额外讨论或另派审查。", edit),
                ("paper_revision", "论文修订与核对", "写作", "保留原稿，群内交付修订稿。数字和引文有误退回改段，方向偏差重新定位。", paper),
                ("source_check", "资料检索与查证", "调研", "优先查一手资料，核对出处、时效和矛盾说法。证据有误退回补查。", research),
                ("test_coverage", "测试覆盖与补测", "测试", "记录基线、补齐测试并独立复测。发现产品缺陷时暂停，不动业务实现。", coverage),
                ("data_analysis", "数据分析与复核", "分析", "独立复算后，按差异原因退回修正计算或重核口径，再验证结论。", analysis),
                ("meeting_minutes", "会议纪要与行动项", "写作", "对照原话核对决议、负责人和期限。错漏退回修正，待确认事项单列。", minutes))}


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
        steps["discussion"].update(name="规划实现与测试", task="列出预期行为、实现顺序和回归用例。已有明确约定就直接确认。")
        steps["parallel"].update(module="implement", name="单席实现与补测",
                                 task="按约定先实现功能，再补相关回归用例。交接改动位置、测试命令和结果。")
        steps["review"].update(name="回归验收", task="按验收例复测功能和异常路径。列明覆盖范围与失败证据，区分实现问题和用例问题。")
    quick = any(n.get("module") == "quick_review" for n in graph["nodes"])
    debaters = [sid for sid in speakers if len(speakers) < 3 or sid != reviewer]
    for node in graph["nodes"]:
        module = node.get("module")
        if module == "discussion":
            node["agents"] = [writer] if quick and node["id"] == "discussion_2" else speakers
        elif module == "inspect" and node.get("mode") == "review_panel":
            node["agents"] = [reviewer]
            if "affirmative" in steps:
                node["task"] += "本次为单席推演，注明正反两方均由本人模拟，不宣称独立交叉验证。"
        elif node["id"] in ("affirmative", "negative"):
            node["agents"] = [debaters[1] if node["id"] == "negative" and len(debaters) > 1 else debaters[0]]
        elif module in ("review", "quick_review"):
            node["agents"] = [reviewer]
        elif module == "parallel_implement":
            candidates = [*cfg["writers"], writer, frontend, *valid]
            writers = node["agents"] = list(dict.fromkeys(s for s in candidates if s in available))[:2]
            node["agent_overrides"] = {
                writers[0]: dict(task="负责业务实现和共享接口，不改测试文件。交接实际接口示例和定向验证结果。"),
                writers[1]: dict(task="只写测试和必要夹具，不改业务实现。按约定接口覆盖正常、边界与异常输入，交接复跑命令。"),
            }
        elif module in ("implement", "inspect", "write_backend", "write_frontend"):
            node["agents"] = [frontend if module == "write_frontend" else writer]
