'use strict';

import { api } from './api.js';
import { paintWorkflowMotion } from './activity_motion.js';
import { waitingApprovals } from './chat_sync.js';
import { cachedRunActivity, loadRunActivity, workerSteps, workerStepsHtml } from './worker_activity.js';
import { codeWorkflowOverview, selectOverviewInCanvas, workflowNodes, workflowOverviewHtml, workflowPlaybackHtml } from './workflow_canvas.js';
import { escapeHtml, renderMarkdown } from './markdown.js';
import {
  $,
  ACTIVE_RUN_STATUSES,
  EFFORT_LABELS,
  ROLES,
  RUN_STATUS_LABELS,
  SCOPE_LABELS,
  actorBadgeHtml,
  cleanStreamText,
  extractChangedFiles,
  formatTime,
  getActiveRuns,
  getParticipantById,
  hasNativePermissions,
  parseToolEvent,
  runActions,
  reviewDecisionButtonsHtml,
  showPausedRunControls,
  runLabel,
  state,
  toast,
  waitReasonHtml,
} from './state.js';

let hooks = {
  onRefreshChat: async () => {},
  onRunAction: async () => {},
  onSendControl: async () => {},
  onReviewDecision: async () => {},
  onPauseAll: async () => {},
  onInspectRun: async () => {},
  onOpenPrivate: () => {},
  onJumpToMessage: () => {},
  onLeaveChat: () => {},
  onModeChanged: () => {},
};

const paneDrafts = new Map(); // `${chatId}:${seatId}` -> text
const paneTasks = new Map(); // `${chatId}:${seatId}` -> 'write' | 'review' | 'direct'
const paneSelectedRun = new Map(); // `${chatId}:${seatId}` -> run_id
const pendingPaneSend = new Set(); // `${chatId}:${seatId}`
let umlCollapsed = false;

const CODE_ROLES = new Set(['scope_review', 'backend', 'review', 'frontend', 'single', 'worktree', 'direct_review']);

export function initCodeView(callbacks) {
  hooks = { ...hooks, ...callbacks };
  document.querySelectorAll('[data-ws-mode]').forEach((btn) => {
    btn.onclick = () => setWorkspaceMode(btn.dataset.wsMode);
  });
}

export function setWorkspaceMode(mode) {
  const next = mode === 'code' || mode === 'workflow' ? mode : 'chat';
  if (state.workspaceMode === 'chat' && next !== 'chat') hooks.onLeaveChat();
  state.workspaceMode = next;
  const isChat = next === 'chat';
  const isCode = next === 'code';
  const isWorkflow = next === 'workflow';
  $('tab-mode-chat')?.classList.toggle('active', isChat);
  $('tab-mode-chat')?.setAttribute('aria-selected', String(isChat));
  $('tab-mode-code')?.classList.toggle('active', isCode);
  $('tab-mode-code')?.setAttribute('aria-selected', String(isCode));
  $('tab-mode-workflow')?.classList.toggle('active', isWorkflow);
  $('tab-mode-workflow')?.setAttribute('aria-selected', String(isWorkflow));
  $('scroll-view').hidden = !isChat;
  $('composer-shell').hidden = !isChat;
  $('code-workspace').hidden = !isCode;
  const wfEl = $('workflow-workspace');
  if (wfEl) wfEl.hidden = !isWorkflow;
  if (isCode) {
    renderCodeWorkspace();
  }
  hooks.onModeChanged(next);
}

export function openCodeRun(runId) {
  const run = state.chatData?.runs?.find(r => r.id === runId && r.visibility !== 'private');
  if (!run) return;
  const seatId = run.participant_id || run.actor;
  paneSelectedRun.set(`${state.activeChatId}:${seatId}`, runId);
  state.focusedCodeSeat = seatId;
  state.codeViewFilter = 'all';
  state.codeViewManualAll = true;
  setWorkspaceMode('code');
  $('code-workspace')?.querySelector(`[data-code-pane="${CSS.escape(seatId)}"]`)?.scrollIntoView({block: 'nearest'});
}

export function updateCodeModeBadge() {
  const badge = $('code-mode-badge');
  if (!badge) return;
  const chat = state.chatData?.chat;
  const runs = state.chatData?.runs || [];
  if (!chat) {
    badge.hidden = true;
    return;
  }
  const active = getActiveRuns(runs);
  const activeCode = active.filter((r) => CODE_ROLES.has(r.role));
  if (activeCode.length) {
    badge.hidden = false;
    badge.className = 'ws-mode-badge running';
    badge.textContent = `${activeCode.length} 运行中`;
  } else if (active.length) {
    badge.hidden = false;
    badge.className = 'ws-mode-badge active';
    badge.textContent = `${active.length} 活跃`;
  } else if (chat.phase === 'handoff') {
    badge.hidden = false;
    badge.className = 'ws-mode-badge warn';
    badge.textContent = '交接中';
  } else if (chat.phase === 'merge_conflict') {
    badge.hidden = false;
    badge.className = 'ws-mode-badge err';
    badge.textContent = '冲突';
  } else if (chat.phase === 'ready' && chat.contract_id) {
    badge.hidden = false;
    badge.className = 'ws-mode-badge ready';
    badge.textContent = '待执行';
  } else {
    badge.hidden = true;
  }
}

function runStatusToChainState(run, fallback = 'pending') {
  if (!run) return fallback;
  if (run.status === 'running' || run.status === 'stopping') return 'running';
  if (run.status === 'queued') return 'queued';
  if (run.status === 'completed') return 'done';
  if (run.status === 'skipped') return 'skipped';
  if (run.status === 'failed' || run.status === 'interrupted' || run.status === 'needs_review') return 'error';
  return fallback;
}

function statusChipText(st) {
  return (
    {
      running: '运行中',
      queued: '排队中',
      done: '已完成',
      error: '需处理',
      paused: '已暂停',
      conflict: '合并冲突',
      skipped: '已跳过',
      ready: '待启动',
      pending: '待执行',
    }[st] || st
  );
}

const DECISION_MODE_LABELS = {
  automatic: '自动定稿',
  manual: '人工拍板',
  unknown: '来源未知',
};

function buildTraceChainModel(trace) {
  const chat = state.chatData?.chat;
  const runs = state.chatData?.runs || [];
  const rawNodes = Array.isArray(trace?.nodes) ? trace.nodes : [];
  const runById = new Map(runs.map((r) => [Number(r.id), r]));

  const nodes = [
    {
      kind: 'initial',
      id: 'uml-start',
      title: '开始',
      status: 'done',
    },
  ];

  const traceRefs = [];
  let scope = chat?.scope || null;
  let modeLabel = '实际执行链';

  const makeRunNode = (n, idx) => {
    const runObj = runById.get(Number(n.run_id)) || null;
    const seatId = n.seat || runObj?.participant_id || runObj?.actor || '';
    const st = runObj ? runStatusToChainState(runObj) : runStatusToChainState({ status: n.status });
    const title = ROLES[n.role] || n.role || '执行';
    const subParts = [];
    if (n.retry_of) subParts.push(`接替/重试 #${n.retry_of}`);
    else if (runObj?.model_used) subParts.push(runObj.model_used);
    else if (seatId) subParts.push(getParticipantById(seatId)?.display_tag || seatId);
    const item = {
      kind: 'node',
      id: `trace-run-${n.run_id || idx}`,
      stereotype: seatId ? `@${seatId} · #${n.run_id}` : `Run #${n.run_id}`,
      title,
      sub: subParts.join(' · ') || statusChipText(st),
      seat: seatId || null,
      status: st,
      run: runObj || { id: n.run_id, status: n.status, role: n.role, seat: seatId },
      runId: n.run_id,
      resultEventId: n.result_event_id || null,
    };
    traceRefs.push({
      kind: 'run',
      label: `${title} #${n.run_id}`,
      seat: seatId,
      runId: n.run_id,
      resultEventId: n.result_event_id || null,
      status: st,
    });
    return item;
  };

  for (let i = 0; i < rawNodes.length; i++) {
    const n = rawNodes[i];
    if (n.kind === 'proposal') {
      if (n.scope) scope = n.scope;
      const st = n.status === 'approved' ? 'done' : n.status === 'rejected' ? 'paused' : 'ready';
      nodes.push({
        kind: 'node',
        id: `trace-prop-${n.proposal_id || i}`,
        stereotype: `提案 v${n.version ?? ''}`,
        title: `方案提案 #${n.event_id || n.proposal_id || ''}`,
        sub: n.status === 'approved' ? '已通过' : n.status === 'rejected' ? '已打回' : '待拍板',
        seat: null,
        status: st,
        jumpMsgId: n.event_id || null,
      });
      traceRefs.push({
        kind: 'proposal',
        label: `提案 v${n.version ?? ''}`,
        eventId: n.event_id || null,
        status: st,
      });
    } else if (n.kind === 'approval') {
      const st = n.status === 'rejected' ? 'paused' : 'done';
      nodes.push({
        kind: 'node',
        id: `trace-appr-${n.event_id || i}`,
        stereotype: '人工拍板',
        title: n.label || (n.status === 'rejected' ? '打回重议' : '确认定稿'),
        sub: n.event_id ? `发言 #${n.event_id}` : '用户决定',
        seat: null,
        status: st,
        jumpMsgId: n.event_id || null,
      });
      traceRefs.push({
        kind: 'approval',
        label: '拍板',
        eventId: n.event_id || null,
        status: st,
      });
    } else if (n.kind === 'contract') {
      if (n.scope) scope = n.scope;
      const dm = DECISION_MODE_LABELS[n.decision_mode] || n.decision_mode || '定稿';
      const inferred = n.mode_source === 'inferred' ? '（推断）' : '';
      const st = n.status === 'active' || n.status === 'frozen' || n.status === 'done' ? 'done' : 'ready';
      nodes.push({
        kind: 'node',
        id: `trace-contract-${n.event_id || i}`,
        stereotype: `${dm}${inferred}`,
        title: n.event_id ? `冻结定稿 #${n.event_id}` : '冻结定稿',
        sub: n.scope ? SCOPE_LABELS[n.scope] || n.scope : dm,
        seat: null,
        status: st,
        jumpMsgId: n.event_id || null,
      });
      traceRefs.push({
        kind: 'contract',
        label: `定稿·${dm}${inferred}`,
        eventId: n.event_id || null,
        status: st,
      });
    } else if (n.kind === 'run') {
      // Group consecutive parallel worktree runs with the same source_id into a UML Fork/Join block
      if (n.role === 'worktree') {
        const group = [n];
        while (
          i + 1 < rawNodes.length &&
          rawNodes[i + 1].kind === 'run' &&
          rawNodes[i + 1].role === 'worktree' &&
          rawNodes[i + 1].source_id === n.source_id
        ) {
          i++;
          group.push(rawNodes[i]);
        }
        if (group.length > 1) {
          modeLabel = 'Worktree 并行链';
          nodes.push({
            kind: 'fork',
            id: `trace-wt-fork-${i}`,
            label: `并行 ×${group.length}`,
            branches: group.map((gn, gi) => makeRunNode(gn, `${i}-${gi}`)),
          });
          continue;
        }
      }
      nodes.push(makeRunNode(n, i));
    } else if (n.kind === 'delivery') {
      const done = n.status === 'done';
      nodes.push({
        kind: 'final',
        id: `trace-delivery-${i}`,
        title: done ? '已完成' : '待交付',
        sub: n.event_id ? `交付 #${n.event_id}` : done ? '已完成' : '待交付',
        seat: null,
        status: done ? 'done' : chat?.phase === 'merge_conflict' ? 'conflict' : chat?.phase === 'paused' ? 'paused' : 'pending',
        jumpMsgId: n.event_id || null,
      });
      traceRefs.push({
        kind: 'delivery',
        label: done ? '已完成' : '待交付',
        eventId: n.event_id || null,
        status: done ? 'done' : 'pending',
      });
    }
  }

  return { modeLabel, scope, nodes, traceRefs, fromServerTrace: true };
}

