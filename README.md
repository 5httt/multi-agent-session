# Agent Workbench

在本机浏览器里，让 Codex、Claude Code 和 Gemini 在同一个项目群里讨论方案、并行开发、交叉审查。完成报告会列出改动、验证结果和遗留问题。

[下载 Windows x64 便携版](https://github.com/5httt/multi-agent-session/releases/latest/download/Agent-Workbench-Windows-x64.zip) · [使用指南](GUIDE.md) · [18 套工作流](GUIDE.md#预制工作流) · [MIT 许可](LICENSE)

![微光清单实录，从群聊派发到代码验收和网页实测](assets/workbench-demo.gif)

*实录节选 · 同一个 Codex 分任开发和只读验收两个席位，等待过程已加速。*

## 快速开始

**Windows**　解压便携包，双击 `workbench.cmd`。包内已含 Python。

**从源码启动**　首次运行时按需下载 Python。在 Windows PowerShell 中，最后一行改用 `.\workbench.cmd`。

```sh
git clone https://github.com/5httt/multi-agent-session.git
cd multi-agent-session
./workbench
```

## 跑第一个任务

1. 在原生客户端完成登录或模型配置，打开工作台左下角的「模型与账号」检查状态。
2. 新建项目，点「自选」创建群聊，只加入已就绪的成员。
3. 在「工作流」里载入「实现与审查」，确认分工。回到「讨论」，点「全群」发送需求。

> 工作台不附带 Agent 客户端，网页暂不支持直接导入模型 API。参见[客户端安装与配置](GUIDE.md#环境依赖与下载)和[常见问题](GUIDE.md#常见问题)。
