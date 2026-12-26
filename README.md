# Agent Workbench

把 Codex、Claude Code、Gemini、Pi 等助手放进同一个项目群。在本机浏览器里拖动步骤、指定成员、连接分支，自己决定谁来写代码、谁来改稿、没通过时退回哪一步。

[下载 Windows x64 便携版](https://github.com/5httt/multi-agent-session/releases/latest/download/Agent-Workbench-Windows-x64.zip) · [使用指南](GUIDE.md) · [18 套工作流](GUIDE.md#预制工作流) · [MIT 许可](LICENSE)

![订单中心工作流全景，Codex 修复导出，Pi 改写公告，Codex 复核代码与文稿](assets/order-workflow.jpg)

示例项目中，页面筛选出 2 笔已付款订单，CSV 却导出了 5 笔。Codex 修复筛选逻辑，Pi（DeepSeek）根据测试结果改写更新公告，Codex 再核对代码和文稿。绿色连线是本次执行路径，橙色虚线是备用返工路线。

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