function buildExecutionChainModel() {
  if (state.executionTrace?.nodes?.length) {
    return buildTraceChainModel(state.executionTrace);
  }
  const chat = state.chatData?.chat;
  const disc = state.discussion || chat?.discussion || {};
  const runs = state.chatData?.runs || [];
  const proposals = state.chatData?.proposals || [];
  const assignments = disc.assignments || {};

  const latestProposal = proposals[proposals.length - 1] || null;
  const approvedProposal =
    proposals.findLast((p) => p.contract_id === chat.contract_id) ||
    proposals.findLast((p) => p.status === 'approved') ||
    null;
  const rejectedCount = proposals.filter((p) => p.status === 'rejected').length;

  const nodes = [];
  const contractFrozen = Boolean(chat.contract_id);
  const discussionActive = ['discussing', 'debate', 'synthesis', 'synthesizing', 'intake'].includes(chat.phase);

  // 0. UML Initial Node
  nodes.push({
    kind: 'initial',
    id: 'uml-start',
    title: '开始',
    status: 'done',
  });

  // 1. Upstream anchor: Discussion / Contract Action
  const discussModeTag =
    disc.mode === 'parallel' ? '并行讨论' : disc.mode === 'judge' ? '裁判讨论' : '方案讨论';
  nodes.push({
    kind: 'node',
    id: 'stage-contract',
    stereotype: contractFrozen ? '定稿契约' : discussModeTag,
    title: contractFrozen ? `方案定稿 #${chat.contract_id}` : '方案讨论与汇总',
    sub: approvedProposal
      ? `Proposal v${approvedProposal.version} · 已冻结`
      : latestProposal?.status === 'pending'
        ? `Proposal v${latestProposal.version} · 待拍板`
        : discussionActive
          ? '多方讨论收敛中'
          : '等待提出需求',
    seat: null,
    status: contractFrozen
      ? 'done'
      : chat.phase === 'awaiting_approval'
        ? 'ready'
        : discussionActive && getActiveRuns(runs).length
          ? 'running'
          : 'pending',
    jumpMsgId: chat.contract_id || latestProposal?.event_id || null,
  });

  // Decision Diamond: User Approval Gate (when manual_approval or proposals exist)
  if (disc.manual_approval || proposals.length > 0 || chat.phase === 'awaiting_approval') {
    nodes.push({
      kind: 'decision',
      id: 'uml-approval-gate',
      title: '拍板?',
      passGuard: '[确认]',
      loopBackTo: 'stage-contract',
      loopGuard: rejectedCount > 0 ? `[否认 ×${rejectedCount}]` : '[否认重议]',
      loopActive: rejectedCount > 0 && !contractFrozen,
      status: contractFrozen
        ? 'done'
        : chat.phase === 'awaiting_approval'
          ? 'ready'
          : rejectedCount > 0
            ? 'paused'
            : 'pending',
    });
  }

  // 2. Optional Scope Review stage + decision diamond
  const scopeRuns = runs.filter((r) => r.role === 'scope_review');
  if (chat.phase === 'scope_review' || scopeRuns.length) {
    const lastScope = scopeRuns[scopeRuns.length - 1];
    const seatId = lastScope?.participant_id || lastScope?.actor || assignments.review;
    const scopeStatus = runStatusToChainState(lastScope, chat.phase === 'scope_review' ? 'running' : 'done');
    nodes.push({
      kind: 'node',
      id: 'stage-scope',
      stereotype: seatId ? `@${seatId}` : '待分配',
      title: '开发范围判定',
      sub: chat.scope ? `结论：${SCOPE_LABELS[chat.scope] || chat.scope}` : '判定前后端范围',
      seat: seatId,
      status: scopeStatus,
      run: lastScope,
      attempts: scopeRuns.length,
    });
    nodes.push({
      kind: 'decision',
      id: 'uml-scope-dec',
      title: '范围?',
      passGuard: chat.scope ? `[${SCOPE_LABELS[chat.scope] || chat.scope}]` : '[待定]',
      status: chat.scope && scopeStatus === 'done' ? 'done' : scopeStatus,
    });
  }

  // 3. Execution Stages (custom steps | worktree | single | serial)
  let rawPlan = null;
  if (chat.execution_plan) {
    try {
      rawPlan = typeof chat.execution_plan === 'string' ? JSON.parse(chat.execution_plan) : chat.execution_plan;
    } catch {
      rawPlan = null;
    }
  }
  const steps =
    Array.isArray(rawPlan) && rawPlan.length
      ? rawPlan
      : Array.isArray(disc.steps) && disc.steps.length
        ? disc.steps
        : null;
  const execMode = steps ? 'steps' : disc.execution || 'serial';
  const scope = chat.scope || approvedProposal?.contract_scope || latestProposal?.scope || 'fullstack';
  const contractRuns = chat.contract_id ? runs.filter((r) => r.source_id === chat.contract_id) : [];

  let modeLabel = '串行流水线';
  if (steps) {
    modeLabel = `自定义阶段 (${steps.length}步)`;
    let lastBackendId = null;
    steps.forEach((step, idx) => {
      const stageRuns = contractRuns.filter((r) => r.stage_no === idx);
      const latestRun = stageRuns[stageRuns.length - 1] || null;
      const doneByIdx = typeof chat.execution_next === 'number' && idx < chat.execution_next;
      const st = latestRun ? runStatusToChainState(latestRun) : doneByIdx ? 'done' : 'pending';
      const nodeId = `stage-step-${idx}`;
      if (step.role === 'backend') lastBackendId = nodeId;
      nodes.push({
        kind: 'node',
        id: nodeId,
        stereotype: `@${step.seat}`,
        title: `${idx + 1}. ${ROLES[step.role] || step.role}`,
        sub: step.instruction ? String(step.instruction).slice(0, 16) : getParticipantById(step.seat)?.display_tag || step.seat,
        seat: step.seat,
        status: st,
        run: latestRun,
        attempts: stageRuns.length,
      });
      if (step.role === 'review' && lastBackendId) {
        nodes.push({
          kind: 'decision',
          id: `uml-step-review-${idx}`,
          title: '通过?',
          passGuard: '[通过]',
          loopBackTo: lastBackendId,
          loopGuard: chat.fixes > 0 ? `[修复 ×${chat.fixes}]` : '[需修改]',
          loopActive: chat.fixes > 0,
          status: st === 'done' ? 'done' : st === 'running' ? 'running' : 'pending',
        });
      }
    });
  } else if (execMode === 'worktree' || contractRuns.some((r) => r.role === 'worktree')) {
    modeLabel = 'Worktree 并行写入';
    const wtRuns = contractRuns.filter((r) => r.role === 'worktree');
    const configuredWriters =
      (disc.writers && disc.writers.length ? disc.writers : null) ||
      [...new Set(wtRuns.map((r) => r.participant_id || r.actor))];
    const writerIds = configuredWriters.length
      ? configuredWriters
      : [assignments.backend, assignments.frontend].filter((v, i, a) => v && a.indexOf(v) === i);

    const branches = writerIds.map((seatId) => {
      const seatRuns = wtRuns.filter((r) => (r.participant_id || r.actor) === seatId);
      const last = seatRuns[seatRuns.length - 1] || null;
      return {
        id: `stage-wt-${seatId}`,
        stereotype: `@${seatId} · Worktree`,
        title: getParticipantById(seatId)?.display_tag || seatId,
        sub: last?.worktree ? '独立工作树' : '并行代码写入',
        seat: seatId,
        status: runStatusToChainState(last, contractFrozen && chat.phase === 'ready' ? 'ready' : 'pending'),
        run: last,
        attempts: seatRuns.length,
      };
    });
    nodes.push({
      kind: 'fork',
      id: 'stage-worktree-fork',
      label: `并发分支 ×${branches.length}`,
      branches,
    });
    const allWtDone = branches.length > 0 && branches.every((b) => b.status === 'done');
    nodes.push({
      kind: 'node',
      id: 'stage-merge',
      stereotype: 'Git 集成',
      title: '合并主分支',
      sub:
        chat.phase === 'merge_conflict'
          ? '冲突待人工处理'
          : chat.phase === 'done'
            ? '已合并提交'
            : allWtDone
              ? '待执行合并'
              : '等待并行汇合',
      seat: null,
      status:
        chat.phase === 'merge_conflict'
          ? 'conflict'
          : chat.phase === 'done'
            ? 'done'
            : allWtDone
              ? 'ready'
              : 'pending',
    });
    nodes.push({
      kind: 'decision',
      id: 'uml-merge-dec',
      title: '无冲突?',
      passGuard: '[通过]',
      loopBackTo: 'stage-merge',
      loopGuard: '[冲突解决]',
      loopActive: chat.phase === 'merge_conflict',
      status:
        chat.phase === 'merge_conflict'
          ? 'conflict'
          : chat.phase === 'done'
            ? 'done'
            : 'pending',
    });
  } else if (execMode === 'single') {
    modeLabel = '单席位写入';
    const singleRuns = contractRuns.filter((r) => r.role === 'single');
    const last = singleRuns[singleRuns.length - 1] || null;
    const seatId =
      last?.participant_id ||
      last?.actor ||
      disc.writers?.[0] ||
      (scope === 'frontend' ? assignments.frontend : assignments.backend);
    nodes.push({
      kind: 'node',
      id: 'stage-single',
      stereotype: seatId ? `@${seatId}` : '待分配',
      title: '代码写入',
      sub: getParticipantById(seatId)?.display_tag || seatId,
      seat: seatId,
      status: runStatusToChainState(last, contractFrozen && chat.phase === 'ready' ? 'ready' : 'pending'),
      run: last,
      attempts: singleRuns.length,
    });
  } else {
    // Default serial pipeline: backend -> review -> [通过?] -> frontend (filtered by scope)
    const pipeline =
      scope === 'frontend'
        ? [{ role: 'frontend', title: '前端写入', seat: assignments.frontend }]
        : scope === 'backend'
          ? [
              { role: 'backend', title: '后端写入', seat: assignments.backend },
              { role: 'review', title: '代码审查', seat: assignments.review },
            ]
          : [
              { role: 'backend', title: '后端写入', seat: assignments.backend },
              { role: 'review', title: '代码审查', seat: assignments.review },
              { role: 'frontend', title: '前端写入', seat: assignments.frontend },
            ];
    for (const stage of pipeline) {
      const roleRuns = contractRuns.filter((r) => r.role === stage.role);
      const last = roleRuns[roleRuns.length - 1] || null;
      const seatId = last?.participant_id || last?.actor || stage.seat;
      const isNextReady =
        contractFrozen &&
        chat.phase === 'ready' &&
        (chat.ready_role ? chat.ready_role === stage.role : stage === pipeline[0]);
      const st = runStatusToChainState(last, isNextReady ? 'ready' : 'pending');
      nodes.push({
        kind: 'node',
        id: `stage-${stage.role}`,
        stereotype: seatId ? `@${seatId}` : '待分配',
        title: stage.title,
        sub:
          roleRuns.length > 1
            ? `第 ${roleRuns.length} 轮${stage.role === 'backend' ? '修复' : '复核'}`
            : getParticipantById(seatId)?.display_tag || seatId,
        seat: seatId,
        status: st,
        run: last,
        attempts: roleRuns.length,
      });
      if (stage.role === 'review') {
        const passedReview =
          st === 'done' &&
          (chat.phase === 'frontend' ||
            chat.phase === 'done' ||
            contractRuns.some((r) => r.role === 'frontend'));
        nodes.push({
          kind: 'decision',
          id: 'uml-review-dec',
          title: '通过?',
          passGuard: '[通过]',
          loopBackTo: 'stage-backend',
          loopGuard: chat.fixes > 0 ? `[需修改 · 修复×${chat.fixes}]` : '[需修改]',
          loopActive: chat.fixes > 0 && !passedReview,
          status: passedReview ? 'done' : st === 'error' ? 'error' : st === 'running' ? 'running' : 'pending',
        });
      }
    }
  }

  // Ad-hoc direct code/review runs outside contract pipeline
  const directCodeRuns = runs.filter(
    (r) =>
      (r.role === 'direct_review' || (r.role === 'single' && execMode !== 'single')) &&
      (!chat.contract_id || r.source_id !== chat.contract_id),
  );
  if (directCodeRuns.length) {
    const lastDirect = directCodeRuns[directCodeRuns.length - 1];
    const seatId = lastDirect.participant_id || lastDirect.actor;
    nodes.push({
      kind: 'node',
      id: 'stage-direct-code',
      stereotype: `@${seatId} · 定向`,
      title: lastDirect.role === 'direct_review' ? '定向审查' : '定向写入',
      sub: `共 ${directCodeRuns.length} 次执行`,
      seat: seatId,
      status: runStatusToChainState(lastDirect),
      run: lastDirect,
      attempts: directCodeRuns.length,
    });
  }

  // 4. UML Activity Final Node
  nodes.push({
    kind: 'final',
    id: 'stage-done',
    title: '交付完成',
    sub:
      chat.phase === 'done'
        ? '已完成'
        : chat.phase === 'merge_conflict'
          ? '合并冲突'
          : chat.phase === 'paused'
            ? '已暂停'
            : '终态',
    seat: null,
    status:
      chat.phase === 'done'
        ? 'done'
        : chat.phase === 'merge_conflict'
          ? 'conflict'
          : chat.phase === 'paused'
            ? 'paused'
            : 'pending',
  });

  return { modeLabel, scope, nodes };
}

