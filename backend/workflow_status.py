"""Describe the current workflow stop without changing dispatch or replay state."""

import re

from backend.agents import drivers


DRAFT_READY = "已应用本群默认流程，等待继续"
DRAFT_READY_MESSAGES = (DRAFT_READY, "已应用新草稿，等待继续")
DRAFT_CONFLICT_PREFIXES = ("默认流程未应用", "草稿未应用")
LEGACY_REVIEW_EXCLUSION = "排除写入者后没有可用审查席位"
SEAT_REMOVED = "执行席位已离群："


# Share one projection between the room list and the selected run. In a parallel
# block only attribute the stop to a seat when exactly one current task failed.
FIELDS = """w.error,e.node_id,e.round_no,e.route_state,e.outcome,
            t.id AS task_id,t.participant_id,t.status AS task_status,t.marker"""
JOINS = """
    LEFT JOIN workflow_entries e ON w.status='waiting_human' AND e.id=w.current_entry_id
    LEFT JOIN runs t ON t.workflow_entry_id=e.id AND t.id=CASE
      WHEN e.task_id IS NULL AND w.error LIKE '并行实现待处理%' THEN (
        SELECT max(r.id) FROM runs r WHERE r.status!='succeeded' AND r.id IN (
          SELECT max(id) FROM runs WHERE workflow_entry_id=e.id
          AND participant_id IN (SELECT value FROM json_each(e.members)) GROUP BY participant_id
        ) HAVING count(*)=1
      ) ELSE e.task_id END"""


def merge_feedback(error):
    # Earlier workflows saved both a retry instruction and the staging path
    # in the error. The run panel already provides the directory separately.
    error = error.removesuffix("。工作树已保留，可处理后重试合并。")
    if error.startswith("请在 ") and error.endswith(" 解决冲突并提交，再重试合并"):
        error = "席位间文件冲突：上次合并未结束，请先核对暂存工作树中的文件。"
    if error.startswith("并行期间本地文件已变化，未写回："):
        error = "主目录文件已变化：" + error.partition("：")[2]
    actions = {
        "席位间文件冲突": "在暂存工作树解决冲突并提交，再点「重试合并」。",
        "暂存工作树待提交": "在暂存工作树核对并提交修改，再点「重试合并」。",
        "主目录文件已变化": "请保留双方修改，在暂存工作树整合并提交。让主目录所列文件与该提交一致后点「重试合并」。",
        "主目录有未提交的修改": "妥善保存主目录的修改，确认工作区干净后点「重试合并」。",
    }
    label, _, message = error.partition("：")
    if label in actions:
        return label, message, actions[label]
    return "本地合并未完成", error, "核对 Git 状态后点「重试合并」。"


