# 工作台项目架构

编码、修改范围和验收约定统一维护在 [docx/AGENTS.md](docx/AGENTS.md)。[下载启动](GUIDE.md#下载启动)在 Windows 使用 [workbench.cmd](workbench.cmd)，Linux 和 macOS 使用 [workbench](workbench)。两者在需要时校验并准备仓库内的 Python，再启动 [main.py](main.py)，默认只监听本机。更新运行时须同步核对所有目标平台的 SHA-256 和离线归档文件名。客户端扫描、版本检查与派发共用 [cli_paths.py](backend/agents/cli_paths.py) 查找命令，手动扫描仅查询指定目录。

原生 Codex 和 Claude Code 的 Fast 由 [native_modes.py](backend/agents/native_modes.py) 按项目和群席位合并。Codex 先查询当前模型能力再传单轮服务档位，Claude Code 合并进本次进程设置。借用客户端的 API 连接不继承该选项。验证见 [协议测试](tests/test_driver_events.py) 和 [权限面板测试](tests/test_native_approval_ui.cjs)。

## 工作台自更新

[版本查询和网页交接](backend/self_update.py)只访问固定仓库的正式发布页。[更新器](updater.py)负责 Git 快进、ZIP 清单校验、存档备份、试启动和回滚。[网页入口](web/js/self_update.js)与第三方客户端版本检查分开。保留原端口、存档路径和用户文件。试启动只能使用副本、系统分配的端口，禁用任务派发及外部资料库清理。回归见 [更新测试](tests/test_self_update.py)、[浏览器联调](tests/verify_update.py)。提交发布文件前按[打包步骤](GUIDE.md#正式版打包维护者)刷新清单。

## 从一条消息到一次执行

1. HTTP 服务将用户发言写入群聊时间线。全群新任务由 [workflows.py](backend/workflows.py) 的 `start_revision` 判断是否采用本群保存的画布。未设计画布的群由 [room_app.py](backend/room_app.py) 和 [framework.py](backend/framework.py) 按基础配置调度。
2. 派发时，工作台将任务、引用的发言、定稿及本次纳入的用户补充组装成输入。较早的消息通过 `READ_MESSAGE` 或 `LIST_MESSAGES` 回读。见 [room_context.py](backend/room_context.py) 和 [framework.py](backend/framework.py)。
3. 运行器按席位选定的来源与原生会话执行，把消息、工具回执和结束事件交回工作台。群聊页面通过 HTTP 和 SSE 展示结果。见 [Agent 接入](backend/agents/) 和 [网页 API 客户端](web/js/api.js)。

## 修改入口

| 要修改的行为 | 对应代码 |
| --- | --- |
| 源码与存档位置、项目路径、文件链接与快照 | [paths.py](backend/paths.py) 统一路径和命名规则，[workspace_files.py](backend/projects/workspace_files.py) 遍历目录、计算快照和预览文件 |
| 文件预览、横向滚动与自动换行 | [file_preview.js](web/js/file_preview.js) 和 [style.css](web/style.css) 让代码区同时负责横向与纵向滚动。长文件也能在可视区底部拖到行尾 |
| 终端客户端的权限与命令 | [native_modes.py](backend/agents/native_modes.py) 定义允许的选项和项目、席位两级覆盖，[native_permissions.js](web/js/native_permissions.js) 展示设置，[local_agents.py](backend/agents/local_agents.py) 和 [opencode.py](backend/agents/opencode.py) 将选项转为原生参数。Pi 的工具权限与项目文件信任分别设置 |
| 群聊阶段、席位顺序、方案版本、插话与私聊投递 | [framework.py](backend/framework.py) |
| 对接人、进度与原生插话回执 | [liaison.py](backend/liaison.py)、[对接人调度](backend/liaison_dispatch.py)、[输入框收件人](web/js/liaison.js)、[测试](tests/test_liaison.py) |
| 项目公约与编码默认值 | [项目文件校验与派发](backend/projects/project_sync.py)、[默认公约](docx/AGENTS.md)、[公约入口](web/js/project_rules.js) |
| 内置协作提醒与动态 | [六类事件](backend/trigger_presets.py)、[协作栏](web/js/coordination.js)。默认只记录，执行动作需另存规则 |
| 补充按席位送达、公开协作任务和事件规则 | [deliveries.py](backend/deliveries.py)、[coordination.py](backend/coordination.py)、[triggers.py](backend/triggers.py) |
| 终审依据、遗留问题、完成报告和底部通知 | [completion.py](backend/completion.py)、[completion.js](web/js/completion.js) |
| 预制工作流、步骤库、应用模板时的席位绑定 | [workflow_presets.py](backend/workflow_presets.py) 定义预制图与分工，[workflow_assets.py](backend/workflow_assets.py) 负责目录、版本与草稿 |
| 可编辑工作流图、运行快照、具名出口、回环、暂停与接续 | [workflows.py](backend/workflows.py)、[workflow_routes.py](backend/workflow_routes.py)、[原生回执核对](backend/agents/workflow_recovery.py) |
| 项目与群聊 API、持久化、恢复、配置继承 | [room_app.py](backend/room_app.py)、[workbench.py](backend/workbench.py) |
| 资料根目录与目录树、席位读取权限、附件引用与转交 | [library_storage.py](backend/projects/library_storage.py)、[file_library.py](backend/projects/file_library.py)、[media.py](backend/media.py) |
| 项目说明与 MCP 同步、整理文件夹、原生会话绑定、Git 工作树 | [project_sync.py](backend/projects/project_sync.py)、[library.py](backend/projects/library.py)、[chat_index.py](backend/projects/chat_index.py)、[worktree_runs.py](backend/projects/worktree_runs.py) |
| 原生 CLI 派发、续聊、工具回执和历史同步 | [drivers.py](backend/agents/drivers.py)、[native_turns.py](backend/agents/native_turns.py)、[codex_turns.py](backend/agents/codex_turns.py)、[native_history.py](backend/agents/native_history.py) |
| 运行器与模型发现、账号、Antigravity、本地 Agent 和 HTTP 提供方 | [runner_catalog.py](backend/agents/runner_catalog.py)、[agent_sources.py](backend/agents/agent_sources.py)、[antigravity.py](backend/agents/antigravity.py)、[local_agents.py](backend/agents/local_agents.py)、[model_providers.py](backend/agents/model_providers.py) |
| 聊天页、Agent 中心、成员检查器、代码视图 | [app.js](web/js/app.js)、[hub.js](web/js/hub.js)、[inspector.js](web/js/inspector.js)、[code_view.js](web/js/code_view.js) |
| 启动与客户端检查 | [room_app.py](backend/room_app.py) 处理端口复用，[workbench.py](backend/workbench.py) 按客户端后台检查。缓存只保存模型目录和版本等元数据。登录与额度以客户端本次检测为准。见 [启动检查](tests/test_startup.py)。 |
| 登录交互 | [login_session.py](backend/agents/login_session.py) 按账号和尝试编号管理授权提示，[login_terminal.py](backend/agents/login_terminal.py) 提供终端与协议管道，[login_dialog.js](web/js/login_dialog.js) 按状态显示操作。新增登录方式优先读取 ACP 声明，内置命令在 [runner_catalog.py](backend/agents/runner_catalog.py) 注册。见 [客户端登录回归](tests/test_login_clients.py)。 |
| 侧栏汇总、群聊分页与断线恢复 | [workbench.py](backend/workbench.py) 提供侧栏，[framework.py](backend/framework.py) 组装群聊视图。向前翻页用 `before`，增量读取和 SSE 用服务端返回的 `cursor`。已结束的工具记录按派发 ID 展开，首屏最后一个可见事件的编号可能小于游标。见 [增量合并](web/js/chat_sync.js) 和 [群聊测试](tests/test_chat_view.py)。 |
| 群内查找与编辑状态 | [timeline_nav.js](web/js/timeline_nav.js) 在当前公开时间线查找，按群和浏览器标签页保存阅读锚点。[app.js](web/js/app.js) 管理输入和拍板草稿，[inspector.js](web/js/inspector.js) 管理席位及流程设置，[workflow_canvas.js](web/js/workflow_canvas.js) 隔离各群的画布修改和迟到响应。 |

## 分工与数据

在画布的「步骤设置」里逐块选择执行方式。执行块的 `mode=single` 表示每次只派一席，多席时按 `agents` 顺序在项目目录接力，`cursor` 指向当前席位，后续席位接收同块已成功的回执。只有 `mode=worktree` 使用独立工作树。改动时核对 [接力与重试](tests/test_workflows.py)、[块间隔离](tests/test_canvas_edits.cjs) 和 [画布联动](tests/verify_workflow_routes.cjs)。

画布和基础流程共用 [worktree_runs.py](backend/projects/worktree_runs.py) 的并行实现。每次从磁盘建立本地 Git 快照，席位在独立工作树写入，合并后只向项目写回变更，保留原仓库的 HEAD、暂存区和远端配置。历史运行已绑定原仓库工作树的，仍沿用其旧基线。见 [并行回归](tests/test_workflow_parallel.py)。

画布并行块的外部改动核对、合并 Agent 派发、两侧分支保留与用户选择见 [workflow_merge.py](backend/workflow_merge.py)。检查写回保护和冲突弹窗时，配合 [快照测试](tests/test_merge_snapshots.py) 与 [画布测试](tests/test_canvas_edits.cjs)。

「模型与账号 → 下载与更新」使用 [client_downloads.js](web/js/client_downloads.js) 和 [release_api.py](backend/agents/release_api.py)。新增客户端需同步本机探测 [client_versions.py](backend/agents/client_versions.py)、官方版本与下载源 [client_releases.py](backend/agents/client_releases.py) 及[使用指南](GUIDE.md#环境依赖与下载)。页签加载仅读本地元数据，联网查版本由用户触发，下载交给浏览器。

DeepSeek Harness 按 `custom_cli/dsh` 接入。[安装扫描](backend/agents/installations.py) 按 Windows 安装记录或指定目录查找桌面版 DSH 和 DSHU，分别保存 `resources/runtime/cli/bin` 下的 `dsh.cmd` 和 `dsh-uncensored.cmd`，保留独立 CLI。[dsh.py](backend/agents/dsh.py) 为单次进程加载 [dsh_plugin.mjs](backend/agents/dsh_plugin.mjs)，复用客户端自己的插件和会话能力。不要把第三方 CLI 或用户配置加入源码。设置 `WORKBENCH_TEST_DSH` 指向各自启动文件可运行 [隔离回环测试](tests/test_dsh_integration.py)。

账号卡、Agent 列表、群聊与画布统一按实际客户端显示，沿用历史 Agent ID 和群内席位 ID。客户端账号与注册成员的对应关系见 [agent_sources.py](backend/agents/agent_sources.py)。本机安装识别、WorkBuddy 更新换路径和登录状态检查见 [installations.py](backend/agents/installations.py)。ACP 会话按原始选项 ID 切模型，Pi 可用本机配置或通过 [pi_provider.py](backend/agents/pi_provider.py) 绑定工作台 API。导入与派发回归见 [test_client_imports.py](tests/test_client_imports.py) 和 [test_pi_provider.py](tests/test_pi_provider.py)。

新群内置 Gemini 和 GPT 两个讨论席位，Gemini 负责汇总、审查和前端，GPT 负责后端。用户可以将当前群的席位、模型与基础流程设为所有项目的新群默认配置。开启自动范围判定时，由该群配置的审查席位决定调用哪些实现阶段。

工作台默认把数据写入仓库根目录的 `.room-data/rooms.sqlite`。`projects.path` 指向项目实际工作目录，同一项目可以有多条群聊。`rooms` 保存群聊状态，`events` 保存发言、交接与回执，`proposals` 保存方案版本，`runs` 记录每次派发。`chats` 和 `session_routes` 记录席位与原生会话的绑定，各客户端另存自己的历史。

项目会话由 [session_storage.py](backend/agents/session_storage.py) 在首次实际派发时创建。公共席位使用项目根目录下的 `.agent/sessions/`，私聊使用 `RoomService.root/private-sessions/`。并行任务仍用原项目根目录定位。账号、认证文件和客户端索引留在项目外，禁止把整个客户端主目录链接到项目内。项目文件浏览、快照和 Git 合并都要排除会话目录，保留同级规则。打开群聊不能预创建原生会话或拉起交互登录。

其余新增服务端存档统一使用 `RoomService.root`（默认 `.room-data/`，可由 `--data` 指定）。备份、运行证据和临时工作树也放在该目录下，避免在源码根目录散落数据。保留用户另选的项目和资料库路径。备份范围及例外见 [本地存档](GUIDE.md#本地存档)。

群输入框默认向对接席位发公开定向消息。`POST /api/chats/{id}/coordination` 的 `action=liaison` 选择席位，空字符串恢复自动。`chat.liaison_id` 保存手选值，`chat.liaison` 是当前收件人。沿用 `POST /api/chats/{id}/messages`，`task=liaison` 和 `targets=[席位编号]` 一起提交，收件人已变更时返回 409。无目标、无任务标记的普通消息仍按全群处理。私聊与原生授权沿用各自入口。

对接问答用 `liaison_question` 和 `liaison_reply` 标记，不消耗全群补充。忙碌时，原生进程的读循环负责发送插话。Codex、Pi、DeepSeek Harness、Antigravity 和 Claude Code 分别按原生协议核对回执。不可用时复用原席位队列与会话绑定。明确拒绝后才允许回退重排，发送中断且未确认时不自动重发。进度条只展示公开活动，额外返回的对接答复不参与原任务的工作流选线。

普通点名沿用 `user_command`。每个目标席位单独判断能否插入正在运行的非私聊任务。`LiveTurn` 在传输前将 `mention_pending` 改为 `mention_sending`，随后记录接收或未确认回执。只有客户端明确拒绝或未取走的消息可回退到同席位定向队列。独立的 `mention_reply` 不参加选线。私聊、单次参数覆盖、定向写入和审查沿用各自路径。回归见 [点名插话测试](tests/test_live_mentions.py)。

对接人直改使用本群的 `liaison_edit_seat`，默认关闭，不写入新群默认值。发送和出队都校验当前席位，只有独立的对接 `direct` 请求能取得直改提示，保留原生权限、项目公约和会话。直改与同项目写入和审查互斥。按文件快照报告路径，有变更后同一问题不能再派发。项目快照排除 `.data/*.lock` 运行锁，其他不可读文件应报告项目相对路径。见 [快照回归](tests/test_project_paths.py) 和 [对接人回归](tests/test_liaison.py)。

用户委托对接人调度独立于成员主动协作开关。模型通过末行 `[[COORDINATE …]]` 选择 `get_status`、`list_tasks`、`start_workflow`、`resume_workflow`、`supplement`、`answer_question`、`select_route`、`assign_task`、`request_review` 或 `send_message`。普通对话不触发派发，禁止按自然语言关键词猜测操作。复核当前席位、原始问题、插话确认、工作流和草稿版本。任务和 `liaison_dispatch` 回执同事务保存，每个问题只允许一次成功调度。见 [调度回归](tests/test_liaison_dispatch.py)。

画布中允许的 `[[ASK_USER]]` 标记为 `workflow_question`，兼容旧记录。对接人用 `resume_workflow` 恢复提问步骤，旧的 `supplement` 在该停点也按答复投递。普通公开提问走 [代答](backend/liaison_answers.py)，`question_id` 绑定用户原话，`target` 绑定待回答的问题。代选必须有用户明确决定，`target` 只能取冻结步骤已有的连线 ID。沿用人工操作的上限、写入和合并检查，禁止代办原生权限、私聊和分支选择。见 [公开提问](tests/test_liaison_answers.py) 和 [返工选线](tests/test_liaison_routes.py)。

画布「仅本次运行」在启动请求中传入 `graph` 和基准 `revision`。校验后只冻结本次快照，运行版本记为 0，接口返回 `temporary=true`。本群默认版本从 1 开始。临时运行暂停时不自动采用本群默认图，重新开始沿用快照。显式应用本群版本时仍检查当前步骤、版本与工作树。见 [运行快照回归](tests/test_workflow_apply.py)。

同目录的串行写入在前一个任务退出后交接。基础流程和画布的全群插话先落库，再通过当前席位的 `LiveTurn` 发送。原生客户端确认后记录 `supplement_ids`。讨论与画布返工默认不限次数，尊重已保存的上限。画布恢复时由席位核对中断的工具调用。

补充回执按执行步骤和席位核对。其他步骤引用补充只标「仅供参考」，沿用需求的重启保留原负责步骤的成功回执。撤回只处理待发部分，`events.superseded_by` 指向 `supplement_withdrawn` 事件。保留原记录和已发回执，构建请求、重试和历史查询都跳过已撤回的补充。

工作流运行中只提供暂停。暂停或交付后，群聊输入框按 `stage_actions.continuations` 的首项接续，通常是最后实际执行的步骤。用户可以改选「直接改代码」。沿用消息接口，传入当前选项的 `continuation` 或原有的 `resume_task_id`。服务端在同一事务里校验停点、保存消息、派发任务。停点已变返回 409，人工确认和人工选线不自动推进。暂停或结束后点「重新开始」会从原图首块执行，保留群工作流编号和历史。启动、账号和测试步骤见[使用指南](GUIDE.md)。

「智能接续」由 `backend/workflow_followup.py` 给本群对接人派发一次选块任务。每次派发独立收取选择，取消的回执不可复用。候选只含运行快照里实际完成的业务块。若只收到文字说明，可在同一原生会话公开请求补交一次入口和理由，不重发任务正文。提交时复核运行、停点、版本、对接人、唯一入口和理由，确认后在一个事务里发布理由并接续。失败或停止保留原交付，禁止关键词兜底或暗中重发。手动接续当前块或指定块直接执行。文件预览宽度只保存在浏览器本地。

基础串行流程的后端交接清单由 [review_files.py](backend/projects/review_files.py) 排除 Git 明确忽略且未跟踪的运行日志和带版本号的 Python 虚拟环境。若差异仅限未跟踪的既有测试报告，原审查会话可复核一次，复核通过且最终摘要一致才更新保护版本。不要扩大到忽略整个项目快照或跳过画布终审。

修改画布编排、工作流与步骤库、原生确认或工作流恢复时，先核对 [workflows.py](backend/workflows.py) 中的状态和接口。已保存工作流、群聊草稿和运行快照分别管理。修改或删除库定义不改变已启动运行。新工作流与原群聊阶段接口分离，启动时锁定整图、模块和 Agent 配置，同一群始终使用一个工作流编号。结束再开始会保存新的运行记录，重连沿用当前步骤和席位的原生会话。文件、终端和联网权限由每个原生 Agent 管理。原生确认在发起派发的频道应答，私聊可见范围和资料库授权由工作台管理。

画布步骤可自定义出口，同一出口可以有多个目标。选路只认当次快照的 `edge_id`，仅在目标唯一时兼容只报 `outcome`。原生工具在 `backend/agents/workflow_tools.py` 暂存本次派发的选择，`backend/workflow_routes.py` 校验并汇总席位意见，`backend/workflows.py` 在任务成功、必要的合并和终审完成后负责推进。一次进入最多走一条线，暂停、纠偏、投票或待人工选择都不能提前增加回环次数或生成交付报告。

讨论步骤的方案版本由工作台管理。派发时，后端把版本记入 `runs.effective_params.workflow_proposal_version`。收到回执或恢复中断任务时，后端核对派发编号和版本，旧轮次的回执不能计入新一轮。席位同意时提交 `agree`，修订时提交 `refine` 和 `proposal` 正文。文本回执和 MCP 选线均无需填写版本号，旧客户端附带的版本号会被忽略。见 [多轮讨论与重试](tests/test_workflows.py)。

工作流派发按实际执行模式和模块选择[默认阶段角色卡](backend/workflow_roles.py)，同块席位可复用。非空的席位阶段卡优先。采用的卡片记入 `runs.effective_params.stage_role_card`，不回填画布或全局角色。讨论名单取本次有效席位，接替后会更新。选线审查人核对回执，不继承原执行席的默认卡。见 [席位切换](tests/test_workflows.py) 和 [候补接替](tests/test_workflow_takeover.py)。

[审查派发](backend/workflows.py) 按审查块的实际席位和选线审查人去重。多人且没有特别分工时，提示各席优先核对他人负责的分区。上游并行分工仅作参考，不传其他席位的角色卡。旧审查块的 `exclude_previous_writer` 不再影响派发和候补。旧规则导致的空审查步骤在用户点「继续」时恢复原席位。

新块默认 `reviewer`。唯一业务去向自动交接，多个去向默认由本块 `agents[0]` 选线，显式指定的 `route_agent` 优先。节点写 `null` 可清除步骤库继承的选线人。运行快照固定实际选线人，禁止从当次发言顺序倒推第一席。执行成员只交回执，讨论先达成同版共识，并行先合并。审查人拿到回执后才有选线工具，掉线只重试审查。人工门保持人工决定，旧运行按锁定策略处理。修改此处须覆盖 [审查选线与事件](tests/test_review_interactions.py)、[工具授权](tests/test_workflow_route_tools.py) 和 [并行合并](tests/test_workflow_parallel.py)。

全群新任务由 `POST /messages` 在同一事务内保存输入、绑定附件、校验草稿和创建运行，引用本条消息并返回 `workflow_run_id`。`stage_actions.start_workflow_revision` 标明默认启动版本。基础写入暂停时，`continuations` 额外提供绑定草稿版本的 `canvas` 选项。交付后同版默认接续，新版默认从头启动。见 [群聊投递测试](tests/test_delivery_interactions.py)。

手动暂停画布时，最后一个执行任务退出后由 `adopt_at_pause` 尝试应用新版。使用保存点隔离校验失败，保留暂停和原始回执。人工决策和执行失败不触发自动应用。已暂停时可向本次运行的 actions 接口提交 `apply_draft`，带 `request_id`、`entry_id`、`run_revision` 和 `revision`。后端校验当前停点与两个版本，归档旧步骤的名称、模式和选线，保留上游交接和未改变的回环计数。当前块配置变化时新建暂停记录，只有后续块变化时保留当前投票与进度。应用本身不派发。见 [暂停改图测试](tests/test_workflow_apply.py) 和 [浏览器验收](tests/verify_presets.cjs)。

增量派发以成功回复的席位、原生会话、绑定和账号路由为准。工作流还要匹配本次运行和有效投票。角色变化与清空都要告知原会话，换会话后重新组装上下文。只在派发时精简同伴发言，保留事件和投票原文。见 [交接与消息投递](backend/deliveries.py) 和 [重试测试](tests/test_delivery_targets.py)。

画布运行处于 `waiting_human` 时，[停因说明](backend/workflow_status.py) 根据当前步骤、出口状态与派发回执生成 `wait_reason`。群聊、画布与成员运行卡共用这份说明，侧栏只展示标签。能否继续仍由当前步骤和派发状态决定。Codex 明确返回原会话已有写入者时，[原生驱动](backend/agents/codex_turns.py) 分别等 1、2、3 秒重试 `thread/resume`。只有打开同一会话后才调用 `turn/start`。持续占用时先释放另一个客户端中的会话，再点「继续」。

画布暂停后的全群补充通过阶段状态返回的 `resume_task_id` 绑定当前中断任务。保存消息与恢复步骤在同一事务内完成，停点变化返回 409。已有补充走工作流的 `resume` 操作。对接人问答、人工决策和选线保持独立。运行中的全群补充沿用 [原生插话](backend/liaison.py)，资料按席位授权仅附编号。见 [恢复测试](tests/test_workflows.py) 和 [网页验收](tests/verify_liaison.cjs)。

中断后重试只携带最后一条尚未成功投递的全群补充及其附件。「发送并继续」以本条为准，单发「继续」只作控制指令。旧补充通过 `events.superseded_by` 记录被哪条替代，保留事件、原始投递回执与资料库文件，不从提示词缓存、历史或附件引用链自动补发。原始需求、已成功的独立发言、定向消息和明确引用各自保留。见 [投递判断](backend/deliveries.py)。

每个群的成员、讨论顺序和执行分工按实际席位保存。新群可以只选扩展 Agent。登录与模型目录按席位绑定的客户端和账号解析。WorkBuddy、Kimi 等 ACP 客户端通过握手提供登录方式，通过原生会话提供模型和档位。客户端的具体模型 ID、显示名和档位分别保存。

## 项目资料库

工作台共用一个资料根文件夹。每个项目的文件字节分段保存在 `<资料根文件夹>/<项目ID>/files.sqlite3`，每次上传在开始时确定位置。更换根文件夹后，旧文件留在原盘，聊天里的资料编号仍指向原件。目录树逐层列出当前根下的内容。

项目内的群聊共享资料库。派发只带资料编号及元数据，Agent 按需列目录、读取分段或申请原件下载。项目可授权全部席位，也可按 `群聊 ID + 席位 ID` 指定。每次取下一段都重新核验。私聊附件按原频道可见性和显式转交处理。

## 工作台文件与 GitHub 上传

[.gitignore](.gitignore) 管理工作台仓库。每个在工作台里打开的项目有自己的 Git 规则。请在包含 `main.py` 和本文件的目录执行下面的命令，避免把同级的其他项目一起加入仓库。

| 文件 | 处理方式 |
| --- | --- |
| `backend/`、`web/`、`native/`、`tests/`、`assets/`、启动入口、README.md、GUIDE.md、AGENT.md | 随源码提交。保留 `native/discussion/.agents/` 下的角色说明。首页使用静态截图，标明真实运行与[模拟项目的浏览器回归](tests/verify_presets.cjs)生成的界面示例 |
| 根目录的 `docs/` | 本地设计稿、接口草稿、验收记录和附件统一放在这里。整个目录留在本机，不强制添加，公开说明不依赖其中的文件 |
| `docx/` | `AGENTS.md` 是代码实现步骤使用的默认公约，需要随源码分发。 |
| `.runtime/` | 仅提交 `package.json` 和 `package-lock.json`。各家 CLI、安装包和依赖目录留在本机。新增客户端时更新 [环境依赖与下载](GUIDE.md#环境依赖与下载) |
| `.room-data/`、SQLite 数据库、资料库、运行日志和临时目录 | 留在本机。自定义 `--data` 或资料根目录应放在仓库外，避免附带聊天、附件和其他项目 |
| 根目录的 `.gemini/`、`.claude/`、`.codex/`、`.mcp.json`、自动生成的 `CLAUDE.md` | 留在本机。只供本机使用的额外排除项可写入 `.git/info/exclude` |
| `.env`、本地密钥、安装包和缓存 | 不提交。需要说明环境变量时用只含占位值的 `.env.example` |

`.git/` 保存本地版本历史和远端信息，保留即可。忽略规则只影响未跟踪的文件，不会清理磁盘或移除历史提交。可用 `git check-ignore -v -- .room-data/rooms.sqlite` 检查规则，用 `git ls-files -ci --exclude-standard` 查找已跟踪但命中忽略规则的文件。

### 首次上传

下面以 PowerShell 和 GitHub CLI 为例。仅当本地尚无 Git 仓库且 GitHub 账号下没有同名仓库时，执行一次初始化。先核对登录账号和暂存清单。

```powershell
gh api user --jq .login
git init -b main
git add -- .gitignore .gitattributes AGENT.md AGENTS.md README.md GUIDE.md docx/AGENTS.md main.py workbench.cmd backend web native tests assets .runtime/package.json .runtime/package-lock.json
git add --chmod=+x -- workbench
git diff --cached --stat
git ls-files -- docs/
```

确认最后一条命令没有输出，并检查待提交内容中的本机路径、账号状态和调试记录。下面的命令会创建本地提交，在当前 GitHub 账号下新建公开仓库，并上传 `main` 分支。

```powershell
git commit -m "初始化 Agent Workbench"
gh repo create multi-agent-session --public --source=. --remote=origin
git push -u origin main
```

### 后续更新

只暂存本次改动。下例以更新两份维护文件为例。多台电脑协作时，在开始修改前先用 `git pull --ff-only` 同步。

```powershell
git status --short
git add -- .gitignore AGENT.md
git diff --cached
git commit -m "更新 Git 忽略规则和维护说明"
git push
```