function truncateUml(text, maxChars) {
  const str = String(text || '');
  return str.length > maxChars ? str.slice(0, maxChars - 1) + '…' : str;
}

function edgeArrowMarker(st) {
  if (st === 'running' || st === 'queued') return 'url(#uml-arrow-active)';
  if (st === 'done') return 'url(#uml-arrow-ok)';
  if (st === 'error' || st === 'conflict') return 'url(#uml-arrow-err)';
  if (st === 'paused') return 'url(#uml-arrow-warn)';
  return 'url(#uml-arrow-default)';
}

function renderUmlActionNodeSvg(node, x, y, w, h) {
  const isFocused = Boolean(node.seat && state.focusedCodeSeat === node.seat);
  const modelStr = node.run?.model_used || node.run?.model_requested || '';
  const stereo = node.stereotype ? `«${truncateUml(node.stereotype, 18)}»` : '«活动»';
  const titleText = truncateUml(node.title, 12);
  const footText = truncateUml(modelStr || node.sub || statusChipText(node.status), 18);
  const clickable = Boolean(node.runId || node.seat || node.jumpMsgId);
  const dataAttrs = [];
  if (node.runId) dataAttrs.push(`data-trace-run-id="${node.runId}"`);
  if (node.resultEventId) dataAttrs.push(`data-trace-result-id="${node.resultEventId}"`);
  if (node.seat) dataAttrs.push(`data-focus-seat="${escapeHtml(node.seat)}"`);
  else if (node.jumpMsgId) dataAttrs.push(`data-jump-msg="${node.jumpMsgId}"`);
  const dataAttr = dataAttrs.join(' ');
  const tooltip = `${node.title} · ${statusChipText(node.status)}${node.seat ? ` (@${node.seat})` : ''}${
    node.runId ? ` · Run #${node.runId}` : ''
  }${modelStr ? ` · ${modelStr}` : ''}`;

  return `
    <g class="uml-node uml-action state-${node.status}${isFocused ? ' focused' : ''}${clickable ? ' clickable' : ''}" ${dataAttr} ${
      clickable ? 'role="button" tabindex="0"' : ''
    }>
      <title>${escapeHtml(tooltip)}</title>
      <rect class="uml-action-box" x="${x}" y="${y}" width="${w}" height="${h}" rx="12" ry="12" />
      <line class="uml-action-sep" x1="${x + 1}" y1="${y + 20}" x2="${x + w - 1}" y2="${y + 20}" />
      <text class="uml-stereo" x="${x + w / 2}" y="${y + 13.5}" text-anchor="middle">${escapeHtml(stereo)}</text>
      <text class="uml-action-title" x="${x + w / 2}" y="${y + 38}" text-anchor="middle">${escapeHtml(titleText)}</text>
      <text class="uml-action-meta" x="${x + w / 2}" y="${y + 53}" text-anchor="middle">${escapeHtml(footText)}</text>
      <circle class="uml-status-dot state-${node.status}" cx="${x + w - 11}" cy="${y + 10}" r="3.6" />
    </g>
  `;
}

export function renderUmlActivitySvg(chainModel) {
  const items = chainModel.nodes || [];
  const maxForkBranches = items.reduce(
    (max, it) => (it.kind === 'fork' ? Math.max(max, it.branches.length) : max),
    1,
  );
  const loopDecisions = items.filter((it) => it.kind === 'decision' && it.loopBackTo);

  const ACT_W = 148;
  const ACT_H = 62;
  const FORK_ACT_W = 152;
  const FORK_ACT_H = 58;
  const BRANCH_STEP = 72;
  const DEC_W = 58;
  const DEC_H = 44;
  const BAR_W = 6;
  const GAP_STD = 44;
  const GAP_GUARD = 64;

  const forkHalfH = maxForkBranches > 1 ? ((maxForkBranches - 1) * BRANCH_STEP) / 2 + FORK_ACT_H / 2 : ACT_H / 2;
  const mainY = Math.max(54, Math.ceil(forkHalfH + 18));
  const loopBaseOffset = Math.max(ACT_H / 2 + 22, forkHalfH + 14);
  const bottomNeed = Math.max(
    forkHalfH + 24,
    loopDecisions.length ? loopBaseOffset + (loopDecisions.length - 1) * 26 + 22 : 42,
  );
  const svgH = Math.ceil(mainY + bottomNeed);

  // Compute deterministic coordinates for every UML item
  const placed = [];
  const byId = new Map();
  let x = 22;

  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    if (i > 0) {
      const prev = items[i - 1];
      x += prev.kind === 'decision' && prev.passGuard ? GAP_GUARD : GAP_STD;
    }
    let box;
    if (item.kind === 'initial') {
      box = { item, x, y: mainY - 10, w: 20, h: 20, cx: x + 10, cy: mainY, outX: x + 20, inX: x };
      x += 20;
    } else if (item.kind === 'final') {
      box = { item, x, y: mainY - 12, w: 24, h: 24, cx: x + 12, cy: mainY, outX: x + 24, inX: x };
      x += 24;
    } else if (item.kind === 'decision') {
      box = {
        item,
        x,
        y: mainY - DEC_H / 2,
        w: DEC_W,
        h: DEC_H,
        cx: x + DEC_W / 2,
        cy: mainY,
        inX: x,
        outX: x + DEC_W,
      };
      x += DEC_W;
    } else if (item.kind === 'fork') {
      const forkX = x;
      const actX = forkX + BAR_W + 26;
      const joinX = actX + FORK_ACT_W + 26;
      const totalW = joinX + BAR_W - forkX;
      const k = Math.max(1, item.branches.length);
      const span = (k - 1) * BRANCH_STEP;
      const firstCy = mainY - span / 2;
      const branchBoxes = item.branches.map((b, idx) => {
        const cy = firstCy + idx * BRANCH_STEP;
        return { item: b, x: actX, y: cy - FORK_ACT_H / 2, w: FORK_ACT_W, h: FORK_ACT_H, cx: actX + FORK_ACT_W / 2, cy };
      });
      box = {
        item,
        x: forkX,
        y: firstCy - FORK_ACT_H / 2,
        w: totalW,
        h: span + FORK_ACT_H,
        cx: forkX + totalW / 2,
        cy: mainY,
        inX: forkX,
        outX: joinX + BAR_W,
        forkX,
        joinX,
        barTop: firstCy - 18,
        barBottom: firstCy + span + 18,
        branchBoxes,
      };
      x += totalW;
    } else {
      box = {
        item,
        x,
        y: mainY - ACT_H / 2,
        w: ACT_W,
        h: ACT_H,
        cx: x + ACT_W / 2,
        cy: mainY,
        inX: x,
        outX: x + ACT_W,
      };
      x += ACT_W;
    }
    placed.push(box);
    byId.set(item.id, box);
  }

  const svgW = Math.max(540, x + 28);
  const edgeSvg = [];
  const nodeSvg = [];

  // Forward edges between sequential UML items
  for (let i = 0; i < placed.length - 1; i++) {
    const a = placed[i];
    const b = placed[i + 1];
    const nextStatus = b.item.kind === 'fork'
      ? (b.item.branches.some((br) => br.status === 'running')
          ? 'running'
          : b.item.branches.every((br) => br.status === 'done')
            ? 'done'
            : 'pending')
      : b.item.status;
    const edgeStatus =
      nextStatus === 'running' || nextStatus === 'queued'
        ? 'running'
        : nextStatus === 'conflict' || nextStatus === 'error'
          ? 'error'
          : a.item.status === 'done' && nextStatus !== 'pending'
            ? 'done'
            : 'pending';
    const x1 = a.outX;
    const x2 = b.inX - 2;
    edgeSvg.push(
      `<line class="uml-edge state-${edgeStatus}" x1="${x1}" y1="${mainY}" x2="${x2}" y2="${mainY}" marker-end="${edgeArrowMarker(
        edgeStatus,
      )}" />`,
    );
    if (a.item.kind === 'decision' && a.item.passGuard) {
      const gx = (x1 + x2) / 2;
      edgeSvg.push(
        `<text class="uml-guard state-${edgeStatus}" x="${gx}" y="${mainY - 8}" text-anchor="middle">${escapeHtml(
          a.item.passGuard,
        )}</text>`,
      );
    }
  }

  // Loopback orthogonal edges from decision diamonds (e.g., [否认重议], [需修改], [冲突解决])
  let loopIdx = 0;
  for (const box of placed) {
    if (box.item.kind !== 'decision' || !box.item.loopBackTo) continue;
    const target = byId.get(box.item.loopBackTo);
    if (!target) continue;
    const loopY = Math.round(mainY + loopBaseOffset + loopIdx * 26);
    loopIdx++;
    const startX = box.cx;
    const startY = box.cy + DEC_H / 2;
    const endX = target.cx;
    const endY = target.y + target.h + 2;
    const r = 7;
    const dir = endX < startX ? -1 : 1;
    const d =
      Math.abs(startX - endX) < 12
        ? `M ${startX} ${startY} L ${startX} ${loopY} L ${startX - 42} ${loopY} L ${startX - 42} ${endY}`
        : `M ${startX} ${startY} L ${startX} ${loopY - r} Q ${startX} ${loopY} ${startX + dir * r} ${loopY} L ${
            endX - dir * r
          } ${loopY} Q ${endX} ${loopY} ${endX} ${loopY - r} L ${endX} ${endY}`;
    const loopState =
      box.item.status === 'conflict'
        ? 'error'
        : box.item.loopActive
          ? 'paused'
          : 'pending';
    const labelX = (startX + endX) / 2;
    const guardText = box.item.loopGuard || '[回退]';
    const pillW = Math.max(54, guardText.length * 8.5 + 14);
    edgeSvg.push(`
      <path class="uml-edge uml-loop-edge state-${loopState}" d="${d}" fill="none" marker-end="${edgeArrowMarker(
        loopState,
      )}" />
      <rect class="uml-guard-pill state-${loopState}" x="${labelX - pillW / 2}" y="${loopY - 9}" width="${pillW}" height="18" rx="9" />
      <text class="uml-guard state-${loopState}" x="${labelX}" y="${loopY + 3.5}" text-anchor="middle">${escapeHtml(
        guardText,
      )}</text>
    `);
  }

  // Render UML Nodes
  for (const box of placed) {
    const it = box.item;
    if (it.kind === 'initial') {
      nodeSvg.push(`
        <g class="uml-node uml-initial">
          <title>UML 起始节点</title>
          <circle class="uml-initial-dot" cx="${box.cx}" cy="${box.cy}" r="8.5" />
          <text class="uml-caption" x="${box.cx}" y="${box.cy + 23}" text-anchor="middle">${escapeHtml(it.title)}</text>
        </g>
      `);
    } else if (it.kind === 'final') {
      const clickable = Boolean(it.jumpMsgId);
      nodeSvg.push(`
        <g class="uml-node uml-final state-${it.status}${clickable ? ' clickable' : ''}" ${
          clickable ? `data-jump-msg="${it.jumpMsgId}" role="button" tabindex="0"` : ''
        }>
          <title>${escapeHtml(`${it.title} · ${it.sub || ''}`)}</title>
          <circle class="uml-final-outer" cx="${box.cx}" cy="${box.cy}" r="11.5" />
          <circle class="uml-final-inner" cx="${box.cx}" cy="${box.cy}" r="6.8" />
          <text class="uml-caption" x="${box.cx}" y="${box.cy + 25}" text-anchor="middle">${escapeHtml(it.title)}</text>
        </g>
      `);
    } else if (it.kind === 'decision') {
      const pts = `${box.cx},${box.cy - DEC_H / 2} ${box.cx + DEC_W / 2},${box.cy} ${box.cx},${box.cy + DEC_H / 2} ${
        box.cx - DEC_W / 2
      },${box.cy}`;
      nodeSvg.push(`
        <g class="uml-node uml-decision state-${it.status}">
          <title>${escapeHtml(`判断节点：${it.title}`)}</title>
          <polygon class="uml-diamond" points="${pts}" />
          <text class="uml-decision-label" x="${box.cx}" y="${box.cy + 4}" text-anchor="middle">${escapeHtml(it.title)}</text>
        </g>
      `);
    } else if (it.kind === 'fork') {
      const barH = Math.max(36, box.barBottom - box.barTop);
      // Orthogonal elbows from Fork Bar -> Branches -> Join Bar
      for (const br of box.branchBoxes) {
        const bState = br.item.status;
        const forkOutX = box.forkX + BAR_W;
        const joinInX = box.joinX;
        const midL = forkOutX + 12;
        const midR = joinInX - 12;
        edgeSvg.push(
          `<path class="uml-edge state-${bState}" d="M ${forkOutX} ${br.cy} L ${midL} ${br.cy} L ${
            br.x - 2
          } ${br.cy}" fill="none" marker-end="${edgeArrowMarker(bState)}" />`,
          `<path class="uml-edge state-${bState}" d="M ${br.x + br.w} ${br.cy} L ${midR} ${br.cy} L ${
            joinInX - 2
          } ${br.cy}" fill="none" marker-end="${edgeArrowMarker(bState)}" />`,
        );
        nodeSvg.push(renderUmlActionNodeSvg(br.item, br.x, br.y, br.w, br.h));
      }
      nodeSvg.push(`
        <g class="uml-node uml-sync-bar">
          <title>UML 并发分叉条 (Fork)</title>
          <rect class="uml-bar" x="${box.forkX}" y="${box.barTop}" width="${BAR_W}" height="${barH}" rx="2.5" />
          <text class="uml-caption" x="${box.forkX + BAR_W / 2}" y="${box.barTop - 6}" text-anchor="middle">Fork</text>
        </g>
        <g class="uml-node uml-sync-bar">
          <title>UML 并发汇合条 (Join)</title>
          <rect class="uml-bar" x="${box.joinX}" y="${box.barTop}" width="${BAR_W}" height="${barH}" rx="2.5" />
          <text class="uml-caption" x="${box.joinX + BAR_W / 2}" y="${box.barTop - 6}" text-anchor="middle">Join</text>
        </g>
      `);
    } else {
      nodeSvg.push(renderUmlActionNodeSvg(it, box.x, box.y, box.w, box.h));
    }
  }

  return `
    <svg class="uml-svg" viewBox="0 0 ${svgW} ${svgH}" width="${svgW}" height="${svgH}" role="img" aria-label="UML 整体运行活动图">
      <defs>
        <marker id="uml-arrow-default" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--text-muted)" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="uml-arrow-ok" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--ok)" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="uml-arrow-active" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--gemini)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="uml-arrow-err" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--err)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="uml-arrow-warn" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--warn)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
      </defs>
      <g class="uml-edges">${edgeSvg.join('')}</g>
      <g class="uml-nodes">${nodeSvg.join('')}</g>
    </svg>
  `;
}

