# 工作台项目架构

编码、修改范围和验收约定统一维护在 [AGENTS.md](AGENTS.md)。工作台从仓库根目录的 [main.py](main.py) 启动，默认只监听本机。

## 从一条消息到一次执行

1. HTTP 服务将用户发言写入群聊时间线。调度器根据当前阶段、席位顺序与已确认的开发范围创建运行记录。见 [room_app.py](backend/room_app.py) 和 [framework.py](backend/framework.py)。
2. 派发时，工作台将任务、引用的发言、定稿及本次纳入的用户补充组装成输入。较早的消息通过 `READ_MESSAGE` 或 `LIST_MESSAGES` 回读。见 [room_context.py](backend/room_context.py) 和 [framework.py](backend/framework.py)。
3. 运行器按席位选定的来源与原生会话执行，把消息、工具回执和结束事件交回工作台。群聊页面通过 HTTP 和 SSE 展示结果。见 [Agent 接入](backend/agents/) 和 [网页 API 客户端](web/js/api.js)。

## 修改入口

| 要修改的行为 | 对应代码 |
| --- | --- |
| 源码与存档位置、项目路径、文件链接与快照 | [paths.py](backend/paths.py) 统一路径和命名规则，[workspace_files.py](backend/projects/workspace_files.py) 遍历目录、计算快照和预览文件 |
| 群聊阶段、席位顺序、方案版本、插话与私聊投递 | [framework.py](backend/framework.py) |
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
| 侧栏汇总、群聊增量读取与断线恢复 | [workbench.py](backend/workbench.py) 提供侧栏，[framework.py](backend/framework.py) 组装群聊视图，[api.js](web/js/api.js) 续接事件流，[chat_sync.js](web/js/chat_sync.js) 合并快照和较新的事件。可用 [浏览器回归](tests/verify_web.py) 在临时群聊验证。 |
| 群内查找与编辑状态 | [timeline_nav.js](web/js/timeline_nav.js) 在当前公开时间线查找，按群和浏览器标签页保存阅读锚点。[app.js](web/js/app.js) 管理输入和拍板草稿，[inspector.js](web/js/inspector.js) 管理席位及流程设置，[workflow_canvas.js](web/js/workflow_canvas.js) 隔离各群的画布修改和迟到响应。 |

## 分工与数据

「模型与账号 → 下载与更新」使用 [client_downloads.js](web/js/client_downloads.js) 和 [release_api.py](backend/agents/release_api.py)。新增客户端需同步本机探测 [client_versions.py](backend/agents/client_versions.py)、官方版本与下载源 [client_releases.py](backend/agents/client_releases.py) 及 README。页签加载仅读本地元数据，联网查版本由用户触发，下载交给浏览器。

DeepSeek Harness 按 `custom_cli/dsh` 接入。[dsh.py](backend/agents/dsh.py) 为单次进程加载 [dsh_plugin.mjs](backend/agents/dsh_plugin.mjs)，复用客户端自己的插件和会话能力。不要把第三方 CLI 或用户配置加入源码。设置 `WORKBENCH_TEST_DSH` 指向本机 dsh 启动文件可运行 [隔离回环测试](tests/test_dsh_integration.py)。

账号卡、Agent 列表、群聊与画布统一按实际客户端显示，沿用历史 Agent ID 和群内席位 ID。客户端账号与注册成员的对应关系见 [agent_sources.py](backend/agents/agent_sources.py)。本机安装识别、WorkBuddy 更新换路径和登录状态检查见 [installations.py](backend/agents/installations.py)。ACP 会话按原始选项 ID 切模型，Pi 可用本机配置或通过 [pi_provider.py](backend/agents/pi_provider.py) 绑定工作台 API。导入与派发回归见 [test_client_imports.py](tests/test_client_imports.py) 和 [test_pi_provider.py](tests/test_pi_provider.py)。

新群内置 Gemini 和 GPT 两个讨论席位，Gemini 负责汇总、审查和前端，GPT 负责后端。用户可以将当前群的席位、模型与基础流程设为所有项目的新群默认配置。开启自动范围判定时，由该群配置的审查席位决定调用哪些实现阶段。

工作台默认把数据写入仓库根目录的 `.room-data/rooms.sqlite`。`projects.path` 指向项目实际工作目录，同一项目可以有多条群聊。`rooms` 保存群聊状态，`events` 保存发言、交接与回执，`proposals` 保存方案版本，`runs` 记录每次派发。`chats` 和 `session_routes` 记录席位与原生会话的绑定，各客户端另存自己的历史。