def describe(row):
    detail = drivers._diagnostic(row["error"] or "", limit=2400, multiline=True)
    route, outcome = row["route_state"], row["outcome"]

    def reason(code, label, message, action, severity="info", *, task=False):
        return dict(code=code, label=label, severity=severity, message=message, action=action,
                    detail=detail if detail != message and severity != "info" else "", node_name=row["node_name"] or row["node_id"],
                    seat=row["participant_id"] if task else None, task_id=row["task_id"] if task else None)

    # A branch decision belongs to the step, not to its last successful voter.
    if detail.startswith("合并方案待选择"):
        return reason("merge_decision", "合并方案待选择", "两个分支都已保留，主目录未被覆盖。",
                      "查看合并说明，选择保留的版本或回到开始快照重新设计。", "warning")
    if detail.startswith("本地合并已完成"):
        return reason("merged_paused", "已合并 · 已暂停", detail, "点「继续」按原工作流交接，已完成的席位不会重跑。")
    if route == "limited" and outcome == "stage_passed":
        return reason("loop_limit", "已达阶段推进上限", detail, "点「继续下一阶段」可再走一次这条连线。", "warning")
    if route == "limited" or not route and detail.startswith("已达到返工上限"):
        return reason("loop_limit", "已达返工上限", detail, "点「继续本次返工」可再走一次这条连线。", "warning")
    if outcome == "round_limit" or route == "awaiting_choice" and detail.startswith("达到轮次上限"):
        action = "请在工作流中选择下一条连线。" if route == "awaiting_choice" else "点「继续」可再讨论一轮。"
        return reason("round_limit", "已达讨论上限", f"第 {row['round_no']} 轮结束，尚未达成共识。", action, "warning")
    if route == "awaiting_choice":
        return reason("route_choice", "待选择去向", detail, "请在工作流中选择下一条连线。")
    if route == "paused" and outcome == "needs_human":
        return reason("paused_route", "等待人工决策", detail, "请补充后继续，或在工作流中选择去向。")
    if route == "paused" or detail == "出口配置为暂停":
        return reason("paused_route", "出口暂停", detail, "请在工作流中查看结果并选择去向。")
    if detail == "等待人工确认":
        return reason("human_confirmation", "待人工确认", "已到人工确认步骤。", "请在工作流中选择结果。")
    if detail.startswith(DRAFT_CONFLICT_PREFIXES):
        return reason("draft_conflict", "默认流程未应用", detail, "打开画布核对本群默认流程，或继续原来的步骤。", "warning")
    if detail.startswith(DRAFT_READY_MESSAGES):
        return reason("draft_applied", "默认流程已应用", "当前步骤已按本群默认流程更新。", "点「继续」开始执行。")
    if detail.startswith(SEAT_REMOVED):
        return reason("seat_removed", "席位已离群", detail, "请在「编辑流程」移除或更换该席位，再应用到本次运行。", "warning")
    if detail.startswith(LEGACY_REVIEW_EXCLUSION):
        return reason("no_reviewer", "审查待继续", "旧版规则曾排除参与实现的席位。",
                      "点「继续」按原配置审查，已完成的实现和合并会保留。")
    if detail.startswith("并行实现需要"):
        return reason("worktree_setup", "等待建立本地快照", "上次未能创建工作树。",
                      "点「继续」使用当前项目文件，无需先提交或上传。", "warning")
    if detail.startswith("并行实现无法创建本地快照"):
        return reason("worktree_setup", "本地快照创建失败", detail.partition("：")[2],
                      "检查本机 Git 和项目目录后重试。", "error")
    if detail.startswith("并行结果尚未合并"):
        label, detail, action = merge_feedback(detail.partition("：")[2])
        return reason("merge_failed", label, detail, action, "error")
    if row["marker"] == "stale_review" or detail.startswith(("终审时文件版本", "终审暂停期间", "无法重新核对终审")):
        return reason("stale_review", "终审需重做", "无法确认文件与终审版本一致，旧票已失效。",
                      "点「继续」让审查席位重新核对当前文件。", "warning")
    if row["marker"] == "workflow_question" or detail.startswith("成员提出问题"):
        return reason("question", "等待答复", "成员提出了问题。", "可通过对接人答复并继续，或在全群补充后继续当前步骤。", task=True)
    if row["marker"] == "invalid_result":
        return reason("invalid_result", "步骤结果无效", "未能从回复中确认有效的步骤结果。",
                      "查看详情后重试或选择出口。", "error", task=True)
    if row["task_status"] == "needs_review":
        return reason("exit_unknown", "退出状态未确认", "尚不能确认原生进程已退出。",
                      "请先确认原任务已停止，再继续。", "warning", task=True)
    if detail.startswith(("用户暂停", "所有并行席位已停止", "工作流已暂停")):
        return reason("user_pause", "已手动暂停", "当前步骤的进度已保留。", "点「继续」恢复执行。", task=True)
    if row["task_status"] == "interrupted":
        return reason("interrupted", "执行中断", detail, "确认后点「继续」恢复当前步骤。", "warning", task=True)
    parallel = detail.startswith("并行实现待处理")
    if parallel and not row["task_id"]:
        return reason("parallel_failed", "并行执行未完成", "多个席位未能完成，请展开详情查看各席位的错误。",
                      "点「继续」只重试未成功的席位。", "error")
    if row["task_status"] == "failed" and re.search(
            r"Codex thread/resume 失败：thread [\da-fA-F-]+ already has an active writer\b", detail):
        return reason("codex_busy", "Codex 会话被占用", "其他客户端正在使用同一会话，该席位本轮请求尚未发送。",
                      "请关闭占用该会话的标签页，释放后点「继续」重试当前席位。", "error", task=True)
    if row["task_status"] == "failed":
        from backend.triggers import fault
        kind = fault(detail)
        label, action = {
            "busy": ("会话被占用", "请先释放原会话，再点「继续」。"),
            "limited": ("请求被限流", "请稍后重试。"),
            "quota": ("额度不足", "请检查账号额度。"),
            "auth": ("认证失败", "请检查登录状态或 API 配置。"),
            "local_access": ("本地访问受限", "请检查本地文件占用和访问权限，处理后点「继续」。"),
            "refused": ("请求被拒绝", "请查看详情并检查客户端权限。"),
            "network": ("连接或服务异常", "请检查客户端和服务状态。"),
            "context": ("上下文超限", "请缩短输入后重试。"),
            "no_receipt": ("缺少工具回执", "请先检查上次执行结果。"),
        }.get(kind, ("执行失败", "排查后点「继续」重试当前席位。"))
        if kind in (None, "network") and re.search(r"timeout|timed out|超时", detail, re.I):
            kind, label, action = "timeout", "执行超时", "请检查上次执行结果后再继续。"
        return reason(kind or "execution_failed", label, detail[:140] + ("…" if len(detail) > 140 else ""),
                      action, "error", task=True)
    return reason("paused", "工作流已暂停", detail, "请在工作流中查看当前步骤。", "warning")


def wait_reason(db, run):
    if run["status"] == "waiting_human":
        row = db.execute(f"""
            SELECT {FIELDS},json_extract(w.snapshot,'$.nodes."'||e.node_id||'".name') AS node_name
            FROM workflow_runs w {JOINS} WHERE w.id=?""", (run["id"],)).fetchone()
        return describe(row)