function collectSplitSeats(chainModel, flow) {
  const chat = state.chatData?.chat;
  const participants = state.chatData?.participants || [];
  const runs = state.chatData?.runs || [];
  const activeRuns = getActiveRuns(runs);
  const activeSeatSet = new Set(activeRuns.map((r) => r.participant_id || r.actor));

  // Ordered priority: 1) active seats, 2) chain seats, 3) seats with code runs, 4) all participants
  const seatIds = [];
  const addSeat = (id) => {
    if (id && !seatIds.includes(id)) seatIds.push(id);
  };

  for (const r of activeRuns) addSeat(r.participant_id || r.actor);
  if (runs.some(r => r.visibility !== 'private' && (r.participant_id || r.actor) === state.focusedCodeSeat)) addSeat(state.focusedCodeSeat);
  if (flow?.graph) for (const node of workflowNodes(flow.graph, flow)) node.agents.forEach(addSeat);
  for (const item of chainModel?.nodes || []) {
    if (item.kind === 'node' && item.seat) addSeat(item.seat);
    else if (item.kind === 'fork') {
      for (const b of item.branches) addSeat(b.seat);
    }
  }
  if (!flow) for (const r of runs) {
    if (CODE_ROLES.has(r.role)) addSeat(r.participant_id || r.actor);
  }
  if (!seatIds.length) {
    for (const p of participants) addSeat(p.id);
  }

  // Adaptive layout: when only 1 active run exists and filter wasn't explicitly set to 'all',
  // keep a focused single compact card; split side-by-side when 2+ parallel runs are active.
  let filtered;
  if (state.codeViewFilter === 'active' && activeSeatSet.size > 0) {
    filtered = seatIds.filter((id) => activeSeatSet.has(id));
  } else if (state.codeViewFilter !== 'all' && activeSeatSet.size >= 1) {
    filtered = seatIds.filter((id) => activeSeatSet.has(id));
  } else if (activeSeatSet.size === 1 && !state.codeViewManualAll) {
    filtered = seatIds.filter((id) => activeSeatSet.has(id));
  } else {
    filtered = seatIds;
  }

  return { seatIds: filtered, allSeatCount: seatIds.length, activeSeatSet };
}