新增服务端存档时统一使用 `RoomService.root`（默认 `.room-data/`，可由 `--data` 指定）。备份、运行证据和临时工作树也放在该目录下，避免在源码根目录散落数据。保留用户另选的项目和资料库路径。备份范围及例外见 [本地存档](README.md#本地存档)。

同目录的串行写入在前一个任务退出后交接。普通插话先落库，派发记录用 `supplement_ids` 标明哪些补充实际送达。讨论与画布返工默认不限次数，尊重已保存的上限。画布恢复时由席位核对中断的工具调用。工作流运行中只提供暂停。暂停后继续原块。完成后原群公开发送会根据文字匹配已执行过的块，单发「继续」或点击「继续当前块」从最后实际执行的业务块接续。可指定块接续。暂停或结束后点「重新开始」会从原图首块执行，保留群工作流编号和历史。启动、账号和测试步骤见 [README](README.md)。

修改画布编排、工作流与步骤库、原生确认或工作流恢复时，先核对 [workflows.py](backend/workflows.py) 中的状态和接口。已保存工作流、群聊草稿和运行快照分别管理。修改或删除库定义不改变已启动运行。新工作流与原群聊阶段接口分离，启动时锁定整图、模块和 Agent 配置，同一群始终使用一个工作流编号。结束再开始会保存新的运行记录，重连沿用当前步骤和席位的原生会话。文件、终端和联网权限由每个原生 Agent 管理。原生确认在发起派发的频道应答，私聊可见范围和资料库授权由工作台管理。

画布步骤可自定义出口，同一出口可以有多个目标。选路只认当次快照的 `edge_id`，仅在目标唯一时兼容只报 `outcome`。原生工具在 `backend/agents/workflow_tools.py` 暂存本次派发的选择，`backend/workflow_routes.py` 校验并汇总席位意见，`backend/workflows.py` 在任务成功、必要的合并和终审完成后负责推进。一次进入最多走一条线，暂停、纠偏、投票或待人工选择都不能提前增加回环次数或生成交付报告。

每个群的成员、讨论顺序和执行分工按实际席位保存。新群可以只选扩展 Agent。登录与模型目录按席位绑定的客户端和账号解析。WorkBuddy、Kimi 等 ACP 客户端通过握手提供登录方式，通过原生会话提供模型和档位。客户端的具体模型 ID、显示名和档位分别保存。

## 项目资料库

工作台共用一个资料根文件夹。每个项目的文件字节分段保存在 `<资料根文件夹>/<项目ID>/files.sqlite3`，每次上传在开始时确定位置。更换根文件夹后，旧文件留在原盘，聊天里的资料编号仍指向原件。目录树逐层列出当前根下的内容。

项目内的群聊共享资料库。派发只带资料编号及元数据，Agent 按需列目录、读取分段或申请原件下载。项目可授权全部席位，也可按 `群聊 ID + 席位 ID` 指定。每次取下一段都重新核验。私聊附件按原频道可见性和显式转交处理。

## 工作台文件与 GitHub 上传

[.gitignore](.gitignore) 管理工作台仓库。每个在工作台里打开的项目有自己的 Git 规则。请在包含 `main.py` 和本文件的目录执行下面的命令，避免把同级的其他项目一起加入仓库。

| 文件 | 处理方式 |
| --- | --- |
| `backend/`、`web/`、`native/`、`tests/`、`assets/`、启动入口、README、AGENT.md、AGENTS.md | 随源码提交。保留 `native/discussion/.agents/` 下的角色说明。README 插图使用[模拟项目的浏览器回归](tests/verify_presets.cjs)生成 |
| 根目录的 `docs/` | 本地设计稿、接口草稿、验收记录和附件统一放在这里。整个目录留在本机，不强制添加，公开说明不依赖其中的文件 |
| `.runtime/` | 仅提交 `package.json` 和 `package-lock.json`。各家 CLI、安装包和依赖目录留在本机。新增客户端时更新 [环境依赖与下载](README.md#环境依赖与下载) |
| `.room-data/`、SQLite 数据库、资料库、运行日志和临时目录 | 留在本机。自定义 `--data` 或资料根目录应放在仓库外，避免附带聊天、附件和其他项目 |
| 根目录的 `.gemini/`、`.claude/`、`.codex/`、`.mcp.json`、自动生成的 `CLAUDE.md` | 留在本机。只供本机使用的额外排除项可写入 `.git/info/exclude` |
| `.env`、本地密钥、安装包和缓存 | 不提交。需要说明环境变量时用只含占位值的 `.env.example` |

`.git/` 保存本地版本历史和远端信息，保留即可。忽略规则只影响未跟踪的文件，不会清理磁盘或移除历史提交。可用 `git check-ignore -v -- .room-data/rooms.sqlite` 检查规则，用 `git ls-files -ci --exclude-standard` 查找已跟踪但命中忽略规则的文件。

### 首次上传

下面以 PowerShell 和 GitHub CLI 为例。仅当本地尚无 Git 仓库且 GitHub 账号下没有同名仓库时，执行一次初始化。先核对登录账号和暂存清单。

```powershell
gh api user --jq .login
git init -b main
git add -- .gitignore AGENT.md AGENTS.md README.md main.py backend web native tests assets .runtime/package.json .runtime/package-lock.json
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