function renderStreamContentHtml(run, runEvents, reason) {
  const buf = run ? state.streamBuffers.get(run.id) : null;
  const isActive = run && Object.hasOwn(ACTIVE_RUN_STATUSES, run.status);
  const partial = buf?.text || runEvents.filter(e => e.kind === 'delta' && e.event_type !== 'reasoning_delta').map(e => e.text).join('');
  const reply = runEvents.findLast(e => (e.kind === 'message' || e.kind === 'published') && !['native_approval', 'agent_question'].includes(e.event_type));

  if (isActive) {
    const cleaned = cleanStreamText(partial);
    const toolEvents = runEvents.filter((e) => e.kind === 'tool' || e.event_type === 'progress');
    const lastToolEv = toolEvents.length ? toolEvents[toolEvents.length - 1] : null;
    const latestTool = buf?.lastTool || (lastToolEv ? parseToolEvent(lastToolEv.text, lastToolEv.tool_receipt) : null);
    const liveOpText = latestTool
      ? [latestTool.label, latestTool.status, latestTool.target].filter(Boolean).join(' · ')
      : run.status === 'queued'
        ? '已加入队列，等待调度…'
        : '等待成员回复…';

    return `
      <div class="code-pane-thought-head"><span class="thought-badge live"><span class="status-dot ok pulse"></span>当前想法</span></div>
      <div class="code-pane-stream-body md-body" data-pane-stream-run="${run.id}">
        ${
          cleaned
            ? `${renderMarkdown(cleaned)}<span class="stream-caret" aria-hidden="true"></span>`
            : `<div class="pane-placeholder-live">${escapeHtml(liveOpText)}<span class="stream-caret" aria-hidden="true"></span></div>`
        }
      </div>
    `;
  }

  if (reason) {
    const previous = cleanStreamText(reply?.text || partial);
    return (previous ? `<div class="code-pane-stream-body md-body">${renderMarkdown(previous)}</div>` : '')
      + waitReasonHtml(reason);
  }
  if (run && ['failed', 'interrupted', 'needs_review'].includes(run.status)) {
    const errEvent = runEvents.findLast((e) => e.kind === 'error');
    const errText = run.error || errEvent?.text || '本轮执行未完成';
    const partialText = cleanStreamText(reply?.text || partial);
    return `
      <div class="code-pane-thought-head">
        <span class="thought-badge err">${escapeHtml(RUN_STATUS_LABELS[run.status] || run.status)}</span>
        <span class="mono" style="font-size:11px;color:var(--text-muted)">Run #${run.id}</span>
      </div>
      ${partialText ? `<div class="code-pane-stream-body md-body">${renderMarkdown(partialText)}</div>` : ''}
      <div class="pane-error-box">${escapeHtml(errText)}</div>
    `;
  }

  if (run) {
    const reportEvent = runEvents.findLast((e) => e.event_type === 'exec_report');
    const bodyText = cleanStreamText(reply?.text || partial || reportEvent?.text || '');
    return `
      <div class="code-pane-thought-head">
        <span class="thought-badge done">本轮说明与结论</span>
        <span class="mono" style="font-size:11px;color:var(--text-muted)">${
          run.duration_ms ? `${(run.duration_ms / 1000).toFixed(1)}s` : formatTime(run.finished_at || run.created_at)
        }</span>
      </div>
      <div class="code-pane-stream-body md-body">
        ${bodyText ? renderMarkdown(bodyText) : `<div class="pane-placeholder">本轮已完成，未输出额外正文。</div>`}
      </div>
    `;
  }

  return `
    <div class="code-pane-thought-head">
      <span class="thought-badge">待命</span>
    </div>
    <div class="code-pane-stream-body">
      <div class="pane-placeholder">等待轮到该席位执行，或在下方直接发送定向代码/审查指令。</div>
    </div>
  `;
}

function renderChainPanelHtml(chainModel, flow) {
  const chat = state.chatData.chat;
  const runs = state.chatData.runs || [];
  const active = getActiveRuns(runs);
  const busy = active.length > 0;
  const lastRun = runs.findLast((r) => r.role !== 'direct' && r.role !== 'direct_review');

  const actions = [];
  const pState = state.pauseState || chat.pause_state || (busy ? 'active' : 'idle');
  if (flow) {
    actions.push(workflowPlaybackHtml(flow));
  } else if (pState === 'active') {
    actions.push(`<button type="button" class="btn btn-danger btn-xs" data-code-pause-all>■ 全部暂停</button>`);
  } else if (pState === 'stopping') {
    actions.push(`<button type="button" class="btn btn-secondary btn-xs" disabled>正在停止…</button>`);
  } else if (pState === 'exit_unknown') {
    actions.push(`<span class="sync-badge warn">需核对退出情况</span>`);
  } else if (pState === 'paused') {
    actions.push(`<span class="sync-badge warn">已暂停</span>`);
  }

  if (!flow && !busy && pState !== 'stopping') {
    if (chat.phase === 'ready' && chat.contract_id) {
      actions.push(`<button type="button" class="btn btn-ok btn-xs" data-code-exec="start">▶ 开始执行</button>`);
    }
    if (chat.phase === 'merge_conflict') {
      actions.push(`<button type="button" class="btn btn-primary btn-xs" data-code-exec="merge">🌿 继续合并</button>`);
    }
    if (chat.review_decision) {
      actions.push(reviewDecisionButtonsHtml(chat.review_decision));
    } else if (pState !== 'exit_unknown' && showPausedRunControls(chat, lastRun)) {
      const stage = chat.stage_recovery;
      if (stage && stage.target !== stage.seat) {
        actions.push(
          `<button type="button" class="btn btn-primary btn-xs" data-run-action="skip" data-seat="${escapeHtml(
            stage.seat,
          )}" data-run-id="${stage.run_id}" data-to="${escapeHtml(stage.target)}">交给 @${escapeHtml(
            stage.target,
          )} 继续</button>`,
        );
      } else {
        actions.push(`<button type="button" class="btn btn-primary btn-xs" data-code-ctrl="继续">▶ 继续</button>`);
      }
    }
    if (!chat.review_decision && chat.contract_id && ['paused', 'ready', 'done'].includes(chat.phase)) {
      actions.push(`<button type="button" class="btn btn-ghost btn-xs" data-code-exec="revise">↺ 修订方案</button>`);
    }
  }
  actions.push(
    `<button type="button" class="btn btn-ghost btn-xs" data-uml-toggle>${umlCollapsed ? '展开 UML 图' : '收起 UML 图'}</button>`,
    `<button type="button" class="btn btn-secondary btn-xs" data-code-back-chat>返回群聊</button>`,
  );

  if (flow) {
    const title = flow.graph?.name || '工作流';
    const status = flow.wait_reason?.label || RUN_STATUS_LABELS[flow.status] || flow.status || '本群默认';
    const version = flow.temporary ? '仅本次运行' : flow.revision ? `v${flow.revision}` : '';
    const canvas = '<button type="button" class="btn btn-secondary btn-xs" data-open-flow-canvas>打开画布</button>';
    return `<div class="code-chain-panel uml-frame">
      <div class="code-chain-head"><div class="code-chain-title-group"><strong>${escapeHtml(title)}</strong>
        ${version ? `<span class="pill">${escapeHtml(status)} · ${escapeHtml(version)}</span>` : ''}
      </div><div class="code-chain-actions">${canvas}${actions.join('')}</div></div>
      ${umlCollapsed ? '' : `<div class="uml-canvas-wrap">${flow.loading ? '正在读取工作流运行图…' : workflowOverviewHtml(flow)}</div>`}
    </div>`;
  }

  const traceRefsHtml = chainModel.traceRefs?.length
    ? `<div class="trace-ref-strip">
        ${chainModel.traceRefs
          .map((ref) => {
            const parts = [];
            if (ref.eventId) {
              parts.push(
                `<button type="button" class="trace-ref-chip st-${ref.status}" data-jump-msg="${ref.eventId}">${escapeHtml(
                  ref.label,
                )} <span class="mono">#${ref.eventId}</span></button>`,
              );
            } else if (ref.runId) {
              parts.push(
                `<button type="button" class="trace-ref-chip st-${ref.status}" data-inspect-run="${ref.runId}">${escapeHtml(
                  ref.label,
                )}${ref.seat ? ` (@${escapeHtml(ref.seat)})` : ''}</button>`,
              );
              if (ref.resultEventId) {
                parts.push(
                  `<button type="button" class="trace-ref-chip st-done" data-jump-msg="${ref.resultEventId}">结果 <span class="mono">#${ref.resultEventId}</span></button>`,
                );
              }
            } else {
              parts.push(`<span class="trace-ref-chip st-${ref.status}">${escapeHtml(ref.label)}</span>`);
            }
            return parts.join('');
          })
          .join('<span class="trace-ref-sep">→</span>')}
      </div>`
    : '';

  return `
    <div class="code-chain-panel uml-frame${umlCollapsed ? ' collapsed' : ''}">
      <div class="code-chain-head">
        <div class="code-chain-title-group">
          <span class="uml-frame-tab"><strong>act</strong> 整体运行链条</span>
          <span class="pill">${escapeHtml(chainModel.modeLabel)}</span>
          ${
            chainModel.scope && SCOPE_LABELS[chainModel.scope]
              ? `<span class="pill contract">${escapeHtml(SCOPE_LABELS[chainModel.scope])}</span>`
              : ''
          }
          ${chat.fixes > 0 ? `<span class="pill stance-refine">审查修复 ×${chat.fixes}</span>` : ''}
          <span class="uml-legend" aria-hidden="true">
            <span>● 起始</span>
            <span>▭ 活动</span>
            <span>◇ 判断</span>
            <span>▮ 并行</span>
            <span>◉ 终结</span>
          </span>
        </div>
        <div class="code-chain-actions">${actions.join('')}</div>
      </div>
      ${
        umlCollapsed
          ? ''
          : `<div class="uml-canvas-wrap">${renderUmlActivitySvg(chainModel)}</div>${traceRefsHtml}`
      }
    </div>
  `;
}

function runProcessHtml(run, events) {
  const steps = workerSteps(events, run.id);
  if (!steps.some(s => s.kind !== 'text')) return '';
  const pending = s => s.kind === 'approval' && run.status === 'running' && !s.answer && s.request.native_approval;
  const split = Math.max(0, steps.length - 4);
  const older = steps.slice(0,split).filter(s => !pending(s));
  const recent = steps.filter((s,i) => i >= split || pending(s));
  return `<section class="code-pane-activity worker-pane" aria-label="执行过程"><strong>执行过程</strong>
    ${older.length ? `<details class="pane-tools-fold" data-pane-tools-key="run-${run.id}"><summary>较早的 ${older.length} 项</summary>${workerStepsHtml(older,run.id,run.status)}</details>` : ''}
    ${workerStepsHtml(recent,run.id,run.status)}</section>`;
}

export function renderSplitPaneHtml(seatId, runs, events, stepNames) {
  return renderSplitPanesHtml([seatId], runs, events, stepNames);
}

export function renderSplitPanesHtml(seatIds, runs, events, stepNames) {
  const panes = new Map(seatIds.map(id => [id, {seatRuns: [], scopedEvents: []}]));
  for (const run of runs) {
    if (run.visibility !== 'private') panes.get(run.participant_id || run.actor)?.seatRuns.push(run);
  }
  // Only the selected run in each visible pane needs a receipt timeline.
  const byRun = new Map();
  for (const [id, pane] of panes) {
    const {seatRuns} = pane;
    const preferredId = paneSelectedRun.get(`${state.activeChatId}:${id}`);
    pane.activeRun = seatRuns.findLast(r => Object.hasOwn(ACTIVE_RUN_STATUSES, r.status));
    pane.selectedRun = seatRuns.find(r => r.id === preferredId) || pane.activeRun ||
      seatRuns.findLast(r => CODE_ROLES.has(r.role)) || seatRuns.at(-1) || null;
    if (pane.selectedRun) byRun.set(pane.selectedRun.id, pane.scopedEvents);
  }
  for (const e of events) {
    if (e.visibility !== 'private') byRun.get(e.run_id)?.push(e);
  }
  for (const pane of panes.values()) {
    const saved = cachedRunActivity(pane.selectedRun?.id);
    if (saved) pane.scopedEvents = saved;
  }
  return seatIds.map(id => renderPane(id, panes.get(id), stepNames)).join('');
}

function renderPane(seatId, {seatRuns, activeRun, selectedRun, scopedEvents}, stepNames) {
  const cid = state.activeChatId;
  const seat = getParticipantById(seatId);
  const displayName = seat?.display_tag || seatId;

  const isActive = Boolean(selectedRun && Object.hasOwn(ACTIVE_RUN_STATUSES, selectedRun.status));
  const statusKey = selectedRun ? selectedRun.status : 'idle';
  const wait = state.stageActions?.workflow_status === 'waiting_human' && state.stageActions.wait_reason;
  const reason = selectedRun && wait?.task_id === selectedRun.id ? wait : null;
  const executing = statusKey === 'running' && !reason && !waitingApprovals(scopedEvents,[selectedRun]).length;
  const statusLabel = reason?.label || RUN_STATUS_LABELS[statusKey] || statusKey;
  const isErr = reason ? reason.severity === 'error' : ['failed', 'interrupted', 'needs_review'].includes(statusKey);
  const isFocused = state.focusedCodeSeat === seatId;
  const actions = selectedRun && !activeRun ? runActions(selectedRun) : { retry: false, to: null };

  const modelStr = selectedRun?.model_used || selectedRun?.model_requested || seat?.overrides?.model || '';
  const effStr = selectedRun?.effort_used || selectedRun?.effort_requested || seat?.overrides?.effort || '';
  const roleLabel = runLabel(selectedRun, stepNames) || seat?.role_in_chat?.slice(0, 18) || '待命席位';
  const changedFiles = extractChangedFiles(scopedEvents);

  const paneKey = `${cid}:${seatId}`;
  const draft = paneDrafts.get(paneKey) || '';
  const task = paneTasks.get(paneKey) || (state.chatData?.chat?.contract_id ? 'write' : 'direct');
  const canCodeCmd =
    Boolean(state.chatData?.chat?.contract_id) &&
    ['ready', 'paused', 'done'].includes(state.chatData?.chat?.phase || '');
  const effectiveTask = canCodeCmd ? task : 'direct';

  const recentRuns = seatRuns.slice(-5);
  if (selectedRun && !recentRuns.includes(selectedRun)) recentRuns.unshift(selectedRun);
  const runTabs =
    seatRuns.length > 1
      ? `<div class="pane-run-tabs">
          ${recentRuns.map(
              (r) => `<button type="button" class="pane-run-tab${r.id === selectedRun?.id ? ' active' : ''}" data-pane-seat="${escapeHtml(
                seatId,
              )}" data-pane-run="${r.id}">#${r.id} ${escapeHtml(runLabel(r, stepNames))}</button>`,
            )
            .join('')}
        </div>`
      : '';

  const filesHtml = changedFiles.length
    ? `<div class="pane-files-row">
        <span class="pane-files-label">变更文件</span>
        ${changedFiles
          .slice(0, 8)
          .map(
            (f) =>
              `<a href="#" class="pane-file-chip mono file-ref-link" data-file-path="${escapeHtml(f)}" ${
                selectedRun?.id ? `data-run-id="${selectedRun.id}"` : ''
              } title="${escapeHtml(f)}">${escapeHtml(f)}</a>`,
          )
          .join('')}
        ${changedFiles.length > 8 ? `<span class="pane-file-chip">+${changedFiles.length - 8}</span>` : ''}
      </div>`
    : '';

  return `
    <article class="code-pane${isActive ? ' is-running' : ''}${isErr ? ' is-error' : ''}${isFocused ? ' is-focused' : ''}"${executing ? ' data-executing' : ''} data-code-pane="${escapeHtml(
      seatId,
    )}">
      <header class="code-pane-head">
        <div class="code-pane-identity">
          ${actorBadgeHtml(seat || seatId, 'sm')}
          <div style="min-width:0">
            <div class="code-pane-name-row">
              <strong class="code-pane-name">${escapeHtml(displayName)}</strong>
              <span class="pill tag-chip">@${escapeHtml(seatId)}</span>
              <span class="pill">${escapeHtml(roleLabel)}</span>
            </div>
            <div class="code-pane-meta-row">
              <span class="pane-status-chip st-${reason ? (isErr ? 'failed' : 'paused') : statusKey}">
                ${isActive ? '<span class="status-dot ok pulse"></span>' : ''}
                ${escapeHtml(statusLabel)}
              </span>
              ${
                modelStr
                  ? `<span class="mono pane-model-meta">${escapeHtml(modelStr)}${
                      effStr && effStr !== 'auto' ? ` · ${escapeHtml(EFFORT_LABELS[effStr] || effStr)}` : ''
                    }</span>`
                  : ''
              }
            </div>
          </div>
        </div>
        <div class="code-pane-actions">
          ${
            isActive && selectedRun.status !== 'stopping'
              ? `<button type="button" class="btn btn-danger btn-xs" data-pane-stop="${escapeHtml(seatId)}" data-pane-run-id="${selectedRun.id}">停止</button>`
              : ''
          }
          ${
            !isActive && actions.to
              ? `<button type="button" class="btn btn-primary btn-xs" data-run-action="skip" data-seat="${escapeHtml(
                  seatId,
                )}" data-run-id="${selectedRun.id}" data-to="${escapeHtml(actions.to)}">交给 @${escapeHtml(
                  actions.to,
                )}</button>`
              : !isActive && actions.retry
                ? `<button type="button" class="btn btn-primary btn-xs" data-run-action="retry" data-seat="${escapeHtml(
                    seatId,
                  )}" data-run-id="${selectedRun.id}">重试</button>`
                : ''
          }
          ${selectedRun ? `<button type="button" class="btn btn-ghost btn-xs" data-inspect-run="${selectedRun.id}">详情</button>` : ''}
          ${reviewDecisionButtonsHtml(actions.reviewDecision)}
          ${hasNativePermissions(seatId) ? `<button type="button" class="btn btn-secondary btn-xs" data-seat-permissions="${escapeHtml(seatId)}">修改权限</button>` : ''}
          <button type="button" class="btn btn-ghost btn-xs" data-pane-private="${escapeHtml(seatId)}">私聊</button>
        </div>
      </header>

      ${runTabs}
      ${selectedRun ? runProcessHtml(selectedRun, scopedEvents) : ''}

      <div class="code-pane-body" data-pane-scroll="${escapeHtml(seatId)}" ${selectedRun?.id ? `data-run-id="${selectedRun.id}"` : ''}>
        ${renderStreamContentHtml(selectedRun, scopedEvents, reason)}
      </div>

      ${filesHtml ? `<div class="code-pane-activity">${filesHtml}</div>` : ''}

      <form class="code-pane-cmd" data-pane-cmd-form="${escapeHtml(seatId)}">
        <select class="mini-select" data-pane-task="${escapeHtml(seatId)}" title="指令类型">
          <option value="write" ${effectiveTask === 'write' ? 'selected' : ''} ${!canCodeCmd ? 'disabled' : ''}>写代码</option>
          <option value="review" ${effectiveTask === 'review' ? 'selected' : ''} ${!canCodeCmd ? 'disabled' : ''}>审查</option>
          <option value="direct" ${effectiveTask === 'direct' ? 'selected' : ''}>对话</option>
        </select>
        <input
          type="text"
          class="pane-cmd-input"
          data-pane-input="${escapeHtml(seatId)}"
          placeholder="给 @${escapeHtml(seatId)} 单独下令…"
          value="${escapeHtml(draft)}"
          ${pendingPaneSend.has(paneKey) ? 'disabled' : ''}
        />
        <button type="submit" class="btn btn-primary btn-xs" ${pendingPaneSend.has(paneKey) ? 'disabled' : ''}>发送</button>
      </form>
    </article>
  `;
}

export function renderCodeWorkspace() {
  const root = $('code-workspace');
  if (!root || state.workspaceMode !== 'code') return;

  const chat = state.chatData?.chat;
  if (!chat) {
    root.innerHTML = `
      <div class="code-empty">
        <h3>尚未选择群聊</h3>
        <p>选择一个项目群聊查看执行记录。</p>
      </div>
    `;
    return;
  }

  // Snapshot focused input & scroll positions + open <details> before re-render
  const activeEl = document.activeElement;
  const activeSeatInput = activeEl?.dataset?.paneInput || null;
  const selStart = activeSeatInput ? activeEl.selectionStart : null;
  const selEnd = activeSeatInput ? activeEl.selectionEnd : null;

  const openDetails = new Set();
  root.querySelectorAll('details[data-pane-tools-key]').forEach((d) => {
    if (d.open) openDetails.add(d.dataset.paneToolsKey);
  });
  const scrollPositions = new Map();
  root.querySelectorAll('[data-pane-scroll]').forEach((el) => {
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
    scrollPositions.set(el.dataset.paneScroll, { top: el.scrollTop, atBottom });
  });

  const runs = state.chatData.runs || [];
  const events = state.chatData.events || [];
  const flow = codeWorkflowOverview();
  const chainModel = flow ? null : buildExecutionChainModel();
  const stepNames = new Map((flow?.entries || []).map(e => [e.id, e.node_name]));
  const { seatIds, allSeatCount, activeSeatSet } = collectSplitSeats(chainModel, flow);
  const colCount = seatIds.length <= 1 ? 1 : seatIds.length === 2 ? 2 : 3;
  const isCompactSingle = seatIds.length === 1;

  root.innerHTML = `
    ${renderChainPanelHtml(chainModel, flow)}
    <div class="code-split-bar">
      <div class="code-split-bar-left">
        <span class="code-split-title">${isCompactSingle ? '成员运行' : '成员分栏'}</span>
        <span class="pill">${activeSeatSet.size} 运行中 · ${allSeatCount} 成员</span>
      </div>
      <div class="segmented">
        <button type="button" class="seg-btn${state.codeViewFilter === 'all' && state.codeViewManualAll ? ' active' : ''}" data-code-filter="all">全部 (${allSeatCount})</button>
        <button type="button" class="seg-btn${state.codeViewFilter === 'active' || (activeSeatSet.size === 1 && !state.codeViewManualAll) ? ' active' : ''}" data-code-filter="active" ${
          activeSeatSet.size === 0 ? 'disabled' : ''
        }>运行中 (${activeSeatSet.size})</button>
      </div>
    </div>
    <div class="code-split-grid cols-${colCount}${isCompactSingle ? ' compact-single' : ''}">
      ${renderSplitPanesHtml(seatIds, runs, events, stepNames)}
    </div>
  `;

  // Old runs can be outside the current history window. Load only visible panes.
  if (state.chatData.compact) {
    const serial = state.readSerial;
    const selected = Array.from(root.querySelectorAll('[data-pane-scroll][data-run-id]'), el => Number(el.dataset.runId));
    const missing = selected.filter(id => !cachedRunActivity(id) && runs.some(r => r.id === id &&
      ['completed','succeeded','failed','interrupted','cancelled','needs_review'].includes(r.status)));
    if (missing.length) void Promise.allSettled(missing.map(id => loadRunActivity(state.activeChatId, id))).then(results => {
      if (serial !== state.readSerial || state.workspaceMode !== 'code') return;
      if (results.every(r => r.status === 'fulfilled')) renderCodeWorkspace();
      else toast('部分工作过程加载失败，请重新选择派发记录');
    });
  }
  // Restore open <details> and scroll positions
  root.querySelectorAll('details[data-pane-tools-key]').forEach((d) => {
    if (openDetails.has(d.dataset.paneToolsKey)) d.open = true;
  });
  root.querySelectorAll('[data-pane-scroll]').forEach((el) => {
    const saved = scrollPositions.get(el.dataset.paneScroll);
    if (!saved) {
      el.scrollTop = el.scrollHeight;
    } else if (saved.atBottom) {
      el.scrollTop = el.scrollHeight;
    } else {
      el.scrollTop = saved.top;
    }
  });

  bindCodeWorkspaceEvents(root);
  paintWorkflowMotion(root, flow);

  if (activeSeatInput) {
    const restored = root.querySelector(`[data-pane-input="${CSS.escape(activeSeatInput)}"]`);
    if (restored) {
      restored.focus();
      if (selStart != null && selEnd != null) restored.setSelectionRange(selStart, selEnd);
    }
  }
}

/**
 * Zero-flicker incremental patch when a delta/tool SSE chunk arrives for a running turn.
 */
export function patchCodePaneStream(runId) {
  if (state.workspaceMode !== 'code' || !runId) return;
  const root = $('code-workspace');
  if (!root || root.hidden) return;
  const bodyEl = root.querySelector(`[data-pane-stream-run="${runId}"]`);
  const buf = state.streamBuffers.get(runId);
  if (!bodyEl || !buf) return;
  const scrollWrap = bodyEl.closest('[data-pane-scroll]');
  const atBottom = scrollWrap
    ? scrollWrap.scrollHeight - scrollWrap.scrollTop - scrollWrap.clientHeight < 56
    : false;
  const cleaned = cleanStreamText(buf.text || '');
  const liveOp = buf.lastTool
    ? [buf.lastTool.label, buf.lastTool.status, buf.lastTool.target].filter(Boolean).join(' · ')
    : '等待成员回复…';
  bodyEl.innerHTML = cleaned
    ? `${renderMarkdown(cleaned)}<span class="stream-caret" aria-hidden="true"></span>`
    : `<div class="pane-placeholder-live">${escapeHtml(liveOp)}<span class="stream-caret" aria-hidden="true"></span></div>`;
  if (scrollWrap && atBottom) scrollWrap.scrollTop = scrollWrap.scrollHeight;
}

function bindCodeWorkspaceEvents(root) {
  const canvas = root.querySelector('[data-open-flow-canvas]');
  if (canvas) canvas.onclick = () => { selectOverviewInCanvas(); setWorkspaceMode('workflow'); };
  root.querySelectorAll('[data-code-back-chat]').forEach((b) => {
    b.onclick = () => setWorkspaceMode('chat');
  });
  root.querySelectorAll('[data-code-ctrl]').forEach((b) => {
    b.onclick = () => void hooks.onSendControl(b.dataset.codeCtrl);
  });
  root.querySelectorAll('[data-review-command]').forEach((b) => {
    b.onclick = () => void hooks.onReviewDecision(b);
  });
  root.querySelectorAll('[data-code-pause-all]').forEach((b) => {
    b.onclick = () => void hooks.onPauseAll();
  });
  root.querySelectorAll('[data-inspect-run]').forEach((b) => {
    b.onclick = () => void hooks.onInspectRun(Number(b.dataset.inspectRun));
  });
  root.querySelectorAll('[data-run-action]').forEach((b) => {
    b.onclick = () => void hooks.onRunAction(b);
  });
  root.querySelectorAll('[data-code-exec]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        if (b.dataset.codeExec === 'start') await api.startExecution(state.activeChatId);
        else if (b.dataset.codeExec === 'merge') await api.mergeExecution(state.activeChatId);
        else if (b.dataset.codeExec === 'revise') {
          await api.reviseExecution(state.activeChatId);
          setWorkspaceMode('chat');
        }
        await hooks.onRefreshChat();
      } catch (err) {
        toast(err.message);
      } finally {
        b.disabled = false;
      }
    };
  });
  root.querySelectorAll('[data-code-filter]').forEach((b) => {
    b.onclick = () => {
      state.codeViewFilter = b.dataset.codeFilter;
      state.codeViewManualAll = b.dataset.codeFilter === 'all';
      renderCodeWorkspace();
    };
  });
  root.querySelectorAll('[data-uml-toggle]').forEach((b) => {
    b.onclick = () => {
      umlCollapsed = !umlCollapsed;
      renderCodeWorkspace();
    };
  });
  root.querySelectorAll('[data-focus-seat]').forEach((b) => {
    const activate = () => {
      const seatId = b.dataset.focusSeat;
      if (b.dataset.traceRunId) {
        paneSelectedRun.set(`${state.activeChatId}:${seatId}`, Number(b.dataset.traceRunId));
      }
      state.focusedCodeSeat = state.focusedCodeSeat === seatId ? null : seatId;
      renderCodeWorkspace();
      const pane = root.querySelector(`[data-code-pane="${CSS.escape(seatId)}"]`);
      pane?.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
    };
    b.onclick = activate;
    b.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        activate();
      }
    };
  });
  root.querySelectorAll('[data-jump-msg]').forEach((b) => {
    const activate = () => {
      setWorkspaceMode('chat');
      hooks.onJumpToMessage(b.dataset.jumpMsg);
    };
    b.onclick = activate;
    b.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        activate();
      }
    };
  });
  root.querySelectorAll('[data-pane-stop]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        const runId = Number(b.dataset.paneRunId || 0);
        await api.participantAction(state.activeChatId, b.dataset.paneStop, 'stop', runId ? { run_id: runId } : {});
        await hooks.onRefreshChat();
        toast(`已向 @${b.dataset.paneStop} 发送停止信号`);
      } catch (err) {
        toast(err.message);
      } finally {
        b.disabled = false;
      }
    };
  });
  root.querySelectorAll('[data-pane-private]').forEach((b) => {
    b.onclick = () => hooks.onOpenPrivate(b.dataset.panePrivate);
  });
  root.querySelectorAll('[data-pane-run]').forEach((b) => {
    b.onclick = () => {
      const key = `${state.activeChatId}:${b.dataset.paneSeat}`;
      const runId = Number(b.dataset.paneRun);
      if (getActiveRuns(state.chatData?.runs || []).some(r => r.id === runId)) paneSelectedRun.delete(key);
      else paneSelectedRun.set(key, runId);
      renderCodeWorkspace();
    };
  });
  root.querySelectorAll('[data-pane-input]').forEach((inp) => {
    inp.oninput = () => {
      paneDrafts.set(`${state.activeChatId}:${inp.dataset.paneInput}`, inp.value);
    };
  });
  root.querySelectorAll('[data-pane-task]').forEach((sel) => {
    sel.onchange = () => {
      paneTasks.set(`${state.activeChatId}:${sel.dataset.paneTask}`, sel.value);
    };
  });
  root.querySelectorAll('[data-pane-cmd-form]').forEach((form) => {
    form.onsubmit = async (e) => {
      e.preventDefault();
      const seatId = form.dataset.paneCmdForm;
      const cid = state.activeChatId;
      const key = `${cid}:${seatId}`;
      const input = form.querySelector('[data-pane-input]');
      const taskSel = form.querySelector('[data-pane-task]');
      const text = input.value.trim();
      if (!text || pendingPaneSend.has(key)) return;
      const task = taskSel?.value || 'direct';
      pendingPaneSend.add(key);
      input.disabled = true;
      try {
        const payload = {
          text,
          targets: [seatId],
          visibility: 'directed',
          client_request_id: crypto.randomUUID(),
        };
        if (task !== 'direct') payload.task = task;
        await api.postMessage(cid, payload);
        paneDrafts.set(key, '');
        await hooks.onRefreshChat();
      } catch (err) {
        toast(err.message);
      } finally {
        pendingPaneSend.delete(key);
        renderCodeWorkspace();
      }
    };
  });
}
